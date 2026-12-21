import re
from logging_config import get_logger

logger = get_logger(__name__)
logger.setLevel("DEBUG")

# "Re:", "AW:", "SV:", "RE[2]:", "Fwd:" and the like, possibly stacked.
REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw|vs|r|res|odp|ynt|fw|fwd|wg|tr)\s*(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)

# Out-of-office replies whose headers didn't say so.
AUTO_REPLY_SUBJECT_RE = re.compile(
    r"^\s*(?:automatic reply|auto[- ]?reply|autoreply|out of (?:the )?office|auto:)",
    re.IGNORECASE,
)

# Where quoted history starts: Gmail's "On ... wrote:" (which may wrap onto a
# second line), Outlook's "Original Message" and "From: / Sent:" blocks, and
# Outlook's underscore separator line.
QUOTE_START_RES = [
    re.compile(r"^On\b[^\n]*(?:\n[^\n]*)?\bwrote:[ \t]*$", re.MULTILINE),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^_{8,}[ \t]*$", re.MULTILINE),
    re.compile(r"^From:[^\n]*\n(?:[^\n]*\n)?(?:Sent|Date):", re.MULTILINE | re.IGNORECASE),
]

# A request in a reply: a sentence that starts with a command, optionally
# after a greeting, "please", or "can you" / "I'd like to". A command word in
# passing ("I'll stop by after work") is not a request.
REPLY_REQUEST_RE = re.compile(
    r"""^\s*
    (?:(?:hi|hello|hey|ok|okay|yes|also|and|so|actually)\b[\s,]*)*
    (?:(?:please|pls|plz|kindly)\s+)?
    (?:
        (?:can|could|would|will)\s+you\s+(?:please\s+)?
      | i\s+(?:need|want)\s+(?:you\s+)?to\s+
      | i\s+would\s+like\s+(?:you\s+)?to\s+
      | i['\u2019]?d\s+like\s+(?:you\s+)?to\s+
    )?
    (?P<verb>
        cancel|remove|unregister|drop|stop(?!\s+(?:by|in|over)\b)
      | add|register|book|sign\s+\w+\s+up
      | report|send\s+(?:me\s+|us\s+)?(?:a\s+|the\s+|my\s+)?report
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)


def _strip_quoted_reply_text(body):
    """Return only the newest user-authored body content from reply threads."""
    if not body:
        return ""

    body = body.replace("\r\n", "\n").replace("\r", "\n")
    starts = [m.start() for r in QUOTE_START_RES for m in [r.search(body)] if m]
    newest = body[:min(starts)] if starts else body
    # Drop quoted lines that begin with '>'.
    lines = [line for line in newest.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def _reply_request(text):
    """The action a reply's own text asks for ("add", "remove", "report"), or None."""
    for sentence in re.split(r"[.!?\n]+", text):
        match = REPLY_REQUEST_RE.match(sentence)
        if not match:
            continue
        verb = match.group("verb").lower()
        if verb.endswith("report"):
            return "report"
        if verb.startswith(("cancel", "remove", "unregister", "drop", "stop")):
            return "remove"
        return "add"
    return None


def _event_key(details):
    """A spelling-independent key for comparing two extracted events."""
    if not details:
        return None
    date, time_range = details
    match = re.search(r"([A-Za-z]{3})[A-Za-z]*\.?(?:\s*,\s*|\s+)(\d{1,2})", date)
    if not match:
        return None
    times = re.sub(r"[^0-9ap]", "", time_range.lower().replace(":00", ""))
    return match.group(1).lower(), int(match.group(2)), times


def is_reply(email):
    return bool(REPLY_PREFIX_RE.match(email.subject or "") or getattr(email, "in_reply_to", None))


def extract_user_intent(email, assumed_action="add"):
    """
    Extracts the user's intent from an email.

    Args:
        email: The email to extract the user's intent from.

    Returns:
        (action, event_details). action is "add", "remove", "report",
        "ignore" (an auto-reply, or a reply that asks for nothing: archive it
        without answering), or None when the email couldn't be understood.
    """
    logger.info("Extracting user intent from email.")
    logger.debug(f"Email subject: {email.subject}")
    logger.debug(f"Email body: {email.body}")

    subject = email.subject or ""
    body_clean = _strip_quoted_reply_text(email.body)

    # Never act on or answer machine-sent mail: an out-of-office reply to the
    # bot's "Cancellation" email would otherwise cancel again, and loop.
    if getattr(email, "auto_reply", False) or AUTO_REPLY_SUBJECT_RE.match(subject):
        logger.info("Automatic reply ignored.")
        return "ignore", None

    if is_reply(email):
        return _reply_intent(subject, body_clean)

    corpus = subject + "\n" + body_clean
    logger.debug(f"Corpus: {corpus}")

    if re.search(r"\breport", corpus, re.IGNORECASE):
        logger.info("Detected action: report")
        return "report", None

    event_details = extract_event_details(corpus)
    if not event_details:
        logger.info("No event details found in the email.")
        return None, None
    logger.info(f"Found event date: {event_details[0]}, time range: {event_details[1]}")

    if re.search(r"\b(?:stop|cancel|remove)", corpus, re.IGNORECASE):
        logger.info("Detected action: remove")
        return "remove", event_details
    logger.info(f"Detected action: {assumed_action}")
    return assumed_action, event_details


def _reply_intent(subject, new_text):
    """Intent of a reply, often a reply-all from someone copied on the bot's
    answer. It is a command only when its own new text asks for something:
    the subject is the bot's ("...Cancellation: ...") and the quoted history
    repeats the original request, so neither counts on its own.
    """
    logger.debug(f"Reply text: {new_text}")
    request = _reply_request(new_text)
    if request == "report":
        logger.info("Detected action: report")
        return "report", None

    thread_event = extract_event_details(REPLY_PREFIX_RE.sub("", subject))
    new_event = extract_event_details(new_text)

    # A different event than the thread's is a new request ("Can you do Jan 6
    # 1-2pm instead?"); the thread's own one mentioned in passing is not.
    if new_event and (request or _event_key(new_event) != _event_key(thread_event)):
        action = "remove" if request == "remove" else "add"
        logger.info(f"Detected action in reply: {action}")
        return action, new_event

    if request:
        if thread_event:
            logger.info(f"Detected action in reply: {request} (event from subject)")
            return request, thread_event
        logger.info("Reply asks for something but names no event.")
        return None, None

    logger.info("Reply without a request ignored.")
    return "ignore", None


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
    date_pattern = r'(?:[A-Za-z]{3},\s*)?[A-Za-z]{3,9}\.?(?:\s*,\s*|\s+)\d{1,2}(?:st|nd|rd|th)?'
    time_pattern = r'\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m?\.?)?\s*-\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m?\.?'
    pattern = re.compile(
        rf'(?P<date>{date_pattern})\s*,?\s*(?P<time_range>{time_pattern})',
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