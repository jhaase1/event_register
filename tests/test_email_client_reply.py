import pytest
import base64
import email as email_lib
from email import policy
from types import SimpleNamespace

import email_client

SCHEDULER = "scheduler@example.com"
ALLOWED = {"robin@example.com", "sam@example.com"}


class _FakeGmail:
    def __init__(self):
        self.sent = None

    def users(self):
        return self

    def messages(self):
        return self

    def send(self, userId, body):
        self.sent = body
        return self

    def execute(self):
        return {"id": "sent"}


def _reply(
    monkeypatch, original, user_tag="default", scheduler=SCHEDULER, allowed=ALLOWED, contacts=None,
    **reply_kwargs,
):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    monkeypatch.setattr(
        "user_config.load_user_config",
        lambda tag: {"email": "owner@example.com", "authorized_senders": sorted(allowed)}
        if tag == user_tag else None,
    )
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = scheduler
    # The contact list (the real matcher runs on it): by default the same
    # people as the user's config.
    in_contacts = allowed if contacts is None else contacts
    client._contacts_cache = {email_client.EmailClient._mailbox(a) for a in in_contacts}
    client.reply_to_email(original, "hello", user_tag=user_tag, **reply_kwargs)
    raw = base64.urlsafe_b64decode(service.sent["raw"])
    return email_lib.message_from_bytes(raw, policy=policy.default)


def _text(message):
    return message.get_body(("plain",)).get_content() if message.is_multipart() else message.get_content()


def _original(From, To=(), Cc=()):
    return SimpleNamespace(
        From=list(From), To=list(To), Cc=list(Cc),
        id="1", subject="Mon, Jan 4th 9:30a - 11a",
        message_id="<m@x>", thread_id="t",
    )


def test_reply_goes_to_sender_and_other_recipients(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"],
        To=["Scheduler@example.com", "robin@example.com"],
    ))

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"


def test_reply_never_includes_any_scheduler_address(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"],
        To=["scheduler+alice@example.com"],
        Cc=["SCHEDULER+bob@example.com", "robin@example.com", "scheduler@example.com"],
    ), user_tag="alice")

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"
    assert "alice" not in (sent["Cc"] or "") and "bob" not in (sent["Cc"] or "")


def test_reply_drops_duplicate_recipients(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"],
        To=["John@example.com", "robin@example.com"],
        Cc=["robin@example.com"],
    ))

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"


def test_reply_without_other_recipients_has_no_cc(monkeypatch):
    sent = _reply(monkeypatch, _original(From=["john@example.com"], To=[SCHEDULER]))

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] is None


def test_stored_request_without_to_or_cc_still_replies_to_sender(monkeypatch):
    original = SimpleNamespace(
        From=["john@example.com"], id="1", subject="s", message_id="<m@x>", thread_id="t",
    )

    sent = _reply(monkeypatch, original)

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] is None


def test_reply_does_not_copy_recipients_unauthorized_for_the_user(monkeypatch):
    # Only the sender is checked before acting, so a spoofed sender could
    # otherwise Cc an outsider and get the user's schedule back.
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"],
        To=[SCHEDULER, "robin@example.com"],
        Cc=["attacker@evil.com"],
    ))

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"
    assert "I didn't copy 1 person" in _text(sent)
    assert "attacker@evil.com" not in _text(sent)


def test_reply_without_user_tag_copies_nobody(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=["robin@example.com"],
    ), user_tag=None)

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] is None


def test_gmail_spellings_of_the_scheduler_are_never_copied(monkeypatch):
    scheduler = "robin.pickleball.scheduler@gmail.com"
    aliases = [
        "robinpickleballscheduler+alice@gmail.com",
        "Robin.Pickleball.Scheduler+bob@googlemail.com",
        "r.o.b.i.n.pickleball.scheduler@gmail.com",
    ]

    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=aliases, Cc=["robin@example.com"],
    ), scheduler=scheduler, allowed=ALLOWED | {a.lower() for a in aliases})

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"


