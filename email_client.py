import os
import os.path
import glob
import base64
import re
import json
import sys
from types import SimpleNamespace
from email.message import EmailMessage
from email.header import decode_header
import email
import email.policy
import html

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google.auth.exceptions import RefreshError

from logging_config import get_logger
from user_config import is_sender_allowed

# An address as it may appear in a header we send: RFC 5322 dot-atom local
# part, dotted domain. Nothing (",", ";", ":", "(", "[", "\\") that could turn
# into a second recipient when the address is written into To or Cc.
# ASCII only: an internationalized address (non-ASCII letters) can't be
# answered without SMTPUTF8 sending, and Python's default parser reads one
# sent as raw UTF-8 as replacement characters, so it is dropped instead.
ADDRESS_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)

# Text that some reader might take for an address: something, "@", then a
# dotted domain. One "[^@\s]*" run between fixed characters: linear.
_ADDRESS_LIKE = re.compile(r"[^@\s]@[^@\s]*\.[^@\s]")

# Every unread email is parsed before any sender check, so cap what is read.
MAX_BODY_BYTES = 200_000
MAX_HEADER_CHARS = 10_000

def mailbox(address):
    """The mailbox an address delivers to, as far as can be known: lowercased,
    and for Gmail with dots and any plus tag removed and googlemail.com folded
    into gmail.com. Other domains keep their plus tag, since there it may name
    a separate mailbox or alias."""
    local, _, domain = address.strip().lower().partition('@')
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.split('+')[0].replace('.', ''), "gmail.com"
    return f"{local}@{domain}"


EMAIL_CAPTURE_PATTERN = re.compile(r"^(.*?)?(?:<(.+@.+)>)?$")

# Initialize logger
logger = get_logger(__name__)
logger.setLevel("DEBUG")  # Set logger to debug level for detailed output

