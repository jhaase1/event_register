import re
from logging_config import get_logger

logger = get_logger(__name__)
logger.setLevel("DEBUG")

# "Re:", "AW:", "SV:", "RE[2]:" and the like, possibly stacked. Forwards
# ("Fwd:") are not replies: they carry a new request in the forwarded text.
REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw|vs|r|res|odp|ynt)\s*(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)

# Out-of-office replies whose headers didn't say so.
AUTO_REPLY_SUBJECT_RE = re.compile(
    r"^\s*(?:automatic reply|auto[- ]?reply|autoreply|out of (?:the )?office|auto:)",
    re.IGNORECASE,
)

# Gmail's "On ... wrote:". It may wrap onto a second line, but only an
# attribution line (one with an address or a year) starts a wrapped one.
GMAIL_QUOTE_RE = re.compile(
    r"^On\b[^\n]*\bwrote:[ \t]*$|^On\b[^\n]*(?:@|\b\d{4}\b)[^\n]*\n[^\n]*\bwrote:[ \t]*$",
    re.MULTILINE,
)
# In replies only: Outlook quotes without '>' after one of these.
OUTLOOK_QUOTE_RES = [
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^_{8,}[ \t]*$", re.MULTILINE),
    re.compile(r"^From:[^\n]*\n(?:[^\n]*\n)?Sent:", re.MULTILINE | re.IGNORECASE),
]

# A clear request in a reply: a sentence that starts with a command, after
# at most a greeting or thanks, "please", or "can you" / "I need to". The verb
# must stand alone ("Drop-in", "Report looks right" and "stop by" are not
# requests).
REPLY_REQUEST_RE = re.compile(
    r"""^\s*
    (?:(?:hi|hello|hey|dear)\b(?:\s+[a-z]+)?[\s,!]+)?
    (?:(?:thanks|thank\s+you|thx|sorry|great|ok|okay|yes|also|and|so|actually|oh|oops)\b[\s,!]*)*
    (?:(?:please|pls|plz|kindly)\s+)?
    (?:
        (?:can|could|would|will)\s+you\s+(?:please\s+)?
      | (?:i\s+|we\s+)?(?:need|want|have)\s+(?:you\s+)?to\s+
      | (?:i|we)\s+would\s+like\s+(?:you\s+)?to\s+
      | (?:i|we)['\u2019]?d\s+like\s+(?:you\s+)?to\s+
    )?
    (?:please\s+)?
    (?P<verb>
        cancel|remove|unregister|withdraw
      | stop(?!\s+(?:by|in|at|over|for|to|on|off|and)\b)
      | drop(?!\s+(?:by|in|off|over)\b)
      | add|register|book|sign\s+\w+\s+up
      | report(?!\s+(?:looks|is|was|seems|came|shows|showed|says|said|has|had|arrived)\b)
      | send\s+(?:me\s+|us\s+)?(?:a\s+|the\s+|my\s+)?report
    )
    (?=\s|$|[,;:!?.])""",
    re.IGNORECASE | re.VERBOSE,
)

# Words that may be a request even when not phrased as one above. Not "add",
# "stop" or "drop", which are everyday words in a chatty reply-all.
COMMAND_WORD_RE = re.compile(r"\b(?:cancel\w*|remove|unregister|register|report)\b", re.IGNORECASE)


def _strip_quoted_reply_text(body, outlook=False):
    """Return only the newest user-authored body content from reply threads."""
    if not body:
        return ""

    body = body.replace("\r\n", "\n").replace("\r", "\n")
    patterns = [GMAIL_QUOTE_RE] + (OUTLOOK_QUOTE_RES if outlook else [])
    starts = [m.start() for r in patterns for m in [r.search(body)] if m]
    newest = body[:min(starts)] if starts else body
    # Drop quoted lines that begin with '>'.
    lines = [line for line in newest.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def _reply_request(text):
    """The action a reply's own text clearly asks for ("add", "remove", "report"), or None."""
    for sentence in re.split(r"[.!?\n]+", text):
        match = REPLY_REQUEST_RE.match(sentence)
        if not match:
            continue
        verb = match.group("verb").lower()
        if verb.endswith("report"):
            return "report"
        if verb.startswith(("cancel", "remove", "unregister", "withdraw", "drop", "stop")):
            return "remove"
        return "add"
    return None


_CLOCK_RE = re.compile(
    r"(?P<h1>\d{1,2})(?::(?P<m1>\d{2}))?\s*(?P<p1>[ap])?\.?m?\.?\s*-\s*"
    r"(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<p2>[ap])",
    re.IGNORECASE,
)


def _minutes(hour, minute, period):
    return (int(hour) % 12 + (12 if period == "p" else 0)) * 60 + int(minute or 0)


def _event_key(details):
    """(month, day, start minute, end minute) for comparing events however
    they're spelled, or None if they can't be read."""
    if not details:
        return None
    date, time_range = details
    day = re.search(r"([A-Za-z]{3})[A-Za-z]*\.?(?:\s*,\s*|\s+)(\d{1,2})", date)
    clock = _CLOCK_RE.search(time_range)
    if not day or not clock:
        return None
    p2 = clock.group("p2").lower()
    end = _minutes(clock.group("h2"), clock.group("m2"), p2)
    if clock.group("p1"):
        start = _minutes(clock.group("h1"), clock.group("m1"), clock.group("p1").lower())
    else:
        # "1-2pm" is 1pm; "11-2pm" is 11am: the start shares the end's period
        # unless that would put it after the end.
        start = _minutes(clock.group("h1"), clock.group("m1"), p2)
        if start > end:
            start = _minutes(clock.group("h1"), clock.group("m1"), "a" if p2 == "p" else "p")
    return day.group(1).lower(), int(day.group(2)), start, end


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

    # Never act on or answer machine-sent mail: an out-of-office reply to the
    # bot's "Cancellation" email would otherwise cancel again, and loop.
    if getattr(email, "auto_reply", False) or AUTO_REPLY_SUBJECT_RE.match(subject):
        logger.info("Automatic reply ignored.")
        return "ignore", None

    if is_reply(email):
        return _reply_intent(subject, _strip_quoted_reply_text(email.body, outlook=True))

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

    if re.search(r"\b(?:stop|cancel|remove)", corpus, re.IGNORECASE):
        logger.info("Detected action: remove")
        return "remove", event_details
    logger.info(f"Detected action: {assumed_action}")
    return assumed_action, event_details


def _reply_intent(subject, new_text):
    """Intent of a reply, often a reply-all from someone copied on the bot's
    answer. Only the reply's own new text counts: the subject is the bot's
    ("...Cancellation: ...") and quoted history repeats the original request.

    A clear request is acted on. Anything that might be a request but isn't
    clearly one gets None, so the sender is asked rather than ignored. A reply
    that asks for nothing ("Thanks!") is ignored, so reply-alls don't loop.
    """
    logger.debug(f"Reply text: {new_text}")
    request = _reply_request(new_text)
    if request == "report":
        logger.info("Detected action: report")
        return "report", None

    thread_event = extract_event_details(REPLY_PREFIX_RE.sub("", subject))
    new_event = extract_event_details(new_text)

    if request:
        event = new_event or thread_event
        if event:
            logger.info(f"Detected action in reply: {request}")
            return request, event
        logger.info("Reply asks for something but names no event.")
        return None, None

    other_event = new_event and (
        _event_key(new_event) is None or _event_key(new_event) != _event_key(thread_event)
    )
    if COMMAND_WORD_RE.search(new_text) or other_event:
        logger.info("Reply may be a request but isn't clearly one.")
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