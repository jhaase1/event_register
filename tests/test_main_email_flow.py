from datetime import datetime, timedelta
from types import SimpleNamespace

import main


def _make_email(message_id, subject="Report", body="Body"):
    return SimpleNamespace(
        To=["robin.pickleball.scheduler@gmail.com"],
        From=["sender@example.com"],
        Cc=[],
        subject=subject,
        body=body,
        id=message_id,
        thread_id=f"thread-{message_id}",
        message_id=f"<{message_id}@example.com>",
    )


class FakeEvents:
    def __init__(self):
        self.closed = False

    def list_all_events(self, user_tag):
        return []

    def bump_email_failures(self, message_id):
        return 1

    def clear_email_failures(self, message_id):
        pass

    def was_redirected(self, thread_id, sender):
        return (thread_id, sender) in getattr(self, "_redirected", {})

    def count_redirects_since(self, sender, since):
        return sum(
            s == sender and when >= since for (_t, s), when in getattr(self, "_redirected", {}).items()
        )

    def mark_redirected(self, thread_id, sender, when=None):
        self._redirected = {**getattr(self, "_redirected", {}), (thread_id, sender): when or datetime.now()}

    def close(self):
        self.closed = True


class FakeEmailClient:
    def __init__(self, emails, sender_authorized=True):
        self._emails = emails
        self._sender_authorized = sender_authorized
        self.user = "robin.pickleball.scheduler@gmail.com"

        self.replied_ids = []
        self.reply_bodies = []
        self.reply_all_flags = []
        self.marked_read_ids = []
        self.archived_ids = []
        self.deleted_ids = []
        self.notifications = []

    def authenticate_email(self):
        return None

    def read_new_emails(self):
        return self._emails

    def is_sender_authorized(self, _sender):
        return self._sender_authorized

    def mark_email_as_read(self, email):
        self.marked_read_ids.append(email.id)

    def archive_email(self, email):
        self.archived_ids.append(email.id)

    def delete_email(self, email):
        self.deleted_ids.append(email.id)

    def reply_to_email(
        self, email, reply_plaintext, reply_html=None, subject=None, user_tag=None, reply_all=True,
        auto_submitted=False,
    ):
        self.replied_ids.append(email.id)
        self.auto_submitted_flags = getattr(self, "auto_submitted_flags", []) + [auto_submitted]
        self.reply_bodies.append(reply_plaintext)
        self.reply_all_flags.append(reply_all)
        return None if getattr(self, "fail_sends", False) else {"id": "sent"}

    def send_notification(self, subject, body, user_tag=None):
        self.notifications.append((subject, body))

    @staticmethod
    def extract_email_address(addresses):
        if isinstance(addresses, list):
            return addresses
        return [addresses]


def test_deferred_reports_are_marked_and_archived_per_report_email(monkeypatch):
    emails = [_make_email("report-1"), _make_email("report-2")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("report", None))

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == ["report-1", "report-2"]
    assert fake_client.marked_read_ids == ["report-1", "report-2"]
    assert fake_client.archived_ids == ["report-1", "report-2"]


def test_unauthorized_sender_is_archived_not_deleted(monkeypatch):
    emails = [_make_email("unauth-1", subject="Hello")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=False)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)

    main.check_for_new_event(headless=True)

    assert fake_client.marked_read_ids == ["unauth-1"]
    assert fake_client.archived_ids == ["unauth-1"]
    assert fake_client.deleted_ids == []


def test_user_tag_extraction_failure_is_archived_not_deleted(monkeypatch):
    emails = [_make_email("bad-tag-1")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("bad tag")))

    main.check_for_new_event(headless=True)

    assert fake_client.marked_read_ids == ["bad-tag-1"]
    assert fake_client.archived_ids == ["bad-tag-1"]
    assert fake_client.deleted_ids == []


