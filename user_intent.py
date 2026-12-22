import re
from logging_config import get_logger

logger = get_logger(__name__)
logger.setLevel("DEBUG")

# The answer to a reply or forward. main.py sends it once per sender per
# thread, so it can't ping-pong; it says so, so nobody waits on a later reply.
REDIRECT_TEXT = (
    "I only act on new emails, not replies or forwards, so I didn't act on this one. "
    "To change a registration, send me a new email (not a reply or forward, and "
    'without "Re:" or "Fwd:" at the start of the subject) with the date and time. '
    "I won't answer further replies in this thread."
)

# Reply and forward prefixes, possibly stacked: "Re:", "AW:", "SV:", "RE[2]:",
# "Fwd:", "WG:", "TR:", "RV:", "VB:", "VS:", "ENC:", "PD:" and the like. Not
# short ones like "R:", "Res:" or "I:" that also start ordinary subjects;
# replies with those still carry an In-Reply-To header.
REPLY_OR_FORWARD_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw|odp|ynt|fw|fwd|wg|tr|rv|vb|vs|vl|fs|enc|pd|doorst)"
    # No two whitespace runs side by side, so matching stays linear.
    r"\s*(?:\[\d+\]\s*)?:\s*)+",
    re.IGNORECASE,
)

# Where forwarded text starts, for forwards whose prefix isn't known.
FORWARD_MARKER_RE = re.compile(
    # [ \t], not \s: a match must not run on across lines of bare ">".
    r"^(?:>[ \t]*)*(?:"
    r"-{2,}[ \t]*(?:Forwarded message|Original Message)[ \t]*-{2,}"
    # A dashed banner (translated, "--- Messaggio inoltrato ---") or Outlook's
    # line of underscores, then a header block with a subject line in it. A
    # PGP block or a signature rule with "Mobile:" under it has no subject.
    r"|(?:-{5,}[^-\n]{1,80}-{5,}|_{10,})[ \t]*\n"
    r"(?:(?:>[ \t]*)*[^\n:]{1,30}:[^\n]*\n){0,8}?(?:>[ \t]*)*"
    r"(?:Subject|Betreff|Objet|Asunto|Oggetto|Onderwerp|Assunto|\u00c4mne|Emne|Aihe|Temat|Konu)"
    r"[ \t]*:"
    r"|Begin forwarded message:|D\u00e9but du message r\u00e9exp\u00e9di\u00e9|"
    r"Anfang der weitergeleiteten Nachricht|Inicio del mensaje reenviado|"
    r"Inizio messaggio inoltrato|Begin doorgestuurd bericht)",
    re.MULTILINE | re.IGNORECASE,
)

# Out-of-office replies whose headers didn't say so. Responders prefix the
# original subject and a colon ("Automatic reply: ..."); a person's own "Out of
# office Dec 3" has no colon and may well be a request.
AUTO_REPLY_SUBJECT_RE = re.compile(
    r"^\s*(?:automatic reply|auto[- ]?reply|autoreply|out of (?:the )?office"
    r"|r\u00e9ponse automatique|automatische antwort|abwesenheitsnotiz"
    r"|respuesta autom\u00e1tica|risposta automatica|resposta autom\u00e1tica"
    r"|automatisch antwoord|automatiskt svar|automatisk svar)\s*:",
    re.IGNORECASE,
)


