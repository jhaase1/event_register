from types import SimpleNamespace

from user_intent import extract_user_intent


def _email(subject, body):
    return SimpleNamespace(subject=subject, body=body)


CONFIRMATION = "Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a"
CANCELLATION = "Event Registration Cancellation: Mon, Jan 4th 9:30a - 11a"


def _reply(subject, body, **extra):
    email = _email(subject, body)
    for key, value in extra.items():
        setattr(email, key, value)
    return email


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


# Replies never act: they're asked for a new email, or ignored.

def test_reply_that_isnt_a_plain_thanks_is_answered_not_dropped():
    email = _reply(
        "Re: Event Registration Confirmation: TUE, MARCH 17 1:30 - 4:00pm",
        "I don't think so. I checked my mail but didn't find it.\n\n"
        "On Sun, Mar 22, 2026 at 5:26 PM John Haase <x@y.com> wrote:\n"
        "> THU, APRIL 2 10:00am - 12:00pm",
    )

    assert extract_user_intent(email) == ("redirect", None)


def test_cant_make_it_reply_is_answered():
    email = _reply("Re: " + CONFIRMATION, "I can't make it anymore, sorry")

    assert extract_user_intent(email) == ("redirect", None)


def test_thanks_with_signature_is_ignored():
    email = _reply("Re: " + CONFIRMATION, "Thanks!\n\nRobin J Ryan\nSent from my iPhone")

    assert extract_user_intent(email) == ("ignore", None)


def test_thanks_reply_all_on_cancellation_is_ignored():
    email = _reply("Re: " + CANCELLATION, "Thanks! See you on the paddle court.")

    assert extract_user_intent(email) == ("ignore", None)


def test_reply_asking_to_cancel_is_redirected_not_acted_on():
    email = _reply("Re: " + CONFIRMATION, "Please cancel this one.")

    assert extract_user_intent(email) == ("redirect", None)


def test_reply_asking_for_report_is_redirected():
    email = _reply("Re: Event Registration Confirmation", "please send a report")

    assert extract_user_intent(email) == ("redirect", None)


def test_reply_naming_an_event_is_redirected():
    email = _reply("Re: " + CONFIRMATION, "Can you do Jan 6 1-2pm instead?")

    assert extract_user_intent(email) == ("redirect", None)


def test_reply_asking_to_remove_from_emails_never_cancels():
    email = _reply("Re: " + CONFIRMATION, "Please remove me from these emails")

    assert extract_user_intent(email) == ("redirect", None)


