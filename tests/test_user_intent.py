from types import SimpleNamespace

import pytest

from user_intent import REDIRECT_TEXT, extract_user_intent


def _email(subject, body, **extra):
    return SimpleNamespace(subject=subject, body=body, **extra)


CONFIRMATION = "Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a"
CANCELLATION = "Event Registration Cancellation: Mon, Jan 4th 9:30a - 11a"
FORWARD_MARK = "\n\n---------- Forwarded message ---------\nFrom: S <s@x.com>\n\n"


# New emails: parsed as before.

def test_comma_between_month_and_day_is_accepted_and_normalized():
    email = _email("Mon, Jan,4th, 9:30a - 11a", "Robin J Ryan\r\n")

    assert extract_user_intent(email) == ("add", ("Mon, Jan 4th", "9:30a - 11a"))


def test_new_email_cancels_by_keyword():
    email = _email("Cancel Mon, Jan 4th 9:30a - 11a", "")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_new_email_report():
    assert extract_user_intent(_email("report", "")) == ("report", None)


def test_new_email_without_event_is_not_understood():
    assert extract_user_intent(_email("Hello", "Robin")) == (None, None)


def test_new_email_titled_out_of_office_is_still_a_request():
    email = _email("Out of office Dec 3", "Please cancel Dec 3 6-8pm")

    assert extract_user_intent(email) == ("remove", ("Dec 3", "6-8pm"))


def test_res_subject_is_a_new_email():
    assert extract_user_intent(_email("Res: Dec 3 6-8pm", "register me")) == ("add", ("Dec 3", "6-8pm"))


def test_new_email_quoted_gmail_history_with_crlf_is_left_out():
    email = _email(
        "Hello",
        "Please register Jan 6 1-2pm\r\n\r\nOn Sun, Dec 20, 2026 at 5:26 PM S <s@x.com> wrote:\r\n"
        "cancel everything\r\n",
    )

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


# Replies and forwards never act: they get the redirect.

@pytest.mark.parametrize("subject, body, extra", [
    ("Re: " + CONFIRMATION, "Please cancel this one.", {}),
    ("Re: " + CANCELLATION, "Thanks! See you on the paddle court.", {}),
    ("Re: Event Registration Confirmation", "please send a report", {}),
    ("RE: Jan 6 1-2pm", "register please", {}),
    ("AW: " + CANCELLATION, "Danke", {}),
    ("VS: " + CONFIRMATION, "Kiitos, me too!", {}),
    (CANCELLATION, "ok thanks", {"in_reply_to": "<bot@x>"}),
    ("R: Jan 6 1-2pm", "Please cancel Jan 6 1-2pm", {"in_reply_to": "<m@x>"}),
    ("Fwd: Open gym", "Register me" + FORWARD_MARK + "Open gym Jan 6 1-2pm", {}),
    ("RV: " + CANCELLATION, "yo tambien" + FORWARD_MARK + "I am not going to register.", {}),
    ("Open gym", "Register me" + FORWARD_MARK + "Open gym Jan 6 1-2pm", {}),
    ("Open gym", "Me too\n\n> ---------- Forwarded message ---------\n> Jan 6 1-2pm", {}),
    ("Open gym", "Me too\n\n-----Original Message-----\nJan 6 1-2pm", {}),
    ("Re: " + CONFIRMATION, "", {}),
])
def test_replies_and_forwards_are_redirected(subject, body, extra):
    assert extract_user_intent(_email(subject, body, **extra)) == ("redirect", None)


def test_reply_to_the_redirect_is_a_reply_like_any_other():
    # main.py answers each sender once per thread, so this one goes unanswered
    # there; the redirect itself says further replies won't be answered.
    email = _email(
        "Re: Mon, Jan,4th, 9:30a - 11a",
        "ok, cancel Jan 5 1-2pm\n\nOn Sun, Dec 20, 2026 at 5:26 PM Scheduler <s@x.com> wrote:\n> "
        + REDIRECT_TEXT,
    )

    assert extract_user_intent(email) == ("redirect", None)
    assert "won't answer further replies" in REDIRECT_TEXT