def test_dots_only_ignored_for_gmail(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=["sch.eduler@example.com", "robin@example.com"],
    ), allowed=ALLOWED | {"sch.eduler@example.com"})

    assert sent["Cc"] == "sch.eduler@example.com, robin@example.com"


def test_recipient_authorized_under_another_gmail_spelling_is_copied(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=[SCHEDULER, "RobinRyan@googlemail.com"],
    ), allowed={"robin.ryan@gmail.com"})

    assert sent["Cc"] == "RobinRyan@googlemail.com"
    assert "didn't copy" not in _text(sent)


def test_same_mailbox_twice_is_copied_once(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=["robin.ryan@gmail.com"], Cc=["robinryan@gmail.com"],
    ), allowed={"robin.ryan@gmail.com"})

    assert sent["Cc"] == "robin.ryan@gmail.com"


def test_left_off_note_is_added_to_html_too(monkeypatch):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    monkeypatch.setattr(
        "user_config.load_user_config",
        lambda tag: {"email": "owner@example.com", "authorized_senders": []},
    )
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = SCHEDULER
    client.reply_to_email(
        _original(From=["john@example.com"], To=["<x>@evil.com"]),
        "hello", reply_html="<p>hello</p>", user_tag="default",
    )
    sent = email_lib.message_from_bytes(
        base64.urlsafe_b64decode(service.sent["raw"]), policy=policy.default
    )

    assert sent["Cc"] is None
    html_body = sent.get_body(("html",)).get_content()
    assert "I didn&#x27;t copy 1 person" in html_body
    assert "evil.com" not in html_body


def test_plus_tag_is_a_separate_mailbox_outside_gmail(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=[SCHEDULER, "ops+external@corp.com", "ops@corp.com"],
    ), allowed={"ops@corp.com"})

    assert sent["Cc"] == "ops@corp.com"
    assert "I didn't copy 1 person" in _text(sent)


def test_plus_tagged_scheduler_is_never_copied_on_any_domain(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=["Scheduler+alice@example.com", "robin@example.com"],
    ), allowed=ALLOWED | {"scheduler+alice@example.com"})

    assert sent["Cc"] == "robin@example.com"


def test_display_name_that_looks_like_an_address_is_not_a_recipient():
    parsed = email_client.EmailClient.extract_email_address(
        '"robin@example.com" <robin.personal@other.com>, Bob <bob@x.com>'
    )

    assert parsed == ["robin.personal@other.com", "bob@x.com"]


def test_only_first_from_address_skips_the_authorization_check(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com", "outsider@evil.com"], To=[SCHEDULER, "robin@example.com"],
    ))

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] == "robin@example.com"


def test_auto_reply_headers_are_detected():
    is_auto = email_client.EmailClient.is_auto_reply

    assert is_auto({"Auto-Submitted": "auto-replied"})
    assert is_auto({"X-Autoreply": "yes"})
    assert not is_auto({"Auto-Submitted": "no"})
    assert not is_auto({})


def test_reply_all_off_answers_only_the_sender(monkeypatch):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = SCHEDULER
    client.reply_to_email(
        _original(From=["john@example.com"], To=[SCHEDULER, "robin@example.com"], Cc=["x@evil.com"]),
        "hello", user_tag="default", reply_all=False,
    )
    sent = email_lib.message_from_bytes(
        base64.urlsafe_b64decode(service.sent["raw"]), policy=policy.default
    )

    assert sent["To"] == "john@example.com"
    assert sent["Cc"] is None
    assert "didn't copy" not in _text(sent)


def test_from_header_without_angle_brackets_still_parses():
    assert email_client.EmailClient.extract_email_address("John john@x.com") == ["john@x.com"]


def test_unparseable_header_falls_back_to_finding_the_address():
    extract = email_client.EmailClient.extract_email_address

    assert extract('Jo"hn <j@x.com>') == ["j@x.com"]
    assert extract("john@x.com <john@x.com>") == ["john@x.com"]


