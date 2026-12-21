import re
import unicodedata
from types import SimpleNamespace

from logging_config import get_logger

logger = get_logger(__name__)
logger.setLevel("DEBUG")

MAX_TEXT_CHARS = 50_000

# "Re:", "AW:", "SV:", "RE[2]:" and the like, possibly stacked. Not short
# prefixes like "R:" or "Res:" that also start ordinary subjects; replies
# with those still carry an In-Reply-To header.
REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw|odp|ynt)\s*(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)
# Forwards carry a new request in the forwarded text, even when the mail
# client kept the original's In-Reply-To header.
# English, German (WG), French (TR), Spanish (RV), Italian (I), Nordic (VB,
# VS, VL, FS), Portuguese (ENC), Polish (PD), Dutch (Doorst).
FORWARD_PREFIX_RE = re.compile(
    r"^\s*(?:fw|fwd|wg|tr|rv|i|vb|vs|vl|fs|enc|pd|doorst)\s*:", re.IGNORECASE
)

# Out-of-office replies whose headers didn't say so. Responders prefix the
# original subject and a colon ("Automatic reply: ..."); a person's own "Out of
# office Dec 3" has no colon and may well be a request.
AUTO_REPLY_SUBJECT_RE = re.compile(
    r"^\s*(?:automatic reply|auto[- ]?reply|autoreply|out of (?:the )?office|auto"
    r"|r\u00e9ponse automatique|automatische antwort|abwesenheitsnotiz"
    r"|respuesta autom\u00e1tica|risposta automatica|resposta autom\u00e1tica"
    r"|automatisch antwoord|automatiskt svar|automatisk svar)\s*:",
    re.IGNORECASE,
)

# Gmail's "On ... wrote:". It may wrap onto a second line, but only an
# attribution line (one with an address or a year) starts a wrapped one.
GMAIL_QUOTE_RE = re.compile(
    r"^On\b[^\n]*\bwrote:[ \t]*$"
    # Lookahead plus a possessive match: a long hostile line can't backtrack.
    r"|^On\b(?=[^\n]*(?:@|\b\d{4}\b))[^\n]*+\n[^\n]*\bwrote:[ \t]*$",
    re.MULTILINE,
)
# In replies only: Outlook quotes without '>' after one of these.
OUTLOOK_QUOTE_RES = [
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^_{8,}[ \t]*$", re.MULTILINE),
    re.compile(r"^From:[^\n]*\n(?:[^\n]*\n)?(?:Sent|Date):", re.MULTILINE | re.IGNORECASE),
]