# Automatic replies are archived.

def test_auto_reply_flag_is_ignored():
    assert extract_user_intent(_email(CANCELLATION, "I'm away.", auto_reply=True)) == ("ignore", None)


@pytest.mark.parametrize("subject", [
    "Automatic reply: " + CANCELLATION,
    "Out of Office: " + CANCELLATION,
    "R\u00e9ponse automatique : " + CONFIRMATION,
    "Re: Automatic reply: " + CONFIRMATION,
])
def test_auto_reply_subjects_on_replies_are_ignored(subject):
    email = _email(subject, "Back Monday.", in_reply_to="<bot@x>")

    assert extract_user_intent(email) == ("ignore", None)


@pytest.mark.parametrize("subject", [
    "Automatic reply: " + CANCELLATION,
    "Out of office: please cancel Jan 5 1p-2p",
])
def test_auto_reply_subject_without_reply_headers_is_never_acted_on_but_answered(subject):
    # main.py answers these once per sender, not per thread, so a responder
    # that drops reply headers can't loop.
    assert extract_user_intent(_email(subject, "Back Monday.")) == ("redirect", None)


def test_auto_prefix_alone_is_not_an_auto_reply_subject():
    assert extract_user_intent(_email("Auto: Jan 5 1-2pm", "")) == ("add", ("Jan 5", "1-2pm"))



def test_hostile_bodies_are_read_quickly():
    import time

    start = time.perf_counter()
    extract_user_intent(_email("Re: x", ">\n" * 50000))
    extract_user_intent(_email("Hello", "Jan 4" + " " * 100000 + "x"))
    extract_user_intent(_email("re" + " " * 100000 + "x", ""))
    extract_user_intent(_email("Hello", "Jan 1 1" + " " * 100000 + "x"))
    extract_user_intent(_email("Hello", "Jan" + " " * 100000 + "x"))
    extract_user_intent(_email("Hello", "-" * 100000 + "x"))
    extract_user_intent(_email("Hello", "_" * 100000 + "x"))
    extract_user_intent(_email("Hello", "> " * 100000 + "x"))
    extract_user_intent(_email("Hello", ("-----" + "x" * 79) * 2000))

    assert time.perf_counter() - start < 2


def test_comma_and_spaces_between_date_and_time_still_match():
    assert extract_user_intent(_email("Jan 4 ,  9:30a - 11a", "")) == ("add", ("Jan 4", "9:30a - 11a"))
    assert extract_user_intent(_email("Jan 4,9:30a - 11a", "")) == ("add", ("Jan 4", "9:30a - 11a"))


@pytest.mark.parametrize("body", [
    "FYI\n\n________________________________\nDa: Robin\nInviato: ieri\nOggetto: Event Registration: Dec 3 1p-2p\n",
    "FYI\n\n---------- Messaggio inoltrato ---------\nDa: Robin\nData: ieri\nOggetto: x\nA: me\n\nDec 3 1p-2p",
    "FYI\n\nD\u00e9but du message r\u00e9exp\u00e9di\u00e9 :\nDec 3 1p-2p",
])
def test_localized_and_outlook_forwards_never_act(body):
    email = _email("I: Event Registration: Dec 3 1p-2p", body)

    assert extract_user_intent(email) == ("redirect", None)


@pytest.mark.parametrize("body", [
    "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\nJan 4 1p-2p",
    "Please register Jan 4 1p-2p\n\n__________\nMobile: 555\nTel: 444\nEmail: me@x.com\n",
])
def test_banners_without_a_header_block_are_not_forwards(body):
    assert extract_user_intent(_email("Hello", body)) == ("add", ("Jan 4", "1p-2p"))