def test_validate_user_tag_failure_is_archived_not_deleted(monkeypatch):
    emails = [_make_email("invalid-user-1")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "missing-user")
    monkeypatch.setattr(
        main,
        "validate_user_tag",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )

    main.check_for_new_event(headless=True)

    assert fake_client.marked_read_ids == ["invalid-user-1"]
    assert fake_client.archived_ids == ["invalid-user-1"]
    assert fake_client.deleted_ids == []


class FakeWebsiteIneligible:
    """A skill-level mismatch: determine_access_date raises instead of returning."""

    def __init__(self, headless=True):
        pass

    def login(self, user_tag=None):
        pass

    def determine_access_date(self, event_date, time_range):
        raise main.SkillLevelIneligible(
            "That's a Beginner skill level session, current settings list you as Intermediate."
        )

    def close(self):
        pass


def test_skill_level_ineligible_replies_politely_without_failure_notification(monkeypatch):
    emails = [_make_email("add-1", subject="", body="Wed, Sep 2nd, 1p - 2:30p")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        main, "extract_user_intent", lambda _email: ("add", ("Wed, Sep 2nd", "1p - 2:30p"))
    )
    monkeypatch.setattr(main, "Website", FakeWebsiteIneligible)

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == ["add-1"]
    assert fake_client.reply_bodies == [
        "That's a Beginner skill level session, current settings list you as Intermediate."
    ]
    assert fake_client.marked_read_ids == ["add-1"]
    assert fake_client.archived_ids == ["add-1"]
    assert fake_client.notifications == []


class _ClosingWebsite(FakeWebsiteIneligible):
    instances = []

    def __init__(self, headless=True):
        self.closed = False
        _ClosingWebsite.instances.append(self)

    def close(self):
        self.closed = True


class _CountingEvents(FakeEvents):
    def __init__(self, counts=None):
        super().__init__()
        self.counts = dict(counts or {})
        self.cleared = []

    def bump_email_failures(self, message_id):
        self.counts[message_id] = self.counts.get(message_id, 0) + 1
        return self.counts[message_id]

    def clear_email_failures(self, message_id):
        self.cleared.append(message_id)
        self.counts.pop(message_id, None)


def _wire_report(monkeypatch, events, reply_fails=True):
    fake_client = FakeEmailClient(emails=[_make_email("report-1")], sender_authorized=True)
    if reply_fails:
        def broken_reply(*_a, **_k):
            raise RuntimeError("gmail down")

        fake_client.reply_to_email = broken_reply
    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", lambda: events)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("report", None))
    return fake_client


def test_failed_report_is_left_unread_and_counted(monkeypatch):
    events = _CountingEvents()
    fake_client = _wire_report(monkeypatch, events)

    main.check_for_new_event(headless=True)  # doesn't raise

    assert fake_client.marked_read_ids == []
    assert fake_client.archived_ids == []
    assert fake_client.notifications == []
    assert events.counts == {"report-1": 1}  # deferring it didn't clear the count
    assert events.closed


def test_report_failing_at_the_limit_is_archived_and_reported_once(monkeypatch):
    events = _CountingEvents({"report-1": main.EMAIL_FAILURE_LIMIT - 1})
    fake_client = _wire_report(monkeypatch, events)

    main.check_for_new_event(headless=True)

    assert fake_client.marked_read_ids == ["report-1"]
    assert fake_client.archived_ids == ["report-1"]
    assert len(fake_client.notifications) == 1
    assert "report-1" not in events.counts


def test_sent_report_clears_its_failure_count(monkeypatch):
    events = _CountingEvents({"report-1": 2})
    _wire_report(monkeypatch, events, reply_fails=False)

    main.check_for_new_event(headless=True)

    assert events.cleared == ["report-1"]