def test_list_precedence_is_not_an_auto_reply():
    is_auto = email_client.EmailClient.is_auto_reply

    assert not is_auto({"Precedence": "list"})
    assert is_auto({"Precedence": "auto_reply"})


def test_automatic_answers_tell_auto_responders_not_to_answer(monkeypatch):
    sent = _reply(monkeypatch, _original(From=["john@example.com"]), auto_submitted=True)

    assert sent["Auto-Submitted"] == "auto-replied"


def test_confirmations_are_not_marked_automatic(monkeypatch):
    # Some forwarding rules and lists drop Auto-Submitted mail.
    sent = _reply(monkeypatch, _original(From=["john@example.com"]))

    assert sent["Auto-Submitted"] is None


def test_malformed_entry_next_to_a_normal_one_keeps_both():
    extract = email_client.EmailClient.extract_email_address

    assert extract("Sched sched+bob@gmail.com, Robin <robin@x.com>") == [
        "sched+bob@gmail.com", "robin@x.com",
    ]


def test_unquoted_address_like_display_name_is_not_the_sender():
    # Two different addresses in one entry: ambiguous, so neither is used.
    extract = email_client.EmailClient.extract_email_address

    assert extract("robin@x.com <attacker@evil.com>") == []


def test_quoted_comma_in_display_name_does_not_split_the_entry():
    extract = email_client.EmailClient.extract_email_address

    assert extract('"Haase, John" <j@x.com>, r@y.com') == ["j@x.com", "r@y.com"]


def test_auto_generated_mail_from_a_users_automation_is_not_an_auto_reply():
    assert not email_client.EmailClient.is_auto_reply({"Auto-Submitted": "auto-generated"})


def test_odd_bracketed_address_never_falls_back_to_the_display_name():
    extract = email_client.EmailClient.extract_email_address

    assert extract('"robin@x.com" <attacker@evil.com.>') == []
    assert extract('"robin@x.com" <a!b@evil.com>') == ["a!b@evil.com"]
    assert extract('"robin@x.com" <not an address>') == []


def test_reply_all_off_never_promotes_co_recipients(monkeypatch):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = SCHEDULER
    client.reply_to_email(
        _original(From=[SCHEDULER], To=["robin@example.com"], Cc=["sam@example.com"]),
        "hello", user_tag="default", reply_all=False,
    )

    assert service.sent is None


def test_folded_and_encoded_subject_is_cleaned(monkeypatch):
    clean = email_client.EmailClient.clean_subject

    assert clean("Re: Event Registration Confirmation: Wed, Dec 3rd 6:00pm -\r\n 7:30pm") == (
        "Re: Event Registration Confirmation: Wed, Dec 3rd 6:00pm - 7:30pm"
    )
    assert clean("=?utf-8?q?R=C3=A9ponse_automatique_:_hi?=") == "Réponse automatique : hi"

    sent = _reply(monkeypatch, SimpleNamespace(
        From=["john@example.com"], To=[], Cc=[], id="1", message_id="<m@x>", thread_id="t",
        subject="Re: long -\r\n folded",
    ))
    assert sent["Subject"] == "Re: long - folded"


def test_exchange_out_of_office_is_an_auto_reply():
    is_auto = email_client.EmailClient.is_auto_reply

    assert is_auto({"Auto-Submitted": "auto-generated", "In-Reply-To": "<m@x>"})
    # Some clients put this on all mail, so alone it's not enough.
    assert not is_auto({"X-Auto-Response-Suppress": "All", "In-Reply-To": "<m@x>"})


def test_address_hidden_in_a_comment_is_never_the_sender():
    extract = email_client.EmailClient.extract_email_address

    assert extract("attacker@evil.com (<robin@trusted.com>)") == ["attacker@evil.com"]
    assert extract("a@b.com (Comment, here), c@d.com") == ["a@b.com", "c@d.com"]