class EmailClient:
    def __init__(self):
        logger.info("Initializing EmailClient...")
        self.creds = None
        self.webmaster = None
        # Load optional webmaster config before authenticating
        self._load_webmaster_config()
        self.authenticate_email()
        self.whoami()

    def authenticate_email(self, token_file="email_token.json"):
        """Shows basic usage of the Gmail API. Lists the user's Gmail labels."""
        logger.info("Authenticating email...")
        SCOPES = [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.modify",
            "https://www.googleapis.com/auth/contacts.readonly",
        ]
        logger.debug(f"Scopes: {SCOPES}")

        if os.path.exists(token_file):
            logger.info(f"Loading credentials from {token_file}...")
            try:
                self.creds = Credentials.from_authorized_user_file(token_file, SCOPES)
            except (RefreshError, ValueError, json.JSONDecodeError):
                logger.warning("Token is invalid/corrupt. Deleting token file and reauthenticating...")
                os.remove(token_file)
                self.creds = None

        if not self.creds or not self.creds.valid:
            if self.creds and self.creds.expired and self.creds.refresh_token:
                try:
                    logger.info("Refreshing expired credentials...")
                    self.creds.refresh(Request())
                except RefreshError:
                    logger.warning("Failed to refresh credentials. Deleting token file and reauthenticating...")
                    os.remove(token_file)
                    self.creds = None
            if not self.creds:
                if not sys.stdin.isatty():
                    raise RuntimeError(
                        f"No valid Gmail credentials found in '{token_file}' and this "
                        "session is non-interactive, so the browser-based OAuth flow "
                        "can't run. Generate the token interactively on a machine with "
                        f"a browser and copy '{token_file}' to this host."
                    )
                logger.info("Fetching new credentials...")
                flow = InstalledAppFlow.from_client_secrets_file(
                    "credentials.json", SCOPES
                )
                self.creds = flow.run_local_server(port=0)
            with open(token_file, "w") as token:
                token.write(self.creds.to_json())
                logger.debug(f"Credentials saved to {token_file}.")

    def whoami(self):
        """Returns the email address of the authenticated user."""
        logger.info("Fetching authenticated user's email address...")
        service = build('gmail', 'v1', credentials=self.creds, cache_discovery=False)
        self.user = service.users().getProfile(userId='me').execute().get('emailAddress')
        logger.info(f"Authenticated as {self.user}")
        logger.debug(f"Authenticated user email: {self.user}")

    def _contact_mailboxes(self):
        """The mailboxes of every contact (all pages), loaded once per client.
        Returns None on an API error, which is not the same as no. Other
        errors (network, auth) are raised, so the email is retried rather
        than taken for an unknown sender."""
        cached = getattr(self, "_contacts_cache", None)
        if cached is not None:
            return cached
        if not self.creds:
            self.authenticate_email()
        try:
            service = build("people", "v1", credentials=self.creds, cache_discovery=False)
            mailboxes, page_token = set(), None
            while True:
                results = (
                    service.people()
                    .connections()
                    .list(
                        resourceName="people/me",
                        personFields="emailAddresses,metadata",
                        pageSize=1000,
                        pageToken=page_token,
                    )
                    .execute()
                )
                for person in results.get("connections", []):
                    for email_object in person.get("emailAddresses", []):
                        value = email_object.get("value", "")
                        if "@" in value:
                            mailboxes.add(self._mailbox(value))
                page_token = results.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as error:
            logger.info(f"An error occurred reading contacts: {error}")
            return None
        self._contacts_cache = mailboxes
        return mailboxes

    def is_sender_authorized(self, sender_email, auth_label="Scheduler"):
        """Checks if the sender is one of the account's contacts, comparing
        mailboxes as the authorized-senders check does. (auth_label is not
        enforced: any contact passes.) False when contacts can't be read."""
        logger.info(f"Checking if sender {sender_email} is authorized...")
        if isinstance(sender_email, list):
            assert len(sender_email) == 1, "Only one sender email is allowed."
            sender_email = sender_email[0]

        mailboxes = self._contact_mailboxes()
        if mailboxes is not None and self._mailbox(sender_email) in mailboxes:
            logger.info(f"Sender {sender_email} is authorized.")
            return True
        logger.info(f"Sender {sender_email} is not authorized.")
        return False

    def read_new_emails(self, raw_email=False):
        """Reads new unread emails from the user's Gmail inbox."""
        logger.info("Reading new unread emails...")
        logger.debug(f"Raw email flag: {raw_email}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
            results = (
                service.users()
                .messages()
                .list(userId="me", labelIds=["INBOX"], q="is:unread")
                .execute()
            )
            messages = results.get("messages", [])

            if not messages:
                logger.info("No new emails found.")
                return
           
            msgs = []

            unreadable_ids = []
            for message in messages:
                msg = (
                    service.users()
                    .messages()
                    .get(userId="me", id=message["id"], format="raw")
                    .execute()
                )

                if raw_email:
                    msgs.append(msg)
                    continue

                try:
                    raw_bytes = base64.urlsafe_b64decode(msg["raw"])
                    email_message = email.message_from_bytes(raw_bytes)

                    subject = self.read_subject(raw_bytes, email_message)
                    # str(): a header with raw non-ASCII bytes comes back as a
                    # Header object, which can't be sent or stored as JSON.
                    message_id = self._header_text(email_message["Message-ID"])

                    address_fields = {
                        field: self.extract_email_address(
                            ", ".join(str(v) for v in email_message.get_all(field) or []),
                            # Every From entry must be read: it is what gets authorized.
                            strict=field == "From",
                        ) for field in ["To", "From", "Cc"]
                    }
                    if len(email_message.get_all("From") or []) > 1:
                        # Others may go by the other From: names nobody.
                        address_fields["From"] = []
                
                    body = self.text_body(email_message)

                    id = msg["id"]
                    thread_id = msg["threadId"]

                    msg_namespace = SimpleNamespace(
                        **address_fields,
                        # Kept so a From that won't parse can be logged as sent.
                        raw_from=str(email_message.get("From", ""))[:MAX_HEADER_CHARS],
                        subject=subject,
                        body=body,
                        id=id,
                        thread_id=thread_id,
                        message_id=message_id,
                        in_reply_to=self._header_text(
                            email_message.get("In-Reply-To") or email_message.get("References")
                        ),
                        auto_reply=self.is_auto_reply(email_message),
                    )
                except Exception:
                    # One unreadable email (sent by anyone, before any sender
                    # check) must not stop the others on every run: set it aside.
                    logger.exception(f"Could not parse email {message['id']}; archiving it.")
                    unreadable = SimpleNamespace(id=message["id"])
                    try:
                        self.mark_email_as_read(unreadable)
                        self.archive_email(unreadable)
                    except Exception:
                        logger.exception(f"Could not archive unreadable email {message['id']}.")
                    unreadable_ids.append(message["id"])
                    continue
                msgs.append(msg_namespace)

            if unreadable_ids:
                # Not answered (their senders weren't checked), but not lost.
                # One notice per run, however many, so they can't flood it.
                try:
                    self.send_notification(
                        subject="Email could not be read",
                        body=(
                            f"{len(unreadable_ids)} email(s) failed to parse with an error and "
                            "were archived without being handled. Find them in All Mail: "
                            + ", ".join(unreadable_ids[:20])
                        ),
                    )
                except Exception:
                    logger.exception("Could not send the unreadable-email notice.")

            logger.info(f"Found {len(msgs)} new emails.")
            logger.debug(f"Email details: {msgs}")
            return msgs

        except HttpError as error:
            logger.info(f"An error occurred: {error}")

    def mark_email_as_read(self, email):
        """Marks an email as read."""
        logger.info(f"Marking email with ID {email.id} as read...")
        logger.debug(f"Email ID: {email.id}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
            service.users().messages().modify(
                userId="me", id=email.id, body={"removeLabelIds": ["UNREAD"]}
            ).execute()
            logger.info(f"Email with ID {email.id} marked as read.")

        except HttpError as error:
            logger.info(f"An error occurred: {error}")

    def archive_email(self, email):
        """Archives an email."""
        logger.info(f"Archiving email with ID {email.id}...")
        logger.debug(f"Email ID: {email.id}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
            service.users().messages().modify(
                userId="me", id=email.id, body={"removeLabelIds": ["INBOX"]}
            ).execute()
            logger.info(f"Email with ID {email.id} archived.")

        except HttpError as error:
            logger.info(f"An error occurred: {error}")

    def delete_email(self, email):
        """Deletes an email."""
        logger.info(f"Deleting email with ID {email.id}...")
        logger.debug(f"Email ID: {email.id}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)
            service.users().messages().delete(userId="me", id=email.id).execute()
            logger.info(f"Email with ID {email.id} deleted.")

        except HttpError as error:
            logger.info(f"An error occurred: {error}")

    _mailbox = staticmethod(mailbox)

    @classmethod
    def _is_own_address(cls, address, me):
        """True for any address that may reach the scheduler, plus-tagged or not.
        Errs toward True: leaving one out of a reply is always safe."""
        def untagged(a):
            local, _, domain = a.strip().lower().partition('@')
            return cls._mailbox(f"{local.split('+')[0]}@{domain}")
        return untagged(address) == untagged(me)

    def _in_contacts_for_copy(self, address):
        """The contacts check for copying someone on a reply. Any error means
        "couldn't confirm": a reply must not fail over the Cc check after its
        action already ran."""
        try:
            return self.is_sender_authorized(address)
        except Exception:
            logger.exception(f"Could not check contacts for {address}; not copying them.")
            return False

    def _reply_recipients(self, email, me, user_tag, reply_all=True):
        """Reply-all recipients as (to, cc, left_off): the sender, the others on
        the email, and the others who were not copied.

        Every address of the scheduler itself is dropped, in any spelling that
        reaches its mailbox, so one user's tag is never shown to the other people
        on a reply. Only the sender is checked before an email is acted on, so
        anyone else is copied only if they pass the same two checks a sender
        does (the contacts label and this user's authorized senders):
        otherwise a spoofed sender could Cc an outsider and get the user's
        schedule back.
        """
        cls = type(self)
        seen = set()
        left_off = []

        def keep(addresses, check_allowed):
            kept = []
            for address in addresses or []:
                mailbox = cls._mailbox(address)
                if cls._is_own_address(address, me) or mailbox in seen:
                    continue
                seen.add(mailbox)
                if check_allowed and not (
                    user_tag
                    and is_sender_allowed(address, user_tag, normalize=cls._mailbox)
                    and self._in_contacts_for_copy(address)
                ):
                    logger.warning(f"Not copying {address} on the reply: not authorized for '{user_tag}'.")
                    left_off.append(address)
                    continue
                kept.append(address)
            return kept

        # Only the first From address is the one checked before acting on an
        # email; any other one is treated like a co-recipient.
        senders = list(email.From or [])
        to = keep(senders[:1], check_allowed=False)
        if not reply_all:
            return to, [], []
        others = (
            senders[1:]
            + list(getattr(email, "To", None) or [])
            + list(getattr(email, "Cc", None) or [])
        )
        cc = keep(others, check_allowed=True)
        if not to:
            return cc, [], left_off
        return to, cc, left_off

    def reply_to_email(
        self, email, reply_plaintext, reply_html=None, subject=None, user_tag=None, reply_all=True,
        auto_submitted=False,
    ):
        """Replies to an email: to its sender, and with reply_all to the others on it.
        auto_submitted marks it as an automatic answer (RFC 3834), which
        responders won't answer but which some forwarding rules and lists
        drop, so it is only for answers nobody needs to keep."""
        logger.info(f"Replying to email with ID {email.id}...")
        logger.debug(f"Reply content: {reply_plaintext}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)

            me = self.user.lower()
            to, cc, left_off = self._reply_recipients(email, me, user_tag, reply_all)
            if not to:
                logger.info(f"No one to reply to for email {email.id}; not sending.")
                return None
            if left_off:
                # Tell the sender, so a missing person is noticed rather than
                # only logged. A count, not the addresses: those are whatever the
                # sender wrote, and a spoofed sender could plant text in this email.
                count = len(left_off)
                who = "1 person" if count == 1 else f"{count} people"
                note = (
                    f"I didn't copy {who} from your email on this reply because "
                    "I couldn't confirm they're authorized for this account."
                )
                reply_plaintext = f"{reply_plaintext}\n\n{note}"
                if reply_html:
                    reply_html = f"{reply_html}\n<p>{html.escape(note)}</p>"

            message = EmailMessage()
            message.set_content(reply_plaintext)

            if reply_html:
                message.add_alternative(reply_html, subtype="html")

            # Use plus-tagged From address for user context
            if user_tag and user_tag != "default":
                local_part, domain = me.split('@', 1)
                from_address = f"{local_part}+{user_tag}@{domain}"
            else:
                from_address = me

            logger.debug(f"Replying to email as: {from_address}")

            message['To'] = ", ".join(to)
            if cc:
                message['Cc'] = ", ".join(cc)
            message['From'] = from_address
            if auto_submitted:
                # RFC 3834: tells out-of-office responders not to answer the bot.
                message['Auto-Submitted'] = 'auto-replied'
            message['Subject'] = self.clean_subject(subject or email.subject)
            message['References'] = email.message_id
            message['In-Reply-To'] = email.message_id

            logger.debug(f"Message headers: {message.items()}")

            encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode()

            create_message = {"raw": encoded_message, "threadId": email.thread_id}

            # pylint: disable=E1101
            send_message = (
                service.users()
                .messages()
                .send(userId="me", body=create_message)
                .execute()
            )

            logger.info(f"Replied to email with ID {email.id}.")
            return send_message
        except HttpError as error:
            logger.info(f"An error occurred: {error}")

    def send_notification(self, subject, body, user_tag=None):
        """Sends a notification email to the system's own inbox."""
        logger.info(f"Sending notification: {subject}")
        if not self.creds:
            self.authenticate_email()

        try:
            service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)

            me = self.user.lower()
            if user_tag and user_tag != "default":
                local_part, domain = me.split('@', 1)
                from_address = f"{local_part}+{user_tag}@{domain}"
            else:
                from_address = me

            # Determine if this is a failure notification
            s = (subject or "").lower()
            b = (body or "").lower()
            is_failure = any(k in s or k in b for k in ("fail", "failed", "error", "exception"))

            # If failure, append recent logs to the body to aid diagnosis
            if is_failure:
                try:
                    logs_tail = self._tail_logs()
                    if logs_tail:
                        body = f"{body}\n\nRecent logs:\n{logs_tail}"
                except Exception:
                    logger.warning("Could not read recent logs to append to notification.")

            # Build and send main notification (to self)
            message = EmailMessage()
            message.set_content(body)

            message['To'] = me
            message['From'] = from_address
            message['Auto-Submitted'] = 'auto-generated'
            message['Subject'] = subject

            encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode()
            create_message = {"raw": encoded_message}

            send_message = (
                service.users()
                .messages()
                .send(userId="me", body=create_message)
                .execute()
            )

            logger.info(f"Notification sent: {subject}")

            # Only notify webmaster for failures (avoid webmaster spam on successes)
            if self.webmaster and is_failure:
                try:
                    wm_message = EmailMessage()
                    wm_message.set_content(body)
                    wm_message['To'] = self.webmaster
                    wm_message['From'] = from_address
                    wm_message['Auto-Submitted'] = 'auto-generated'
                    wm_message['Subject'] = subject

                    encoded_wm = base64.urlsafe_b64encode(wm_message.as_bytes()).decode()
                    create_wm = {"raw": encoded_wm}

                    service.users().messages().send(userId="me", body=create_wm).execute()
                    logger.info(f"Notification also sent to webmaster: {self.webmaster}")
                except HttpError as error:
                    logger.error(f"Failed to send notification to webmaster {self.webmaster}: {error}")

            return send_message
        except HttpError as error:
            logger.error(f"Failed to send notification: {error}")

    def _tail_logs(self, n_lines=200, max_chars=5000, logs_dir="logs"):
        """Return the tail of the most recent log file in `logs_dir`.

        - Looks for the newest .txt file in the directory.
        - Returns up to `n_lines` lines, truncated to `max_chars` characters.
        """
        try:
            pattern = os.path.join(logs_dir, "*.txt")
            files = glob.glob(pattern)
            if not files:
                return ""
            # If filenames look like YYYY-MM-DD.txt, prefer lexicographically
            # latest (deterministic and works across filesystems). Otherwise
            # fall back to modification/creation time.
            basenames = [os.path.splitext(os.path.basename(p))[0] for p in files]
            if all(len(b) == 10 and b[4] == '-' and b[7] == '-' and b.replace('-', '').isdigit() for b in basenames):
                latest = max(files, key=lambda p: os.path.basename(p))
            else:
                latest = max(files, key=lambda p: max(os.path.getmtime(p), os.path.getctime(p)))
            with open(latest, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            tail_lines = lines[-n_lines:]
            tail = "".join(tail_lines)
            if len(tail) > max_chars:
                # keep the last max_chars characters
                tail = tail[-max_chars:]
            return tail
        except Exception as e:
            logger.debug(f"Error tailing logs: {e}")
            return ""

    def _load_webmaster_config(self, config_file="webmaster.json"):
        """Load an optional webmaster configuration file containing an email address.

        Expected format: {"email": "name@example.com"}
        """
        try:
            if os.path.exists(config_file):
                with open(config_file, "r") as fh:
                    cfg = json.load(fh)
                email_addr = cfg.get("email")
                if email_addr:
                    self.webmaster = email_addr
                    logger.info(f"Loaded webmaster config: {self.webmaster}")
                else:
                    logger.info("webmaster.json present but no 'email' key found.")
            else:
                logger.debug(f"No webmaster config found at {config_file}.")
        except Exception as e:
            logger.warning(f"Failed to load webmaster config {config_file}: {e}")

    @staticmethod
    def read_subject(raw_bytes, message):
        """The Subject as text. Read with the modern policy, which decodes raw
        UTF-8 and encoded words itself; the older parser's 8-bit handling
        differs between Python versions."""
        try:
            modern = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            return EmailClient.clean_subject(str(modern["Subject"] or ""))
        except Exception:
            return EmailClient.clean_subject(message["Subject"])

    @staticmethod
    def clean_subject(raw):
        """A Subject header as plain one-line text: encoded words decoded and
        folding removed (a header value may not contain a line break)."""
        if raw is None:
            return ""

        def decode(chunk, charset):
            if isinstance(chunk, str):
                return chunk
            # Raw 8-bit headers come back as "unknown-8bit": almost always UTF-8.
            for name in ([charset] if charset and charset != "unknown-8bit" else []) + ["utf-8"]:
                try:
                    return chunk.decode(name)
                except (LookupError, UnicodeDecodeError):
                    continue
            return chunk.decode("latin-1")

        try:
            text = "".join(decode(chunk, charset) for chunk, charset in decode_header(raw))
        except Exception:
            text = str(raw)
        # Capped: subjects are anyone's to write, and patterns read them.
        return re.sub(r"[\r\n]+[ \t]*", " ", text).strip()[:MAX_HEADER_CHARS]

    @staticmethod
    def is_auto_reply(headers):
        """True for machine-sent mail (out-of-office, vacation responders),
        which must never be acted on or answered: the answer could loop."""
        # Only "auto-replied": "auto-generated" also marks a user's own
        # automations (a script or mail rule sending a request).
        auto_submitted = str(headers.get("Auto-Submitted", "") or "").strip().lower()
        if auto_submitted.startswith("auto-replied"):
            return True
        # Exchange marks its out-of-office replies auto-generated; a user's own
        # automation sending a new request has no In-Reply-To. Not
        # X-Auto-Response-Suppress alone: some clients put it on all mail.
        if headers.get("In-Reply-To") and auto_submitted.startswith("auto-generated"):
            return True
        if headers.get("X-Autoreply") or headers.get("X-Autorespond"):
            return True
        # Not "bulk" or "list": requests relayed through a group carry those.
        precedence = str(headers.get("Precedence", "") or "").strip().lower()
        return precedence == "auto_reply"

    @staticmethod
    def _split_address_header(value):
        """Splits an address header into entries at commas outside quotes,
        angle brackets and comments. A comment left open (a ":(" in a name)
        is not honored, nor then are unbalanced quotes."""
        for honor_quotes, honor_comments in ((True, True), (True, False), (False, False)):
            parts, current, in_quote, in_angle, depth = [], [], False, False, 0
            for char in value:
                if char == '"' and honor_quotes and not in_angle:
                    in_quote = not in_quote
                elif char == "<" and not in_quote:
                    in_angle = True
                elif char == ">" and not in_quote:
                    in_angle = False
                elif char == "(" and not in_quote and honor_comments:
                    depth += 1
                elif char == ")" and not in_quote and depth:
                    depth -= 1
                if char == "," and not in_quote and not in_angle and not depth:
                    parts.append("".join(current))
                    current = []
                else:
                    current.append(char)
            parts.append("".join(current))
            if not in_quote and not depth:
                return parts
        return parts

    @staticmethod
    def _entry_address(entry):
        """The one address an address-header entry names, or None when it
        names none or is ambiguous. Ambiguous entries are dropped, never
        guessed at: the sender's address is what gets authorized."""
        # Comments ("(...)") are not part of the address and can hide one.
        # One pass with a depth counter: nested comments can't make it slow.
        # Parentheses inside a quoted name or the brackets are not comments,
        # and one left open (a ":(" in a name) is not a comment either.
        entry = entry[:MAX_HEADER_CHARS]
        kept, depth, in_quote, in_angle = [], 0, False, False
        for char in entry:
            if not depth and char == '"' and not in_angle:
                in_quote = not in_quote
            elif not depth and not in_quote and char in "<>":
                in_angle = char == "<"
            elif not in_quote and not in_angle and char == "(":
                depth += 1
                continue
            elif not in_quote and not in_angle and char == ")" and depth:
                depth -= 1
                continue
            if not depth:
                kept.append(char)
        if not depth:
            entry = "".join(kept)
        # A quoted display name may hold anything, brackets included.
        entry = re.sub(r'"[^"]*"', " ", entry)
        brackets = re.findall(r"<([^<>]*)>", entry)
        outside = re.sub(r"<[^<>]*>", " ", entry)
        outside_tokens = [
            t.strip(",;'\"") for t in outside.split()
            # No "." in the domain's classes, so a run of dots can't backtrack.
            if re.fullmatch(r"[^\s@<>\"']+@[^\s@<>\"'.]+(?:\.[^\s@<>\"'.]+)+", t.strip(",;'\""))
        ]
        # Anything else address-like (a bracket left open, a stray ">") may
        # be read as an address elsewhere: ambiguous. A lone "@", "@handle"
        # or "Team@Acme" in a name is fine.
        if sum(bool(_ADDRESS_LIKE.search(t)) for t in outside.split()) != len(outside_tokens):
            return None
        if brackets:
            address = brackets[-1].strip()
            if any(b.strip().lower() != address.lower() for b in brackets):
                return None
            if not ADDRESS_RE.fullmatch(address):
                return None
            # Any other address outside the brackets makes it ambiguous.
            if any(t.lower() != address.lower() for t in outside_tokens):
                return None
            return address
        if len(outside_tokens) != 1:
            return None
        address = outside_tokens[0]
        return address if ADDRESS_RE.fullmatch(address) else None

    @staticmethod
    def _header_text(value):
        """A header's value as one line of text, or None when it is absent."""
        if value is None:
            return None
        return re.sub(r"[\r\n]+[ \t]*", " ", str(value)).strip()[:MAX_HEADER_CHARS] or None

    @staticmethod
    def extract_email_address(emails, strict=False):
        """Extracts the email addresses from address headers.

        Each entry gives the address in its angle brackets, or its one bare
        address. A display name is never taken as an address, and an entry
        that names more than one is dropped rather than guessed at. Parsed
        here rather than with email.utils, whose handling of malformed
        headers differs between Python versions.

        Args:
            emails: A header string, or a list of header strings or addresses
            strict: Return nothing at all if any entry can't be read, so a
                From naming another mailbox can't pass as its one readable
                address

        Returns:
            list: List of extracted email addresses, without duplicates
        """
        if emails is None:
            return []
        values = emails if isinstance(emails, list) else [emails]
        result = []
        for value in values:
            if not value:
                continue
            value = str(value)
            if len(value) > MAX_HEADER_CHARS:
                if strict:
                    # What lies past the cap would go unread: names nobody.
                    return []
                logger.warning(f"Address header over {MAX_HEADER_CHARS} characters; reading only its start.")
            for part in EmailClient._split_address_header(value[:MAX_HEADER_CHARS]):
                address = EmailClient._entry_address(part)
                # An unreadable entry holding nothing address-like is part of
                # a name with a comma in it ("Smith, John <j@x.com>").
                if strict and address is None and _ADDRESS_LIKE.search(part):
                    return []
                if address and address.lower() not in (a.lower() for a in result):
                    result.append(address)
        return result

    @staticmethod
    def _body_parts(message):
        """The message's own body parts: not attachments, and nothing inside
        an attached email (an Outlook forward-as-attachment, say)."""
        if message.get_content_type() == "message/rfc822":
            return []
        if (message.get_content_disposition() or "").lower() == "attachment":
            return []
        if message.is_multipart():
            parts = []
            for part in message.get_payload():
                parts += EmailClient._body_parts(part)
            return parts
        return [message]

    @staticmethod
    def text_body(message):
        """The message's text, as before: its first text/plain body part, or a
        single-part message's payload. Never an attachment or text inside an
        attached email (an Outlook forward-as-attachment, say)."""
        parts = EmailClient._body_parts(message)
        if message.is_multipart():
            parts = [part for part in parts if part.get_content_type() == "text/plain"]
        for part in parts[:1]:
            payload = part.get_payload(decode=True)
            if payload is None:
                return ""
            payload = payload[:MAX_BODY_BYTES]
            charset = part.get_content_charset() or "utf-8"
            try:
                return payload.decode(charset, errors="replace")
            except LookupError:
                return payload.decode("utf-8", errors="replace")
        return ""


# Example usage:
# receiver = GmailEventReceiver()
# new_emails = receiver.read_new_emails()
# print(new_emails)