# Where a forward's forwarded text starts (Gmail, Apple Mail); Outlook's
# markers are in OUTLOOK_QUOTE_RES.
FORWARD_START_RES = [
    re.compile(r"^-{2,}\s*Forwarded message\s*-{2,}", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^Begin forwarded message:", re.MULTILINE | re.IGNORECASE),
]

# A plain acknowledgement, the only kind of reply archived without an answer
# ("Thanks!", "Sounds good, see you there"). Anything else might be a request
# ("I can't make it anymore") and gets the "send a new email" answer.
ACK_RE = re.compile(
    r"\b(?:thanks|thank\s+you|thx|ty|great|sounds\s+good|ok|okay|perfect|awesome|got\s+it"
    r"|cool|see\s+you|yes|yep|noted|will\s+do|looking\s+forward|appreciate\w*|wonderful"
    r"|excellent|nice|good|fantastic|cheers|danke|merci|gracias|grazie|tack|takk|obrigad[oa])\b"
    r"|\U0001F44D",
    re.IGNORECASE,
)
MAX_ACK_CHARS = 120

# Declining or hedging: "Thanks, but I can't make it" is not an acknowledgement.
DECLINE_WORD_RE = re.compile(
    r"\b(?:can['\u2019]?t|cannot|can\s+not|won['\u2019]?t|wont|not|no|unable|sick|miss\w*"
    r"|skip\w*|anymore|unfortunately|but|however|sorry|conflict|busy|away|out)\b",
    re.IGNORECASE,
)

# Explicit remove words, in new emails and forwards ("drop" is left out:
# "Drop-in" names events).
REMOVE_WORD_RE = re.compile(r"\b(?:stop|cancel|remove|unregister|withdraw)", re.IGNORECASE)
# Declining without a remove word ("Can't make this one anymore"): ask back
# rather than register.
DECLINE_PHRASE_RE = re.compile(
    r"\b(?:can['\u2019]?t|cannot|can\s+not|won['\u2019]?t|will\s+not|unable\s+to"
    r"|not\s+(?:going|coming|able|attending|make))\b",
    re.IGNORECASE,
)

# Where a signature starts: the "-- " delimiter, or a mobile client's line.
SIGNATURE_START_RE = re.compile(
    r"^(?:--[ \t]*$|Sent from my\b|Get Outlook for\b|Sent from Mail for\b)",
    re.MULTILINE | re.IGNORECASE,
)


def _is_acknowledgement(text):
    """True for a reply that only acknowledges ("Thanks!", "Sounds good, see
    you there", an emoji reaction). Its first paragraph must be a short ack
    with no request or decline in it, and no later paragraph may hold one;
    the signature is left out."""
    signature = SIGNATURE_START_RE.search(text)
    text = (text[:signature.start()] if signature else text).strip()
    if not text:
        return False
    if "?" in text:
        # "Thanks! Is the 13th still open?" asks something.
        return False
    if not re.search(r"[^\W_]", text):
        # Only emoji (and punctuation), like a Gmail emoji reaction; bare
        # punctuation with no emoji isn't an acknowledgement.
        return any(unicodedata.category(c) == "So" for c in text)
    first, _, rest = text.partition("\n\n")
    if len(first) > MAX_ACK_CHARS or not ACK_RE.search(first):
        return False
    if DATE_MENTION_RE.search(first):
        return False
    # Later paragraphs are often a signature without a delimiter, where a
    # bare date ("12/21 office hours") means nothing: only words count there.
    return not any(
        REQUEST_VERB_RE.search(part) or DECLINE_WORD_RE.search(part) or extract_event_details(part)
        for part in (first, rest)
    )

# Words that suggest a reply was meant as a request.
# Generous on purpose: the only effect is a "send a new email" answer to the
# reply's sender, and missing a request leaves them thinking it's handled.
# Includes a date with no time range ("Jan 6 at 1pm", "1/6").
REQUEST_VERB_RE = re.compile(
    r"\b(?:cancel\w*|remove|unregister|register|report|add|book|stop|drop|sign\w*"
    r"|unsubscribe|waitlist|wait\s*list|instead|switch|change|move|too|also|as\s+well"
    r"|please|can\s+you|could\s+you|would\s+you)\b",
    re.IGNORECASE,
)
DATE_MENTION_RE = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?\b"
    r"|\b\d{1,2}/\d{1,2}\b",
    re.IGNORECASE,
)


def _quote_start(body, outlook=False, forward=False):
    """Where quoted or forwarded history starts in a newline-normalized body."""
    patterns = [GMAIL_QUOTE_RE] + (OUTLOOK_QUOTE_RES if outlook or forward else [])
    patterns += FORWARD_START_RES if forward else []
    starts = [m.start() for r in patterns for m in [r.search(body)] if m]
    return min(starts) if starts else len(body)


def _forwarded_text(body):
    """The forwarded part of a forward's body: its '>'-quoted lines (as an
    HTML forward's are) and everything after a forward marker."""
    body = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    start = _quote_start(body, forward=True)
    quoted = [
        re.sub(r"^(?:\s*>)+\s?", "", line)
        for line in body[:start].splitlines() if line.lstrip().startswith(">")
    ]
    return "\n".join(quoted + [body[start:]])