def test_bare_entry_with_two_addresses_is_dropped():
    extract = email_client.EmailClient.extract_email_address

    assert extract("robin@trusted.com attacker@evil.com") == []
    assert extract('"robin@trusted.com" attacker@evil.com') == ["attacker@evil.com"]


def test_odd_but_whole_address_is_kept_whole():
    assert email_client.EmailClient.extract_email_address("<robin!x@trusted.com>") == [
        "robin!x@trusted.com"
    ]


def _mime(content_type, payload, charset="utf-8"):
    from email.message import Message
    message = Message()
    message.set_type(content_type)
    message.set_payload(payload.encode(charset))
    message.set_param("charset", charset)
    return message


def test_plain_text_part_is_preferred():
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    message = MIMEMultipart("alternative")
    message.attach(MIMEText("plain words", "plain"))
    message.attach(MIMEText("<p>html words</p>", "html"))

    assert email_client.EmailClient.text_body(message) == "plain words"


def test_stray_at_sign_in_display_name_is_not_a_second_address():
    extract = email_client.EmailClient.extract_email_address

    assert extract("John @ Acme <john@x.com>") == ["john@x.com"]
    assert extract("Sched @handle <bot+john@gmail.com>") == ["bot+john@gmail.com"]


def test_attachments_and_attached_emails_are_not_the_body():
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.message import MIMEMessage

    message = MIMEMultipart("mixed")
    message.attach(MIMEText("<p>Jan 6 1-2pm please</p>", "html"))
    notes = MIMEText("cancel Jan 9 1-2pm", "plain")
    notes.add_header("Content-Disposition", "attachment", filename="notes.txt")
    message.attach(notes)
    message.attach(MIMEMessage(MIMEText("cancel Jan 10 1-2pm", "plain")))

    # HTML-only bodies aren't read (as before); the attachments never are.
    assert "cancel" not in email_client.EmailClient.text_body(message)


def test_co_recipient_without_the_contacts_label_is_not_copied(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=[SCHEDULER, "robin@example.com"],
    ), contacts=set())

    assert sent["Cc"] is None
    assert "I didn't copy 1 person" in _text(sent)


def test_multipart_without_boundary_does_not_crash():
    message = email_lib.message_from_string(
        "Content-Type: multipart/mixed\n\nhello Jan 6 1-2pm"
    )

    assert isinstance(email_client.EmailClient.text_body(message), str)


def test_quoted_display_name_holding_the_same_address_is_fine():
    assert email_client.EmailClient.extract_email_address(
        '"John Smith <john@x.com>" <john@x.com>'
    ) == ["john@x.com"]


def test_hostile_inputs_parse_quickly():
    import time

    start = time.perf_counter()
    email_client.EmailClient.extract_email_address("(" * 20000 + ")" * 20000 + " a@b.com")
    from user_intent import extract_user_intent
    extract_user_intent(SimpleNamespace(subject="x", body="On " + "@" * 50000))

    assert time.perf_counter() - start < 5


def test_contact_stored_with_another_gmail_spelling_is_copied(monkeypatch):
    sent = _reply(monkeypatch, _original(
        From=["john@example.com"], To=[SCHEDULER, "Robin.Ryan@gmail.com"],
    ), allowed={"robinryan@gmail.com"}, contacts={"robinryan@gmail.com"})

    assert sent["Cc"] == "Robin.Ryan@gmail.com"


def test_unreadable_contacts_say_unconfirmed_not_unauthorized(monkeypatch):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    monkeypatch.setattr(
        "user_config.load_user_config",
        lambda tag: {"email": "owner@example.com", "authorized_senders": ["robin@example.com"]},
    )
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = SCHEDULER
    client._contact_mailboxes = lambda: None
    client.reply_to_email(
        _original(From=["john@example.com"], To=[SCHEDULER, "robin@example.com"]),
        "hello", user_tag="default",
    )
    sent = email_lib.message_from_bytes(
        base64.urlsafe_b64decode(service.sent["raw"]), policy=policy.default
    )

    assert sent["Cc"] is None
    assert "couldn't confirm" in _text(sent)


