import re
from logging_config import get_logger

logger = get_logger(__name__)
logger.setLevel("DEBUG")

# Whole words only: "add" must not match "paddle" or "address".
REPLY_COMMAND_RE = re.compile(r"\b(?:report|stop|cancel|remove|add|register)\b", re.IGNORECASE)


def _strip_quoted_reply_text(body):
    """Return only the newest user-authored body content from reply threads."""
    if not body:
        return ""

    # Common Gmail reply delimiter.
    newest = re.split(r"\nOn .+ wrote:\n", body, maxsplit=1)[0]
    # Drop quoted lines that begin with '>'.
    lines = [line for line in newest.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()

def extract_user_intent(email, assumed_action="add"):
    """
    Extracts the user's intent from an email.

    Args:
        email: The email to extract the user's intent from.

    Returns:
        (action, event_details). action is "add", "remove", "report",
        "ignore" (a reply with no command, to be archived without an answer),
        or None when the email couldn't be understood.
    """
    logger.info("Extracting user intent from email.")
    logger.debug(f"Email subject: {email.subject}")
    logger.debug(f"Email body: {email.body}")
    action = assumed_action
    
    event_details = None

    subject_lower = email.subject.lower().strip()
    body_clean = _strip_quoted_reply_text(email.body)
    corpus = email.subject + "\n" + body_clean

    logger.debug(f"Corpus: {corpus}")

    # A reply (often a reply-all from someone copied on the bot's answer, like
    # "Thanks!") is only a command when its own new text asks for one. The
    # subject doesn't count: the bot's subjects contain words like
    # "Cancellation", and quoted history repeats the original request.
    is_reply = subject_lower.startswith("re:")
    command_text = body_clean if is_reply else corpus
    if is_reply and not REPLY_COMMAND_RE.search(command_text):
        logger.info("Reply email without explicit command ignored.")
        return "ignore", None

    if "report" in command_text.lower():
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
    
    command_lower = command_text.lower()
    if "stop" in command_lower or "cancel" in command_lower or "remove" in command_lower:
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