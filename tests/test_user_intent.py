from types import SimpleNamespace

from user_intent import extract_user_intent


def _email(subject, body):
    return SimpleNamespace(subject=subject, body=body)


def test_reply_without_explicit_command_is_ignored():
    email = _email(
        "Re: Event Registration Confirmation: TUE, MARCH 17 1:30 - 4:00pm",
        "I don't think so. I checked my mail but didn't find it.\n\n"
        "On Sun, Mar 22, 2026 at 5:26 PM John Haase <x@y.com> wrote:\n"
        "> THU, APRIL 2 10:00am - 12:00pm",
    )

    action, details = extract_user_intent(email)

    assert action == "ignore"
    assert details is None


def test_reply_all_thanks_on_cancellation_is_ignored():
    # The bot's own subject says "Cancellation"; only the reply's text counts.
    email = _email(
        "Re: Event Registration Cancellation: Mon, Jan 4th 9:30a - 11a",
        "Thanks! See you on the paddle court.\n\n"
        "On Sun, Dec 20, 2026 at 5:26 PM Scheduler <s@x.com> wrote:\n"
        "> I am not going to register for the event.",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_reply_asking_to_cancel_uses_the_event_in_the_subject():
    email = _email(
        "Re: Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a",
        "Please cancel this one.",
    )

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_reply_with_report_command_still_reports():
    email = _email(
        "Re: Event Registration Confirmation",
        "please send a report\n\n"
        "On Sun, Mar 22, 2026 at 5:26 PM John Haase <x@y.com> wrote:\n"
        "> old quoted content",
    )

    action, details = extract_user_intent(email)

    assert action == "report"
    assert details is None


def test_comma_between_month_and_day_is_accepted_and_normalized():
    email = _email("Mon, Jan,4th, 9:30a - 11a", "Robin J Ryan\r\n")

    action, details = extract_user_intent(email)

    assert action == "add"
    assert details == ("Mon, Jan 4th", "9:30a - 11a")


def test_reply_with_remove_command_and_event_still_removes():
    email = _email(
        "Re: can you remove this",
        "Please remove THU, APRIL 2 10:00am - 12:00pm",
    )

    action, details = extract_user_intent(email)

    assert action == "remove"
    assert details == ("THU, APRIL 2", "10:00am - 12:00pm")


CONFIRMATION = "Event Registration Confirmation: Mon, Jan 4th 9:30a - 11a"
CANCELLATION = "Event Registration Cancellation: Mon, Jan 4th 9:30a - 11a"


def _reply(subject, body, **extra):
    email = _email(subject, body)
    for key, value in extra.items():
        setattr(email, key, value)
    return email


def test_command_word_in_passing_is_not_a_request():
    email = _reply("Re: " + CONFIRMATION, "Thanks! I'll stop by after work.")

    assert extract_user_intent(email) == ("ignore", None)


def test_outlook_quoted_history_is_not_read_as_new_text():
    email = _reply(
        "RE: " + CANCELLATION,
        "Thanks\r\n\r\n________________________________\r\n"
        "From: Scheduler <s@x.com>\r\nSent: Sunday, December 20, 2026 5:26 PM\r\n"
        "Subject: " + CANCELLATION + "\r\n\r\n"
        "I am not going to register for the event.\r\n",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_outlook_original_message_marker_cuts_history():
    email = _reply(
        "RE: " + CONFIRMATION,
        "Great\n\n-----Original Message-----\nPlease register me Mon, Jan 4th 9:30a - 11a",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_wrapped_gmail_attribution_with_crlf_cuts_history():
    email = _reply(
        "Re: " + CONFIRMATION,
        "Sounds good\r\n\r\nOn Sun, Dec 20, 2026 at 5:26 PM Scheduler <\r\n"
        "s@x.com> wrote:\r\n\r\nI determined I need to register at 2026-12-28 20:00.\r\n",
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_reply_naming_a_different_event_without_a_request_asks_back():
    # Could be "book this instead" or "see you there too": ask, don't guess.
    email = _reply("Re: " + CONFIRMATION, "Can you do Jan 6 1-2pm instead?")

    assert extract_user_intent(email) == (None, None)


def test_reply_clearly_asking_for_a_different_event_books_it():
    email = _reply("Re: " + CONFIRMATION, "Can you register me for Jan 6 1-2pm instead?")

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


def test_reply_mentioning_the_threads_own_event_is_not_a_request():
    email = _reply("Re: " + CANCELLATION, "Thanks, see you Mon, Jan 4th 9:30am - 11:00am")

    assert extract_user_intent(email) == ("ignore", None)


def test_reply_request_without_any_event_is_not_understood():
    email = _reply("Re: report", "Please cancel")

    assert extract_user_intent(email) == (None, None)


def test_reply_asking_to_register_uses_the_event_in_the_subject():
    email = _reply("Re: " + CONFIRMATION, "Hi, could you please register Robin too?")

    assert extract_user_intent(email) == ("add", ("Mon, Jan 4th", "9:30a - 11a"))


def test_non_english_reply_prefix_is_a_reply():
    email = _reply("AW: " + CANCELLATION, "Danke")

    assert extract_user_intent(email) == ("ignore", None)


def test_in_reply_to_header_marks_a_reply_without_prefix():
    email = _reply(CANCELLATION, "ok thanks", in_reply_to="<bot@x>")

    assert extract_user_intent(email) == ("ignore", None)


def test_auto_reply_is_ignored():
    email = _reply(CANCELLATION, "I'm away until Monday.", auto_reply=True)

    assert extract_user_intent(email) == ("ignore", None)


def test_auto_reply_subject_is_ignored_without_headers():
    email = _reply("Automatic reply: " + CANCELLATION, "I'm out of the office.")

    assert extract_user_intent(email) == ("ignore", None)


def test_first_email_still_cancels_by_keyword():
    email = _email("Cancel Mon, Jan 4th 9:30a - 11a", "")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_thread_event_spelled_differently_is_still_the_same_event():
    email = _reply(
        "Re: Event Registration Cancellation: Jan 6 1-2pm", "Great, see you Jan 6 1pm-2pm!"
    )

    assert extract_user_intent(email) == ("ignore", None)


def test_event_key_reads_periods_like_the_site():
    from user_intent import _event_key

    assert _event_key(("Jan 6", "1-2pm")) == _event_key(("Jan 6", "1:00 PM - 2:00 PM"))
    assert _event_key(("Jan 6", "11-2pm")) != _event_key(("Jan 6", "1-12pm"))
    assert _event_key(("Jan 6", "11-2pm")) == _event_key(("Jan 6", "11am-2pm"))


def test_cancel_mid_sentence_is_never_booked():
    email = _reply("Re: " + CONFIRMATION, "Something came up, need to cancel Jan 13 1-2pm")

    action, _details = extract_user_intent(email)

    assert action != "add"


def test_need_to_cancel_at_sentence_start_cancels_the_named_event():
    email = _reply("Re: " + CONFIRMATION, "Something came up. Need to cancel Jan 13 1-2pm")

    assert extract_user_intent(email) == ("remove", ("Jan 13", "1-2pm"))


def test_thanks_then_request_is_acted_on():
    email = _reply("Re: " + CONFIRMATION, "Thanks, please cancel this one")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_greeting_with_name_then_request_is_acted_on():
    email = _reply("Re: " + CONFIRMATION, "Hi John, please cancel")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_sorry_i_need_to_cancel_is_acted_on():
    email = _reply("Re: " + CONFIRMATION, "Sorry, I need to cancel")

    assert extract_user_intent(email) == ("remove", ("Mon, Jan 4th", "9:30a - 11a"))


def test_unclear_command_word_asks_back_instead_of_ignoring():
    email = _reply("Re: report", "what's my report?")

    assert extract_user_intent(email) == (None, None)


def test_forward_is_handled_like_a_new_email():
    email = _email(
        "Fwd: Pickup Jan 6 1-2pm",
        "---------- Forwarded message ---------\nFrom: Site <n@site.com>\n"
        "Date: Sun, Dec 20, 2026\n\nJan 6 1-2pm open gym",
    )

    assert extract_user_intent(email) == ("add", ("Jan 6", "1-2pm"))


def test_hyphenated_drop_in_is_not_a_request():
    email = _reply("Re: " + CONFIRMATION, "Drop-in runs Mon, Jan 4th 9:30a - 11a, see you there")

    assert extract_user_intent(email) == ("ignore", None)


def test_report_as_a_noun_is_not_a_request():
    email = _reply("Re: report", "Report looks right, thanks")

    action, _details = extract_user_intent(email)

    assert action != "report"


def test_stop_at_the_store_is_not_a_request():
    email = _reply("Re: " + CONFIRMATION, "Also, stop at the store on the way")

    assert extract_user_intent(email) == ("ignore", None)


def test_users_own_line_starting_with_on_is_kept():
    email = _reply(
        "Re: " + CONFIRMATION,
        "Please add me\nOn Jan 13 1-2pm\nOn Mon, Jan 5, 2026 at 3 PM Bob <b@x.com> wrote:\n> old",
    )

    assert extract_user_intent(email) == ("add", ("Jan 13", "1-2pm"))