def test_browsers_and_database_are_closed_even_when_processing_blows_up(monkeypatch):
    _ClosingWebsite.instances = []
    emails = [_make_email("add-1", body="Wed, Sep 2nd, 1p - 2:30p")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)
    events = FakeEvents()
    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", lambda: events)
    monkeypatch.setattr(main, "Website", _ClosingWebsite)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("add", ("Wed, Sep 2nd", "1p - 2:30p")))
    fake_client.reply_to_email = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("reply failed"))

    def handler_crash(*_a, **_k):
        raise RuntimeError("failure handler crashed")

    monkeypatch.setattr(main, "_handle_email_failure", handler_crash)

    import pytest
    with pytest.raises(RuntimeError):
        main.check_for_new_event(headless=True)

    assert events.closed
    assert _ClosingWebsite.instances and all(w.closed for w in _ClosingWebsite.instances)


def test_reply_without_command_is_archived_without_answer_or_alert(monkeypatch):
    emails = [_make_email("thanks-1", subject="Re: Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("ignore", None))

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == []
    assert fake_client.notifications == []
    assert fake_client.marked_read_ids == ["thanks-1"]
    assert fake_client.archived_ids == ["thanks-1"]


def test_reply_that_may_be_a_request_answers_only_its_sender(monkeypatch):
    emails = [_make_email("redirect-1", subject="Re: Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a")]
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("redirect", None))

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == ["redirect-1"]
    assert "send me a new email" in fake_client.reply_bodies[0]
    assert fake_client.reply_all_flags == [False]
    assert fake_client.notifications == []
    assert fake_client.archived_ids == ["redirect-1"]


def test_from_without_exactly_one_address_is_archived_quietly(monkeypatch):
    email = _make_email("no-from-1")
    email.From = []
    fake_client = FakeEmailClient(emails=[email], sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == []
    assert fake_client.notifications == []
    assert fake_client.marked_read_ids == ["no-from-1"]
    assert fake_client.archived_ids == ["no-from-1"]


def _route(monkeypatch, email):
    fake_client = FakeEmailClient(emails=[email], sender_authorized=True)
    seen_tags = []
    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        main, "validate_user_tag", lambda tag: seen_tags.append(tag) or tag
    )
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("ignore", None))
    main.check_for_new_event(headless=True)
    return fake_client, seen_tags


def test_no_system_recipient_anywhere_is_archived_not_routed_to_default(monkeypatch):
    email = _make_email("bcc-2")
    email.To = []

    client, seen_tags = _route(monkeypatch, email)

    assert seen_tags == []
    assert client.archived_ids == ["bcc-2"]


def test_sender_check_compares_mailboxes_like_the_copy_check(monkeypatch):
    email = _make_email("dots-1", subject="Mon, Jan 4th 9:30a - 11a")
    email.From = ["Robin.Ryan@gmail.com"]
    fake_client = FakeEmailClient(emails=[email], sender_authorized=True)
    seen = []

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "validate_user_tag", lambda tag: tag)
    monkeypatch.setattr(
        "user_config.load_user_config",
        lambda _tag: {"email": "owner@example.com", "authorized_senders": ["robinryan@gmail.com"]},
    )
    monkeypatch.setattr(main, "extract_user_intent", lambda e: seen.append(e.id) or ("ignore", None))

    main.check_for_new_event(headless=True)

    assert seen == ["dots-1"]


def _redirect_run(monkeypatch, emails, fail_sends=False, events=None):
    fake_client = FakeEmailClient(emails=emails, sender_authorized=True)
    fake_client.fail_sends = fail_sends
    shared_events = events or FakeEvents()

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", lambda: shared_events)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(main, "extract_user_intent", lambda _email: ("redirect", None))
    main.check_for_new_event(headless=True)
    return fake_client, shared_events


def _thread_reply(message_id, sender):
    email = _make_email(message_id, subject="Re: Event Registration Confirmation: Jan 6 1-2pm")
    email.thread_id = "same-thread"
    email.From = [sender]
    return email