def _strip_quoted_reply_text(body, outlook=False, forward=False):
    """Return only the newest user-authored body content from reply threads,
    and with forward=True only the forwarder's own text."""
    if not body:
        return ""

    body = body.replace("\r\n", "\n").replace("\r", "\n")
    newest = body[:_quote_start(body, outlook, forward)]
    # Drop quoted lines that begin with '>'.
    lines = [line for line in newest.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def is_forward(email):
    """A forward: a forward prefix, or (without a reply prefix or reply
    headers) a body with a forward marker, since some localized prefixes are
    unknown."""
    subject = email.subject or ""
    if FORWARD_PREFIX_RE.match(subject):
        return True
    if REPLY_PREFIX_RE.match(subject) or getattr(email, "in_reply_to", None):
        # A reply's quoted history may hold a forward marker.
        return False
    body = (email.body or "").replace("\r\n", "\n")
    return any(r.search(body) for r in FORWARD_START_RES)


def is_reply(email):
    """A reply answers another email: a reply prefix ("Re:") or an
    In-Reply-To/References header. Some clients drop the header, and many of
    the bot's answers keep the request's own subject, so the prefix alone
    counts. Forwards are not replies."""
    if is_forward(email):
        return False
    subject = email.subject or ""
    return bool(REPLY_PREFIX_RE.match(subject) or getattr(email, "in_reply_to", None))


def extract_user_intent(email, assumed_action="add"):
    """
    Extracts the user's intent from an email.

    Only a new email is acted on. A reply never is: now that everyone on a
    request is copied on the answer, replies are mostly reply-all chatter, and
    no reading of them is safe enough to book or cancel on.

    Args:
        email: The email to extract the user's intent from.

    Returns:
        (action, event_details). action is "add", "remove", "report",
        "redirect" (a reply that may be a request: tell its sender to send a
        new email), "ignore" (an auto-reply or a reply that asks for nothing:
        archive it without answering), or None when the email couldn't be
        understood.
    """
    logger.info("Extracting user intent from email.")
    logger.debug(f"Email subject: {email.subject}")
    logger.debug(f"Email body: {email.body}")

    subject = email.subject or ""
    # Cap what the patterns below read: the body is anyone's to write.
    email = SimpleNamespace(**{**vars(email), "body": (email.body or "")[:MAX_TEXT_CHARS]})

    # Never act on or answer machine-sent mail: an out-of-office reply to the
    # bot's "Cancellation" email would otherwise cancel again, and loop.
    if getattr(email, "auto_reply", False) or AUTO_REPLY_SUBJECT_RE.match(
        REPLY_PREFIX_RE.sub("", subject)
    ):
        logger.info("Automatic reply ignored.")
        return "ignore", None

    if is_reply(email):
        new_text = _strip_quoted_reply_text(email.body, outlook=True)
        logger.debug(f"Reply text: {new_text}")
        # Only a plain acknowledgement is archived quietly. Anything else,
        # including an empty body we couldn't read, may be a request: answer
        # it rather than leave the sender thinking it's handled.
        if _is_acknowledgement(new_text):
            logger.info("Reply is an acknowledgement; archiving without answering.")
            return "ignore", None
        logger.info("Reply may be a request; asking for a new email.")
        return "redirect", None

    if is_forward(email):
        return _forward_intent(subject, email.body, assumed_action)

    corpus = subject + "\n" + _strip_quoted_reply_text(email.body)
    logger.debug(f"Corpus: {corpus}")

    if re.search(r"\breport", corpus, re.IGNORECASE):
        logger.info("Detected action: report")
        return "report", None

    event_details = extract_event_details(corpus)
    if not event_details:
        logger.info("No event details found in the email.")
        return None, None
    logger.info(f"Found event date: {event_details[0]}, time range: {event_details[1]}")

    if REMOVE_WORD_RE.search(corpus):
        logger.info("Detected action: remove")
        return "remove", event_details
    if DECLINE_PHRASE_RE.search(corpus):
        logger.info("Email declines without saying cancel; asking.")
        return None, None
    logger.info(f"Detected action: {assumed_action}")
    return assumed_action, event_details


def _forward_intent(subject, body, assumed_action):
    """A forward is a new request, read from the forwarder's own text first.

    The forwarded email (often one of the bot's, like a "Cancellation", or a
    report listing several events) must not lend its words or a different
    event to the forward. So the action comes only from the forwarder's
    text: the subject is the forwarded email's too. The event comes from the
    forwarder's text, else the subject, else the forwarded text only if it
    names exactly one. When the subject or forwarded text holds a command the
    forwarder didn't give ("me too" on a "Cancellation"), or the event isn't
    clear, ask back (None) rather than guess.
    """
    own_text = _strip_quoted_reply_text(body, forward=True)
    forwarded = _forwarded_text(body)
    subject_text = FORWARD_PREFIX_RE.sub("", subject)
    logger.debug(f"Forwarder's text: {own_text}")

    def commands(text):
        found = set()
        if re.search(r"\breport", text, re.IGNORECASE):
            found.add("report")
        if REMOVE_WORD_RE.search(text):
            found.add("remove")
        if re.search(r"\b(?:register|sign\s+(?:\w+\s+)?up|add|book)\b", text, re.IGNORECASE):
            found.add("add")
        return found

    own = commands(own_text)
    if len(own) > 1:
        logger.info(f"Forwarder's text asks for several things ({sorted(own)}); asking.")
        return None, None
    action = next(iter(own), None)
    if action is None and DECLINE_PHRASE_RE.search(own_text):
        logger.info("Forwarder declines without saying cancel; asking.")
        return None, None
    if action == "report":
        logger.info("Detected action: report")
        return "report", None
    if action is None and (commands(subject_text) - {"add"} or commands(forwarded) - {"add"}):
        logger.info("Forwarded text holds a command the forwarder didn't give; asking.")
        return None, None

    forwarded_events = _all_event_details(forwarded)
    event_details = (
        extract_event_details(own_text)
        or extract_event_details(subject_text)
        or (forwarded_events[0] if len(forwarded_events) == 1 else None)
    )
    if not event_details:
        logger.info("No single clear event in the forward.")
        return None, None
    # "The Jan 13 one" with no time: a date named by the forwarder that isn't
    # the event found means they want something else. Ask.
    named = _month_days(own_text)
    if named and not (_month_days(event_details[0]) & named):
        logger.info("Forwarder names a different date than the event found; asking.")
        return None, None

    action = action or assumed_action
    logger.info(f"Detected action: {action}")
    return action, event_details


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
)}