def test_outlook_quoted_history_is_not_read_as_new_text():
    email = _reply(
        "RE: " + CANCELLATION,
        "Thanks\r\n\r\n________________________________\r\n"
        "From: Scheduler <s@x.com>\r\nSent: Sunday, December 20, 2026 5:26 PM\r\n"
        "Subject: " + CANCELLATION + "\r\n\r\n"
        "I am not going to register for the event.\r\n",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_outlook_for_mac_quote_header_with_date_is_cut():
    email = _reply(
        "Re: " + CONFIRMATION,
        "Great\n\nFrom: Scheduler <s@x.com>\nDate: Sunday, December 20, 2026\n"
        "I determined I need to register at 2026-12-28 20:00.",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_wrapped_gmail_attribution_with_crlf_cuts_history():
    email = _reply(
        "Re: " + CONFIRMATION,
        "Sounds good\r\n\r\nOn Sun, Dec 20, 2026 at 5:26 PM Scheduler <\r\n"
        "s@x.com> wrote:\r\n\r\nI determined I need to register at 2026-12-28 20:00.\r\n",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_users_own_line_starting_with_on_is_kept():
    email = _reply(
        "Re: " + CONFIRMATION,
        "Sounds good\nOn Jan 13 1-2pm too\nOn Mon, Jan 5, 2026 at 3 PM Bob <b@x.com> wrote:\n> old",
    )

    assert extract_user_intent(email) == ("redirect", None)


def test_non_english_reply_prefix_is_a_reply():
    email = _reply("AW: " + CANCELLATION, "Danke")

    assert extract_user_intent(email) == ("ignore", None)


def test_in_reply_to_header_marks_a_reply_without_prefix():
    email = _reply(CANCELLATION, "ok thanks", in_reply_to="<bot@x>")

    assert extract_user_intent(email) == ("ignore", None)


def test_forward_is_a_new_email_even_with_in_reply_to():
    email = _reply(
        "Fwd: Pickup Jan 6 1-2pm",
        "---------- Forwarded message ---------\nFrom: Site <n@site.com>\n"
        "Date: Sun, Dec 20, 2026\n\nJan 6 1-2pm open gym",
        in_reply_to="<orig@site.com>",
    )

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


def test_auto_reply_is_ignored():
    email = _reply(CANCELLATION, "I'm away until Monday.", auto_reply=True)

    assert extract_user_intent(email) == ("ignore", None)


def test_auto_reply_subject_is_ignored_without_headers():
    email = _reply("Automatic reply: " + CANCELLATION, "I'm out of the office.")

    assert extract_user_intent(email) == ("ignore", None)


def test_new_email_titled_out_of_office_is_still_a_request():
    email = _email("Out of office Dec 3", "Please cancel Dec 3 6-8pm")

    assert extract_user_intent(email) == ("remove", ("Dec 3", "6-8pm"))


def test_reply_asking_to_stop_is_redirected():
    email = _reply("Re: " + CONFIRMATION, "Please stop")

    assert extract_user_intent(email) == ("redirect", None)


def test_res_subject_is_a_new_email():
    email = _email("Res: Dec 3 6-8pm", "register me")

    assert extract_user_intent(email) == ("add", ("Dec 3", "6-8pm"))


def test_reply_with_empty_text_body_is_redirected():
    email = _reply("Re: " + CONFIRMATION, "")

    assert extract_user_intent(email) == ("redirect", None)


def test_auto_reply_subject_on_a_bot_email_without_reply_headers_is_ignored():
    email = _email("Out of Office: " + CANCELLATION, "Back Monday.")

    assert extract_user_intent(email) == ("ignore", None)


def test_forwarded_cancellation_with_me_too_asks_back():
    # "me too" on a forwarded "Cancellation" could mean either: ask.
    email = _email(
        "Fwd: " + CANCELLATION,
        "me too please\n\n---------- Forwarded message ---------\nFrom: Scheduler <s@x.com>\n"
        "Date: Sun, Dec 20, 2026\nSubject: " + CANCELLATION + "\n\n"
        "I am not going to register for the event.",
    )

    assert extract_user_intent(email) == (None, None)


def test_forward_with_cancel_in_own_text_removes():
    email = _email(
        "Fwd: " + CONFIRMATION,
        "cancel me too\n\n---------- Forwarded message ---------\nFrom: Scheduler <s@x.com>\n"
        "Date: Sun, Dec 20, 2026\n\nI determined I need to register at 2026-12-28 20:00.",
    )

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_forward_finds_event_only_in_forwarded_text():
    email = _email(
        "Fwd: Open gym",
        "---------- Forwarded message ---------\nFrom: Site <n@site.com>\n\nJan 6 1-2pm open gym",
    )

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


def test_non_english_auto_reply_subject_is_ignored():
    email = _reply("Réponse automatique : " + CONFIRMATION, "Contactez Sam instead", in_reply_to="<m@x>")

    assert extract_user_intent(email) == ("ignore", None)


def test_forward_of_a_cancel_request_with_no_own_text_asks_back():
    email = _email(
        "Fwd: cancel",
        "---------- Forwarded message ---------\nFrom: John <j@x.com>\n\nPlease cancel Dec 3 6-7pm",
    )

    assert extract_user_intent(email) == (None, None)


def test_forward_of_a_report_never_borrows_one_of_its_events():
    email = _email(
        "Fwd: report",
        "Cancel the Dec 10 one\n\n---------- Forwarded message ---------\nFrom: S <s@x.com>\n\n"
        "Dec 3 6-7pm\nDec 10 6-7pm",
    )

    assert extract_user_intent(email) == (None, None)


def test_forward_with_own_event_and_cancel_removes_that_event():
    email = _email(
        "Fwd: report",
        "Cancel Dec 10 6-7pm please\n\n---------- Forwarded message ---------\nFrom: S <s@x.com>\n\n"
        "Dec 3 6-7pm\nDec 10 6-7pm",
    )

    assert extract_user_intent(email) == ("remove", ("Dec 10", "6-7pm"))


def test_reply_naming_a_date_without_time_range_is_redirected():
    assert extract_user_intent(_reply("Re: " + CONFIRMATION, "Can you do Jan 6 at 1pm too?")) == ("redirect", None)
    assert extract_user_intent(
        _reply("Re: " + CONFIRMATION, "Yes, same time on Saturday as well")
    ) == ("redirect", None)


def test_html_forward_reads_event_from_quoted_lines():
    from email_client import html_to_text

    body = html_to_text(
        '<div>me too</div><div class="gmail_quote"><div>---------- Forwarded message ---------'
        '<br>From: S</div><div>Jan 6 1-2pm open gym</div></div>'
    )

    assert extract_user_intent(_email("Fwd: open gym", body)) == ("add", ("Jan 6", "1-2pm"))


def test_re_prefix_without_reply_header_is_still_a_reply():
    # Some clients drop In-Reply-To, and many bot answers keep the request's
    # own subject: a "Re: report" / "Thanks!" must not send another report.
    assert extract_user_intent(_reply("Re: report", "Thanks!")) == ("ignore", None)
    assert extract_user_intent(_email("RE: Jan 6 1-2pm", "register please")) == ("redirect", None)


def test_indented_text_in_a_new_html_email_is_not_quoted_history():
    from email_client import html_to_text

    body = html_to_text(
        'Please register<br><blockquote style="margin:0 0 0 40px;border:none">Jan 6 1-2pm</blockquote>'
    )

    assert extract_user_intent(_email("Register", body)) == ("add", ("Jan 6", "1-2pm"))


import pytest


@pytest.mark.parametrize("text", [
    "Thanks, but I can't make it anymore",
    "Ok, Robin is sick and won't be there",
    "No good for me, sorry",
    "Not ok",
    "Thanks!\n\nActually, can you cancel?",
])
def test_declines_and_requests_after_thanks_are_answered(text):
    assert extract_user_intent(_reply("Re: " + CONFIRMATION, text)) == ("redirect", None)


@pytest.mark.parametrize("text", [
    "\u2764\ufe0f",
    "\U0001f602",
    "\U0001f389!",
    "Thanks!\n\n-- \nRobin Ryan | Acme Corp\nCONFIDENTIAL: please notify the sender",
    "Thanks!\n\nRobin Ryan\nAcme Corp, 12/21 office hours",
    "Sounds good, see you there",
])
def test_plain_acknowledgements_and_reactions_are_ignored(text):
    assert extract_user_intent(_reply("Re: " + CONFIRMATION, text)) == ("ignore", None)


FORWARD_MARK = "\n\n---------- Forwarded message ---------\nFrom: S <s@x.com>\n\n"


def test_forward_with_register_me_ignores_cancellation_boilerplate():
    email = _email(
        "Fwd: Open gym",
        "Register me" + FORWARD_MARK + "Open gym Jan 6 1-2pm. Cancellations must be made 24 hours ahead.",
    )

    action, details = extract_user_intent(email)

    assert action == "add"
    assert details[0] == "Jan 6"


def test_localized_forward_prefix_is_a_forward():
    email = _email("RV: " + CANCELLATION, "yo tambien" + FORWARD_MARK + "I am not going to register.")

    assert extract_user_intent(email) == (None, None)


def test_forward_marker_without_prefix_is_a_forward():
    email = _email("Open gym", "Register me" + FORWARD_MARK + "Open gym Jan 6 1-2pm")

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


def test_forward_naming_a_different_date_asks_back():
    email = _email(
        "Fwd: Open gym",
        "Can you sign me up for the Jan 13 one instead?" + FORWARD_MARK + "Open gym Jan 6 1-2pm",
    )

    assert extract_user_intent(email) == (None, None)


def test_forward_naming_the_same_date_is_acted_on():
    email = _email("Fwd: Open gym", "Sign me up for the Jan 6 one" + FORWARD_MARK + "Open gym Jan 6 1-2pm")

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


@pytest.mark.parametrize("text", [
    "Great, what about the 13th?",
    "Thanks! Is the 13th still open?",
    "Ok\n\nWhat about Jan 13?",
    "Thanks!\n\nJan 13 at 1pm?",
    "?",
    "!!!",
])
def test_questions_and_bare_punctuation_are_answered(text):
    assert extract_user_intent(_reply("Re: " + CONFIRMATION, text)) == ("redirect", None)


def test_forward_saying_unregister_removes():
    email = _email("Fwd: " + CONFIRMATION, "Unregister me from this one please" + FORWARD_MARK + "Confirmed.")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_forward_declining_without_cancel_asks_back():
    email = _email("Fwd: " + CONFIRMATION, "Can't make this one anymore" + FORWARD_MARK + "Confirmed.")

    assert extract_user_intent(email) == (None, None)


def test_new_email_saying_unregister_removes():
    assert extract_user_intent(_email("Unregister Mon, Jan 4th 9:30a - 11a", "")) == (
        "remove", ("Mon, Jan 4th", "9:30a - 11a")
    )


def test_new_email_declining_without_cancel_asks_back():
    assert extract_user_intent(_email("Mon, Jan 4th 9:30a - 11a", "I can't make it")) == (None, None)


def test_drop_in_event_name_is_still_an_add():
    assert extract_user_intent(_email("Drop-in Mon, Jan 4th 9:30a - 11a", "")) == (
        "add", ("Mon, Jan 4th", "9:30a - 11a")
    )


def test_reply_with_forward_marker_in_quoted_history_is_still_a_reply():
    email = _reply(
        "R: Jan 6 1-2pm",
        "Please cancel Jan 6 1-2pm" + FORWARD_MARK + "Open gym Jan 6 1-2pm",
        in_reply_to="<m@x>",
    )

    assert extract_user_intent(email) == ("redirect", None)
