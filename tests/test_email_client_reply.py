import base64
import email as email_lib
from types import SimpleNamespace

import email_client

SCHEDULER = "scheduler@example.com"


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


def _reply(monkeypatch, original, user_tag=None):
    service = _FakeGmail()
    monkeypatch.setattr(email_client, "build", lambda *_a, **_k: service)
    client = email_client.EmailClient.__new__(email_client.EmailClient)
    client.creds = object()
    client.user = SCHEDULER
    client.reply_to_email(original, "hello", user_tag=user_tag)
    raw = base64.urlsafe_b64decode(service.sent["raw"])
    return email_lib.message_from_bytes(raw)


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