def test_contacts_are_read_once_per_client(monkeypatch):
    calls = []

    class People:
        def people(self):
            return self

        def connections(self):
            return self

        def list(self, **_kwargs):
            calls.append(1)
            return self

        def execute(self):
            return {"connections": [{"emailAddresses": [{"value": "a@x.com"}]}]}

    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: People())
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()

    assert client.is_sender_authorized("a@x.com")
    assert not client.is_sender_authorized("b@x.com")
    assert len(calls) == 1


def test_single_quoted_display_name_repeating_the_address_is_fine():
    assert email_client.EmailClient.extract_email_address("'robin@x.com' <robin@x.com>") == [
        "robin@x.com"
    ]


def test_raw_utf8_subject_is_not_garbled():
    message = email_lib.message_from_bytes(
        "Subject: Caf\u00e9 Jan 6 1-2pm\nFrom: a@b.com\n\nhi".encode("utf-8")
    )

    assert email_client.EmailClient.clean_subject(message["Subject"]) == "Caf\u00e9 Jan 6 1-2pm"


def test_parenthesis_inside_quoted_name_is_not_a_comment():
    extract = email_client.EmailClient.extract_email_address

    assert extract('"Smith :-(" <a@b.com>') == ["a@b.com"]
    assert extract('"Ryan, Robin (Contractor" <r@b.com>') == ["r@b.com"]


def test_contacts_network_error_retries_senders_but_never_fails_a_reply(monkeypatch):
    import pytest

    def broken(*_a, **_k):
        raise ConnectionError("network down")

    monkeypatch.setattr(email_client, "build", broken)
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()

    # A sender check raises, so the email is retried rather than archived.
    with pytest.raises(ConnectionError):
        client.is_sender_authorized("robin@example.com")
    # The copy check just leaves the person off.
    assert client._in_contacts_for_copy("robin@example.com") is False


def test_unparseable_email_is_archived_and_reported(monkeypatch):
    class Gmail:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **_k):
            self.result = {"messages": [{"id": "bad-1"}, {"id": "bad-2"}]}
            return self

        def get(self, **_k):
            self.result = {"raw": "not base64 at all!", "threadId": "t"}
            return self

        def execute(self):
            return self.result

    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: Gmail())
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    handled, notices = [], []
    client.mark_email_as_read = lambda e: handled.append(("read", e.id))

    def archive(e):
        if e.id == "bad-1":
            raise ConnectionError("network down")
        handled.append(("archived", e.id))

    client.archive_email = archive
    client.send_notification = lambda subject, body, user_tag=None: notices.append(subject)

    # An archive that fails doesn't stop the batch, and the two get one notice.
    assert client.read_new_emails() == []
    assert handled == [("read", "bad-1"), ("read", "bad-2"), ("archived", "bad-2")]
    assert notices == ["Email could not be read"]


def test_raw_utf8_subject_reads_with_the_modern_policy():
    raw = b"Subject: Caf\xc3\xa9 Dec 3\nFrom: a@b.com\n\nx"
    message = email_lib.message_from_bytes(raw)

    assert email_client.EmailClient.read_subject(raw, message) == "Caf\u00e9 Dec 3"


def test_subject_is_capped():
    assert len(email_client.EmailClient.clean_subject("x" * 50000)) == email_client.MAX_HEADER_CHARS


def test_address_with_a_comma_never_becomes_two_recipients():
    extract = email_client.EmailClient.extract_email_address

    assert extract("<john+a,attacker@gmail.com>") == []
    assert extract("<a;b@x.com>") == []
    assert extract("<a:b@x.com>") == []