def _strip_quoted_reply_text(body):
    """Return only the newest user-authored body content from reply threads."""
    if not body:
        return ""

    body = body.replace("\r\n", "\n").replace("\r", "\n")
    # Common Gmail reply delimiter.
    newest = re.split(r"\nOn .+ wrote:\n", body, maxsplit=1)[0]
    # Drop quoted lines that begin with '>'.
    lines = [line for line in newest.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def is_reply_or_forward(email):
    """True for an email answering or passing on another: a reply or forward
    prefix, an In-Reply-To/References header, or a forward marker in the body."""
    return bool(
        REPLY_OR_FORWARD_PREFIX_RE.match(email.subject or "")
        or getattr(email, "in_reply_to", None)
        or FORWARD_MARKER_RE.search((email.body or "").replace("\r\n", "\n"))
    )


def has_auto_reply_subject(email):
    """True for an auto-reply subject ("Automatic reply: ..."), under any
    reply or forward prefixes."""
    return bool(AUTO_REPLY_SUBJECT_RE.match(REPLY_OR_FORWARD_PREFIX_RE.sub("", email.subject or "")))


def is_automatic(email):
    """True for machine-sent mail, never to be answered: marked so in its
    headers, or a reply with an auto-reply subject ("Automatic reply: ...")."""
    return bool(getattr(email, "auto_reply", False)) or (
        has_auto_reply_subject(email) and is_reply_or_forward(email)
    )


def extract_user_intent(email, assumed_action="add"):
    """
    Extracts the user's intent from an email.

    Only a new email is acted on. Replies and forwards never are: now that
    everyone on a request is copied on the answer, they're mostly reply-all
    chatter, and no reading of them is safe enough to book or cancel on.

    Args:
        email: The email to extract the user's intent from.

    Returns:
        (action, event_details). action is "add", "remove", "report",
        "redirect" (a reply or forward: tell its sender to send a new email),
        "ignore" (an automatic reply: archive it without answering), or None
        when the email couldn't be understood.
    """
    logger.info("Extracting user intent from email.")
    logger.debug(f"Email subject: {email.subject}")
    logger.debug(f"Email body: {email.body}")
    action = assumed_action

    subject = email.subject or ""

    # Never act on or answer machine-sent mail: an out-of-office reply to the
    # bot's own email would otherwise get an answer, and could loop.
    if is_automatic(email):
        logger.info("Automatic reply ignored.")
        return "ignore", None

    # An auto-reply subject on an email with no reply headers is never acted
    # on either (it may be an out-of-office answering the bot's email), but
    # its sender is told once, in case a person wrote it.
    if is_reply_or_forward(email) or has_auto_reply_subject(email):
        logger.info("Reply or forward; asking for a new email.")
        return "redirect", None

    body_clean = _strip_quoted_reply_text(email.body)
    corpus = subject + "\n" + body_clean

    logger.debug(f"Corpus: {corpus}")

    if "report" in corpus.lower():
        logger.info("Detected action: report")
        return "report", None

    # Extract the event details from the email
    event_details = extract_event_details(corpus)

    if event_details:
        date, time_range = event_details
        logger.info(f"Found event date: {date}, time range: {time_range}")
    else:
        logger.info("No event details found in the email.")
        return None, None

    if "stop" in corpus.lower() or "cancel" in corpus.lower() or "remove" in corpus.lower():
        action = "remove"
        logger.info("Detected action: remove")
    else:
        logger.info("Detected action: add")

    return action, event_details


def extract_event_details(text):
    """
    Finds a date and a range of times in a given string.

    Args:
    text: The string to search for the date and time range in.

    Returns:
    A tuple containing the date and the time range if found, otherwise None.
    """
    # Case-insensitive and tolerant of ordinal suffixes ("2nd") and abbreviated,
    # colon-less times ("1p - 2:30p") since those show up verbatim when users
    # copy an event's date/time straight off the events website. A comma may
    # stand in for the space between month and day ("Mon, Jan,4th").
    # No two whitespace runs side by side, so a long run of it can only be
    # split one way and the search stays linear on a hostile body.
    date_pattern = r'(?:[A-Za-z]{3},\s*)?[A-Za-z]{3,9}\.?(?:\s*,\s*|\s+)\d{1,2}(?:st|nd|rd|th)?'
    time_pattern = (
        r'\d{1,2}(?::\d{2})?(?:\s*[ap]\.?m?\.?)?\s*-\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m?\.?'
    )
    pattern = re.compile(
        rf'(?P<date>{date_pattern})\s*(?:,\s*)?(?P<time_range>{time_pattern})',
        re.IGNORECASE,
    )
    match = pattern.search(text)

    if match:
        # Downstream parsers expect whitespace between month and day.
        date = re.sub(r'\s*,\s*(?=\d)', ' ', match.group('date').strip())
        time_range = match.group('time_range').strip()
        logger.debug(f"Extracted date: {date}, time range: {time_range}")
        return date, time_range

    return None