def test_one_redirect_per_sender_per_thread(monkeypatch):
    client, _events = _redirect_run(monkeypatch, [
        _thread_reply("robin-1", "robin@example.com"),
        _thread_reply("robin-2", "Robin@Example.com"),
        _thread_reply("john-1", "john@example.com"),
    ])

    # Robin's second reply gets nothing; John's first still gets the answer.
    assert client.replied_ids == ["robin-1", "john-1"]
    assert client.archived_ids == ["robin-1", "robin-2", "john-1"]


def test_failed_redirect_send_is_not_recorded(monkeypatch):
    client, events = _redirect_run(
        monkeypatch, [_thread_reply("robin-1", "robin@example.com")], fail_sends=True
    )

    assert client.replied_ids == ["robin-1"]
    assert not events.was_redirected("same-thread", "robin@example.com")


def test_failure_on_a_reply_is_not_answered(monkeypatch):
    email = _thread_reply("robin-1", "robin@example.com")
    fake_client = FakeEmailClient(emails=[email], sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        main, "extract_user_intent", lambda _email: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == []
    assert len(fake_client.notifications) == 1


def test_redirect_check_failing_archives_without_answering(monkeypatch):
    class BrokenEvents(FakeEvents):
        def was_redirected(self, thread_id, sender):
            raise RuntimeError("database is locked")

    client, _events = _redirect_run(
        monkeypatch, [_thread_reply("robin-1", "robin@example.com")], events=BrokenEvents()
    )

    assert client.replied_ids == []
    assert client.archived_ids == ["robin-1"]


def test_failure_on_an_automatic_email_is_never_answered(monkeypatch):
    email = _make_email("ooo-1", subject="Automatic reply: Event Registration Confirmation")
    email.auto_reply = True
    fake_client = FakeEmailClient(emails=[email], sender_authorized=True)

    monkeypatch.setattr(main, "EmailClient", lambda: fake_client)
    monkeypatch.setattr(main, "Events", FakeEvents)
    monkeypatch.setattr(main, "extract_user_tag", lambda *_args, **_kwargs: "default")
    monkeypatch.setattr(main, "validate_user_tag", lambda user_tag: user_tag)
    monkeypatch.setattr(main, "is_sender_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        main, "extract_user_intent", lambda _email: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    main.check_for_new_event(headless=True)

    assert fake_client.replied_ids == []


def test_sender_is_redirected_at_most_three_times_a_day_across_threads(monkeypatch):
    emails = []
    for n in range(5):
        email = _make_email(f"ack-{n}", subject=f"[Ticket #{n}] received")
        email.thread_id = f"thread-{n}"
        email.From = ["robin@example.com"]
        email.in_reply_to = f"<bot-{n}@x>"
        emails.append(email)

    client, _events = _redirect_run(monkeypatch, emails)

    assert client.replied_ids == ["ack-0", "ack-1", "ack-2"]
    assert client.auto_submitted_flags == [True, True, True]
    assert client.archived_ids == [f"ack-{n}" for n in range(5)]


def test_sender_told_over_a_day_ago_is_told_again_in_a_new_thread(monkeypatch):
    events = FakeEvents()
    events.mark_redirected("old-thread", "robin@example.com", when=datetime.now() - timedelta(days=2))
    email = _thread_reply("robin-1", "robin@example.com")

    client, _events = _redirect_run(monkeypatch, [email], events=events)

    assert client.replied_ids == ["robin-1"]



def test_a_real_reply_in_another_thread_is_still_answered_there(monkeypatch):
    emails = []
    for n in range(2):
        email = _make_email(f"reply-{n}", subject="Re: Event Registration: Jan 4 1-2pm")
        email.thread_id = f"thread-{n}"
        email.From = ["alice@example.com"]
        email.in_reply_to = f"<bot-{n}@x>"
        emails.append(email)

    client, _events = _redirect_run(monkeypatch, emails)

    assert client.replied_ids == ["reply-0", "reply-1"]