def _month_days(text):
    """Every (month, day) the text mentions, as numbers."""
    found = set()
    for match in DATE_MENTION_RE.finditer(text or ""):
        words = re.match(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})", match.group(0), re.IGNORECASE)
        if words:
            found.add((_MONTHS[words.group(1).lower()], int(words.group(2))))
        else:
            month, day = match.group(0).split("/")
            found.add((int(month), int(day)))
    return found


def extract_event_details(text):
    """
    Finds a date and a range of times in a given string.

    Args:
    text: The string to search for the date and time range in.

    Returns:
    A tuple containing the date and the time range if found, otherwise None.
    """
    match = EVENT_RE.search(text or "")
    if match:
        date, time_range = _event_from_match(match)
        logger.debug(f"Extracted date: {date}, time range: {time_range}")
        return date, time_range

    return None


def _all_event_details(text):
    """Every distinct (date, time range) in the text, in order."""
    events = []
    for match in EVENT_RE.finditer(text or ""):
        event = _event_from_match(match)
        if event not in events:
            events.append(event)
    return events


def _event_from_match(match):
    # Downstream parsers expect whitespace between month and day.
    date = re.sub(r'\s*,\s*(?=\d)', ' ', match.group('date').strip())
    return date, match.group('time_range').strip()


# Case-insensitive and tolerant of ordinal suffixes ("2nd") and abbreviated,
# colon-less times ("1p - 2:30p") since those show up verbatim when users
# copy an event's date/time straight off the events website. A comma may
# stand in for the space between month and day ("Mon, Jan,4th").
_DATE_PATTERN = r'(?:[A-Za-z]{3},\s*)?[A-Za-z]{3,9}\.?(?:\s*,\s*|\s+)\d{1,2}(?:st|nd|rd|th)?'
_TIME_PATTERN = r'\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m?\.?)?\s*-\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m?\.?'
EVENT_RE = re.compile(
    rf'(?P<date>{_DATE_PATTERN})\s*,?\s*(?P<time_range>{_TIME_PATTERN})',
    re.IGNORECASE,
)