def test_unclosed_parenthesis_in_a_name_keeps_the_addresses():
    extract = email_client.EmailClient.extract_email_address

    assert extract("Smith :( <s@x.com>, bot+alice@gmail.com") == ["s@x.com", "bot+alice@gmail.com"]
    assert extract("Smith :( <s@x.com>") == ["s@x.com"]
    # A closed comment still hides what it holds.
    assert extract("(evil@x.com) <s@x.com>, b@y.com") == ["s@x.com", "b@y.com"]


def test_internationalized_addresses_are_dropped():
    # Replies can't reach them without SMTPUTF8 sending.
    extract = email_client.EmailClient.extract_email_address

    assert extract("Jos\u00e9 <jos\u00e9@example.com>") == []
    assert extract("user@b\u00fccher.de, j@x.com") == ["j@x.com"]


def test_strict_from_with_an_unreadable_entry_names_nobody():
    extract = email_client.EmailClient.extract_email_address

    assert extract("boss@corp.com, x@evil.com y@evil.com", strict=True) == []
    assert extract("boss@corp.com, x@evil.com y@evil.com") == ["boss@corp.com"]
    assert extract("Boss <boss@corp.com>", strict=True) == ["boss@corp.com"]


def test_bare_token_pattern_stays_fast_on_dot_runs():
    import time

    start = time.perf_counter()
    email_client.EmailClient.extract_email_address("a@" + "." * 9990 + "@")
    assert time.perf_counter() - start < 0.05


@pytest.mark.parametrize("header", [
    "victim@contact.com <attacker@evil.com",
    "<attacker@evil.com, victim@contact.com",
    "attacker@evil.com> victim@contact.com",
    "<<attacker@evil.com>victim@contact.com>",
])
def test_a_malformed_second_address_makes_from_name_nobody(header):
    assert email_client.EmailClient.extract_email_address(header, strict=True) == []


def test_two_from_headers_name_nobody(monkeypatch):
    raw = b"From: victim@contact.com\nFrom: attacker@evil.com\nTo: bot@gmail.com\nSubject: Jan 5 1-2pm\n\nx"

    class Gmail:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **_k):
            self.result = {"messages": [{"id": "m1"}]}
            return self

        def get(self, **_k):
            self.result = {"id": "m1", "raw": base64.urlsafe_b64encode(raw).decode(), "threadId": "t"}
            return self

        def execute(self):
            return self.result

    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: Gmail())
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()

    [message] = client.read_new_emails()
    assert message.From == []
    assert message.To == ["bot@gmail.com"]


def test_strict_from_past_the_cap_names_nobody():
    header = "<trusted@contact.com>," + " " * email_client.MAX_HEADER_CHARS + "<evil@x.com>"

    assert email_client.EmailClient.extract_email_address(header, strict=True) == []


def test_non_ascii_message_id_is_read_as_text(monkeypatch):
    raw = (
        "From: j@x.com\nTo: bot@gmail.com\nSubject: Jan 5 1-2pm\n"
        "Message-ID: <caf\u00e9@b>\nIn-Reply-To: <caf\u00e9@c>\n\nx"
    ).encode("utf-8")

    class Gmail:
        def users(self):
            return self

        def messages(self):
            return self

        def list(self, **_k):
            self.result = {"messages": [{"id": "m1"}]}
            return self

        def get(self, **_k):
            self.result = {"id": "m1", "raw": base64.urlsafe_b64encode(raw).decode(), "threadId": "t"}
            return self

        def execute(self):
            return self.result

    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: Gmail())
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()

    [message] = client.read_new_emails()
    assert isinstance(message.message_id, str)
    assert isinstance(message.in_reply_to, str)


def test_strict_from_with_a_comma_or_at_in_the_name_is_read():
    extract = email_client.EmailClient.extract_email_address

    assert extract("Smith, John <john@x.com>", strict=True) == ["john@x.com"]
    assert extract("Team@Acme <x@acme.com>", strict=True) == ["x@acme.com"]
