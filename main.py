import textile
from tabulate import tabulate
import json
from events import Events
from website import (
    Website,
    AlreadyRegistered,
    SkillLevelIneligible,
    EventNotFound,
    EventFull,
    RegistrationNotOpen,
    RegistrationUnverified,
    _snap_to_clock,
)
from selenium.common.exceptions import WebDriverException
from dwell import dwell_until, is_within_offset
from email_client import EmailClient, mailbox
from user_intent import (
    REDIRECT_TEXT,
    extract_user_intent,
    has_auto_reply_subject,
    is_automatic,
    is_reply_or_forward,
)
from user_config import (
    extract_user_tag,
    validate_user_tag,
    is_sender_allowed,
    load_user_config,
    list_user_tags,
)
import schedule
from logging_config import get_logger
import os
import random
import threading
import concurrent.futures
import contextlib
import time
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import platform
import sys

APP_CONFIG_FILE = "app_config.json"
DEFAULT_APP_CONFIG = {
    "hold_buffer_minutes": 10,
    "login_buffer_minutes": 1,
    "min_delay_seconds": 4,
    "max_delay_seconds": 6,
    "cleanup_days": 8,
    "speculative_enabled": True,
    "speculative_lookback_weeks": 4,
    "speculative_min_matches": 1,
    "speculative_max_weeks_ahead": 3,
    # Seconds relative to the predicted opening at which the scheduler
    # reloads the list looking for a speculative session (negative = before).
    "speculative_poll_offsets_seconds": [-10, 1, 3, 6, 10, 20, 40, 60],
    "speculative_recheck_hours": 6,
    "snapshot_interval_hours": 6,
    "observed_retention_days": 42,
    # How often cron runs main.py. A speculative session confirmed to open
    # sooner than the next run is registered in the current run.
    "cron_interval_minutes": 15,
    # After a speculative row's predicted time passes, recheck it every run for
    # this long, then fall back to speculative_recheck_hours.
    "speculative_fast_poll_hours": 2,
    # A row claimed for registration longer ago than this is assumed to belong
    # to a crashed run and is released back to speculative.
    "speculative_claim_stale_minutes": 60,
    "notify_webmaster_on_unlisted_request": False,
}

REFRESH_LOCK_FILE = "refresh.lock"

if os.name == "nt":
    headless = False
elif os.name == "posix":
    headless = True

logger = get_logger(__name__)


def load_app_config(config_file=APP_CONFIG_FILE):
    """Loads runtime settings for the application."""
    config = DEFAULT_APP_CONFIG.copy()

    if not os.path.exists(config_file):
        logger.warning(
            f"App config file not found: {config_file}. Using built-in defaults."
        )
        return config

    with open(config_file, "r") as file:
        loaded_config = json.load(file)

    config.update(loaded_config)
    config["speculative_poll_offsets_seconds"] = _valid_poll_offsets(
        config["speculative_poll_offsets_seconds"]
    )
    return config


def _valid_poll_offsets(value):
    """A non-empty list of numbers, or the default. A bad value must not break
    a registration at the critical moment, so it's replaced at load time."""
    # At least one poll must be at or after the opening: an all-negative list
    # would leave a missed row due again later in the same run.
    if (
        isinstance(value, list)
        and value
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
        and max(value) >= 0
    ):
        return value
    default = DEFAULT_APP_CONFIG["speculative_poll_offsets_seconds"]
    logger.warning(
        f"Invalid speculative_poll_offsets_seconds {value!r}; using the default {default}."
    )
    return list(default)


APP_CONFIG = load_app_config()
HOLD_BUFFER = APP_CONFIG["hold_buffer_minutes"]  # minutes
LOGIN_BUFFER = APP_CONFIG["login_buffer_minutes"]  # minutes
MIN_DELAY = APP_CONFIG["min_delay_seconds"]  # seconds
MAX_DELAY = APP_CONFIG["max_delay_seconds"]  # seconds

cleanup_days = APP_CONFIG["cleanup_days"]  # days to keep events in the database

# A registration time this close is treated as already open: it would slip
# into the past before register_for_next_event looks for future times.
ALREADY_OPEN_MARGIN = timedelta(minutes=1)

# A command email that keeps failing on a browser error (or before its sender
# is authorized) is retried on later runs this many times in all.
EMAIL_FAILURE_LIMIT = 3
EMAIL_FAILURE_RETENTION_DAYS = 7
# The redirect promises not to answer further replies in its thread, so it is
# remembered far longer than failure counts.
REDIRECT_RETENTION_DAYS = 180
# A reply without reply headers is answered at most this often per sender,
# in any thread: a responder that drops them starts a new thread each time,
# so the once-per-thread record alone could answer it every time.
REDIRECT_MIN_INTERVAL = timedelta(days=1)

# A speculative row found "not open yet" this many times stops going back to
# speculative: the countdown evidently can't be trusted, so it's a failure.
NOT_OPEN_LIMIT = 3

# Finalize Registration was clicked but the result couldn't be checked; the
# registration most likely went through, so it's neither retried nor called
# a failure to the user.
UNVERIFIED_INFO = "Warning: registration was submitted but couldn't be confirmed; check the website."


def _with_warning(additional_info):
    return f"{additional_info} - {UNVERIFIED_INFO}" if additional_info else UNVERIFIED_INFO


def _unverified_reply(label):
    return (
        f"I submitted the registration for {label}, but I couldn't confirm that it went "
        "through. Please check the website."
    )


def register_for_single_event(
    event_info, headless=True, results=None, results_lock=None
):
    """Register for a single event (used for concurrent registrations)."""
    event_date = event_info["event_date"]
    time_range = event_info["time_range"]
    registration_time = event_info["registration_time"]
    user_tag = event_info["user_tag"]
    status = event_info.get("status", "confirmed")

    def _record_result(result):
        result.update(
            event_date=event_date,
            time_range=time_range,
            status=status,
            request_ref=event_info.get("request_ref"),
        )
        if results is not None:
            if results_lock:
                with results_lock:
                    results.append(result)
            else:
                results.append(result)

    logger.info(
        f"Registering event for user '{user_tag}': {event_date} {time_range} at {registration_time}"
    )

    website = None
    try:
        try:
            website = Website(headless=headless)
            website.login(user_tag=user_tag)
        except WebDriverException as e:
            if status != "speculative":
                raise
            # A slow site at the opening (as on Oct 26) mustn't end a
            # speculative row for good: report it like a list we couldn't
            # see, so the row goes back to speculative and refresh retries.
            logger.warning(f"Browser start or login failed for speculative row (user '{user_tag}'): {e}")
            _record_result(
                {
                    "user_tag": user_tag,
                    "event": f"{event_date} {time_range}",
                    "success": False,
                    "speculative_not_found": True,
                    "list_unavailable": True,
                    # Still alert the owner: a changed password or broken
                    # chromedriver would otherwise fail silently.
                    "browser_error": True,
                    "error": f"login failed: {e}",
                    "registration_time": registration_time,
                }
            )
            return
        if status == "speculative":
            # The session may only get posted the moment registration opens
            # and can fill within seconds, so look for it at configured
            # moments around the predicted opening.
            poll_times = [
                registration_time + timedelta(seconds=offset)
                for offset in APP_CONFIG["speculative_poll_offsets_seconds"]
            ]
            event_url = website.find_event_url(event_date, time_range, poll_times=poll_times)
            if not event_url:
                logger.info(
                    f"Speculative event for user '{user_tag}' not posted by {max(poll_times, default=registration_time)}: {event_date} {time_range}"
                )
                _record_result(
                    {
                        "user_tag": user_tag,
                        "event": f"{event_date} {time_range}",
                        "success": False,
                        "speculative_not_found": True,
                        # True when no poll even got a rendered list, so the
                        # follow-up doesn't claim the session wasn't posted.
                        "list_unavailable": not getattr(website, "list_seen_while_polling", True),
                        "error": "event not posted at the predicted time",
                        "registration_time": registration_time,
                    }
                )
                return
        else:
            event_url = website.get_event_url(event_date, time_range)

        if status == "speculative" and datetime.now() >= registration_time:
            # Found only after opening: it's already a race, so don't add the
            # usual post-opening delay.
            logger.info(f"Registration already open for user '{user_tag}'; registering now.")
        else:
            delay = random.uniform(MIN_DELAY, MAX_DELAY)
            logger.info(
                f"Waiting until registration time for user '{user_tag}' (delay: {delay:.2f}s)"
            )
            dwell_until(registration_time, offset_seconds=-delay)

        logger.info(
            f"Registering for event (user '{user_tag}'): {event_date} {time_range}"
        )
        website.register_for_event(
            event_date=event_date, time_range=time_range, event_url=event_url
        )

        logger.info(
            f"Successfully registered user '{user_tag}' for {event_date} {time_range}"
        )
        _record_result(
            {
                "user_tag": user_tag,
                "event": f"{event_date} {time_range}",
                "success": True,
            }
        )
    except Exception as e:
        if status == "speculative" and isinstance(e, RegistrationNotOpen):
            # Posted but not open at the predicted time: the prediction was
            # off, not the registration. Back to speculative so refresh reads
            # the real opening time from the site.
            logger.warning(f"Speculative event for user '{user_tag}' not open yet: {e}")
            _record_result(
                {
                    "user_tag": user_tag,
                    "event": f"{event_date} {time_range}",
                    "success": False,
                    "speculative_not_found": True,
                    "not_open": True,
                    "error": str(e),
                    "registration_time": registration_time,
                }
            )
            return
        logger.error(
            f"Error registering user '{user_tag}' for {event_date} {time_range}: {e}",
            exc_info=True,
        )
        tb = traceback.format_exc()
        # The website may already have saved the page that failed before
        # re-checking it; this one is the page as it stands now.
        snapshots = list(getattr(e, "failure_snapshots", None) or []) + _capture_failure(
            website, f"register_{user_tag}"
        )
        _record_result(
            {
                "user_tag": user_tag,
                "event": f"{event_date} {time_range}",
                "success": False,
                "unverified": isinstance(e, RegistrationUnverified),
                "not_open": isinstance(e, RegistrationNotOpen),
                "reopens_at": _reopens_at(website, e),
                "error": str(e),
                "traceback": tb,
                "registration_time": registration_time,
                "snapshots": snapshots,
            }
        )
    finally:
        if website is not None:
            try:
                logger.info(f"Closing website for user '{user_tag}'")
                website.close()
            except Exception as close_error:
                logger.warning(
                    f"Failed to close website for user '{user_tag}': {close_error}"
                )


def _reopens_at(website, error):
    """When a RegistrationNotOpen's countdown says registration opens, on the
    user's registration clock; None without a countdown."""
    opens_in = getattr(error, "opens_in", None)
    if not isinstance(error, RegistrationNotOpen) or opens_in is None:
        return None
    return _snap_to_clock(
        datetime.now() + opens_in, getattr(website, "default_registration_time", None)
    ).replace(microsecond=0)


def _count_not_open(events, result):
    """Counts a "not open yet" outcome for a speculative row. Returns the count."""
    try:
        return events.bump_not_open(result["event_date"], result["time_range"], result["user_tag"])
    except Exception:
        logger.exception("Could not count a not-open outcome")
        return NOT_OPEN_LIMIT


def register_for_next_event(headless=True):
    logger.info("Starting registration process for the next event(s).")
    # Connect to the database
    events = Events()
    next_events = events.get_next_event_after()

    if not next_events:
        logger.info("No upcoming events.")
        events.close()
        return

    # All events share the same registration time
    registration_time = next_events[0]["registration_time"]
    logger.info(
        f"Found {len(next_events)} event(s) at registration time: {registration_time}"
    )

    for event in next_events:
        logger.info(
            f"  - User '{event['user_tag']}': {event['event_date']} {event['time_range']}"
        )

    if is_within_offset(registration_time, offset_minutes=HOLD_BUFFER):
        # Claim speculative rows before holding so an overlapping run's
        # refresh step can't register them a second time. The claim only
        # succeeds if the row is still speculative; if another run got there
        # first, it's that run's to register.
        # A confirmed booking outranks a speculative guess for the same user at
        # the same time; the speculative row stays for refresh to settle.
        confirmed_users = {e["user_tag"] for e in next_events if e.get("status") == "confirmed"}
        claimed = []
        for event in next_events:
            if event.get("status") == "speculative" and event["user_tag"] in confirmed_users:
                logger.info(
                    f"Skipping speculative {event['event_date']} {event['time_range']} for "
                    f"'{event['user_tag']}': a confirmed event registers at the same time."
                )
                continue
            if event.get("status") == "speculative" and not events.claim(
                event["event_date"], event["time_range"], event["user_tag"]
            ):
                logger.info(
                    f"Skipping {event['event_date']} {event['time_range']} for "
                    f"'{event['user_tag']}': already claimed by another run."
                )
                continue
            claimed.append(event)
        next_events = claimed
        if not next_events:
            events.close()
            return
        logger.info("Holding until registration time.")
        dwell_until(registration_time, offset_minutes=HOLD_BUFFER)
    else:
        logger.info("Registration time is too far away.")
        events.close()
        return

    logger.info("Logging in to website(s).")
    dwell_until(registration_time, offset_minutes=LOGIN_BUFFER)

    # Register events (concurrent if multiple, sequential if single)
    results = []
    max_workers = min(len(next_events), 4)
    if len(next_events) > 1:
        logger.info(
            f"Submitting {len(next_events)} events to thread pool (max_workers={max_workers})."
        )
        results_lock = threading.Lock()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(
                    register_for_single_event, event, headless, results, results_lock
                )
                for event in next_events
            ]
            concurrent.futures.wait(futures)
    else:
        # Single event, no threading needed
        register_for_single_event(next_events[0], headless=headless, results=results)

    # Report results and notify on failures
    succeeded = [r for r in results if r["success"]]
    # A speculative session that hasn't been posted yet isn't a system failure;
    # the row stays speculative and the confirmation step keeps polling for it.
    not_posted = []
    capped = []
    for r in (r for r in results if r.get("speculative_not_found")):
        if r.get("not_open"):
            r["not_open_count"] = _count_not_open(events, r)
            if r["not_open_count"] >= NOT_OPEN_LIMIT:
                r["error"] = f"still not open after {r['not_open_count']} attempts: {r.get('error')}"
                capped.append(r)
                continue
        not_posted.append(r)
    failed = [r for r in results if not r["success"] and not r.get("speculative_not_found")] + capped

    # A confirmed row whose date turned out not to be open yet, with a
    # countdown, is moved to the real opening rather than dropped.
    now = datetime.now()
    rescheduled = [
        r for r in failed
        if r.get("status") != "speculative" and r.get("reopens_at") and r["reopens_at"] > now
    ]
    for r in rescheduled:
        logger.info(f"Rescheduling {r['event']} for '{r['user_tag']}' to {r['reopens_at']}: not open yet.")
        events.confirm_event(
            r["event_date"], r["time_range"], r["user_tag"], r["reopens_at"], expected="confirmed"
        )
    failed = [r for r in failed if r not in rescheduled]
    if results:
        logger.info(
            f"Registration complete: {len(succeeded)} succeeded, {len(failed)} failed, "
            f"{len(not_posted)} speculative not posted yet."
        )

    # Only resolve rows this run still holds (expected='in_progress').
    for r in succeeded:
        if r.get("status") == "speculative":
            events.confirm_event(
                r["event_date"], r["time_range"], r["user_tag"], registration_time,
                expected="in_progress",
            )
    for r in not_posted:
        # Back to speculative so the refresh step keeps polling for it.
        events.set_status(
            r["event_date"], r["time_range"], r["user_tag"], "speculative", expected="in_progress"
        )
    speculative_unverified = [
        r for r in failed if r.get("status") == "speculative" and r.get("unverified")
    ]
    for r in speculative_unverified:
        # Most likely registered: confirmed (so nothing retries it) with a
        # warning the report shows.
        events.confirm_event(
            r["event_date"], r["time_range"], r["user_tag"], registration_time,
            _with_warning(events.get_additional_info(r["event_date"], r["time_range"], r["user_tag"])),
            expected="in_progress",
        )
    for r in failed:
        if r.get("unverified") and r.get("status") != "speculative":
            # No request thread to reply in; the report shows the warning.
            events.set_additional_info(
                r["event_date"], r["time_range"], r["user_tag"],
                _with_warning(events.get_additional_info(r["event_date"], r["time_range"], r["user_tag"])),
            )
    speculative_failed = [
        r for r in failed if r.get("status") == "speculative" and not r.get("unverified")
    ]
    for r in speculative_failed:
        # A real error, not a missing card: don't let refresh retry it blindly.
        events.set_status(
            r["event_date"], r["time_range"], r["user_tag"], "failed", expected="in_progress"
        )

    followups = [
        (r, _not_posted_message(r, registration_time))
        for r in not_posted
        # The "not open yet" follow-up is sent once per row.
        if r.get("not_open_count", 1) <= 1
    ] + [(r, _unverified_reply(r["event"])) for r in speculative_unverified] + [
        (
            r,
            f"I tried to register for {r['event']} when registration opened, but it didn't go through. "
            "Please check the website.",
        )
        for r in speculative_failed
    ]
    if followups:
        notifier = _make_email_client()
        for r, body in followups:
            try:
                _reply_to_request(notifier, r.get("request_ref"), body, r["user_tag"])
            except Exception as e:
                logger.error(f"Failed to send follow-up for {r['event']}: {e}", exc_info=True)

    # Browser/login errors on speculative rows stay retryable, but the owner
    # is still told, since they often mean a broken setup.
    _notify_registration_failures(
        failed + [r for r in not_posted if r.get("browser_error")], headless
    )

    logger.info("Removing old events from the database.")
    events.remove_old_events(n_days=cleanup_days)
    events.remove_old_email_failures(n_days=EMAIL_FAILURE_RETENTION_DAYS)
    events.remove_old_redirects(n_days=REDIRECT_RETENTION_DAYS)
    events.close()


def _not_posted_message(result, registration_time):
    """Follow-up for a speculative row that goes back to speculative."""
    event = result["event"]
    if result.get("not_open"):
        return (
            f"The {event} session is posted, but registration wasn't open yet when I expected it "
            f"to open ({registration_time}). I'll check the real opening time and register then."
        )
    if result.get("list_unavailable"):
        reason = (
            f"I couldn't load the events list when registration for {event} was "
            f"expected to open ({registration_time})."
        )
    else:
        reason = (
            f"The {event} session wasn't posted when I expected registration to open "
            f"({registration_time})."
        )
    return reason + " I'll keep checking every run and register as soon as it shows up."


def _capture_failure(website, label):
    """Saves a page snapshot for diagnosis; never raises (called from error handlers)."""
    if website is None:
        return []
    try:
        return website.capture_failure(label)
    except Exception:
        logger.warning("Could not capture a failure snapshot.", exc_info=True)
        return []


def _count_email_failure(events, email):
    """Records one more failed attempt at an email. Returns the total, or the
    limit if it can't be counted, so a broken database can't keep an email
    in the inbox forever."""
    try:
        return events.bump_email_failures(email.id)
    except Exception:
        logger.exception("Could not count the failed attempt at an email")
        return EMAIL_FAILURE_LIMIT


def _clear_email_failures(events, email):
    try:
        events.clear_email_failures(email.id)
    except Exception:
        logger.exception("Could not clear the failure count of an email")


def _drop_website(websites, user_tag):
    """Closes a user's cached browser after a browser error, so the next
    email starts with a fresh one instead of a possibly broken session."""
    website = websites.pop(user_tag, None) if user_tag else None
    if website is None:
        return
    try:
        website.close()
    except Exception as e:
        logger.warning(f"Failed to close website for user '{user_tag}': {e}")


def _handle_email_failure(
    email_client, email, websites, user_tag, error, headless, events=None, authorized=True
):
    """Deals with a request that failed unexpectedly.

    A browser error (often just a slow site) or any error before the sender
    was fully authorized leaves the email unread for the next run, up to
    EMAIL_FAILURE_LIMIT attempts. Otherwise, or once the limit is reached,
    the request is reported and taken out of the inbox. Only an authorized
    sender ever gets a reply.
    """
    subject = getattr(email, "subject", "")
    logger.error(f"Failed to process email {subject!r} (user '{user_tag}'): {error}", exc_info=True)
    browser_error = isinstance(error, WebDriverException)
    retryable = browser_error or not authorized
    attempts = _count_email_failure(events, email) if (retryable and events is not None) else EMAIL_FAILURE_LIMIT
    if retryable and attempts < EMAIL_FAILURE_LIMIT:
        logger.warning(
            f"Leaving email {subject!r} unread for the next run (attempt {attempts} of {EMAIL_FAILURE_LIMIT})."
        )
        if browser_error:
            _drop_website(websites, user_tag)
        return

    website = websites.get(user_tag) if (user_tag and authorized) else None
    snapshots = _capture_failure(website, f"email_{user_tag}")
    if browser_error:
        _drop_website(websites, user_tag)
    # Never answer machine-sent mail, even to say something failed: an
    # auto-responder would answer back. A reply or forward never acts, and
    # its sender gets at most the one redirect, so it isn't answered either.
    if authorized and not (
        is_automatic(email) or is_reply_or_forward(email) or has_auto_reply_subject(email)
    ):
        try:
            email_client.reply_to_email(
                email,
                "Something went wrong while handling this request, so I couldn't act on it. "
                "The webmaster has been notified. Please register on the website or try again later.",
                user_tag=user_tag,
            )
        except Exception:
            logger.exception("Could not reply about the failed request")
    # Never send from an address built from a tag that wasn't validated.
    notify_tag = user_tag if authorized else None
    try:
        email_client.send_notification(
            subject="Event registration failed",
            body=_format_failure_body(
                {
                    "user_tag": user_tag,
                    "email_subject": subject,
                    "reason": "error while processing a command email"
                    + ("" if authorized else " (before the sender was authorized; no reply sent)"),
                    "attempts": attempts if retryable else None,
                    "error": f"{type(error).__name__}: {error}",
                    "traceback": traceback.format_exc(),
                    "snapshots": ", ".join(snapshots) or None,
                },
                headless_flag=headless,
            ),
            user_tag=notify_tag,
        )
    except Exception:
        logger.exception("Could not notify the webmaster about the failed request")
    try:
        email_client.mark_email_as_read(email)
        email_client.archive_email(email)
    except Exception:
        logger.exception("Could not mark the failed request as read")
    if events is not None:
        _clear_email_failures(events, email)


def _record_details_rows(events, website, user_tag):
    """Saves every date seen on the last details page, with its exact
    registration countdown, as schedule history."""
    rows = getattr(website, "last_details_rows", None)
    if not rows:
        return
    try:
        now = datetime.now()
        observations = [o for o in (schedule.to_observation(r, now) for r in rows) if o]
        events.upsert_observations(user_tag, observations, seen_at=now)
    except Exception:
        logger.exception(f"Failed to record series dates for user '{user_tag}'")


def _notify_registration_failures(failed, headless):
    if not failed:
        return
    try:
        notifier = EmailClient()
        for f in failed:
            logger.error(
                f"FAILED: user '{f['user_tag']}' for {f['event']}: {f['error']}"
            )
            ctx = {
                "user_tag": f.get("user_tag"),
                "event": f.get("event"),
                "registration_time": f.get("registration_time"),
                "error": f.get("error"),
                "traceback": f.get("traceback"),
                "snapshots": ", ".join(f.get("snapshots") or []) or None,
            }
            notifier.send_notification(
                subject="Event registration failed",
                body=_format_failure_body(ctx, headless_flag=headless),
                user_tag=f["user_tag"],
            )
    except Exception as e:
        logger.error(f"Failed to send failure notifications: {e}", exc_info=True)


def _make_email_client():
    """EmailClient() authenticates over the network; a failure there must not
    abort the registration bookkeeping around it. Returns None on failure."""
    try:
        return EmailClient()
    except Exception:
        logger.exception("Could not create email client")
        return None


def _reply_to_request(email_client, request_ref, body, user_tag, subject=None):
    """Follows up in the thread of the email that asked for a speculative registration."""
    if email_client is None:
        logger.warning(f"No email client; follow-up for '{user_tag}' not sent: {body}")
        return
    if not request_ref:
        email_client.send_notification(
            subject=subject or "Speculative registration update", body=body, user_tag=user_tag
        )
        return
    original = SimpleNamespace(
        id=request_ref.get("message_id"),
        From=request_ref.get("from") or [],
        To=request_ref.get("to") or [],
        Cc=request_ref.get("cc") or [],
        subject=request_ref.get("subject") or "",
        message_id=request_ref.get("message_id"),
        thread_id=request_ref.get("thread_id"),
    )
    email_client.reply_to_email(original, body, subject=subject, user_tag=user_tag)


def _record_listing(events, website, user_tag, now):
    """Saves every card on the already-loaded events list as schedule history.

    Returns the scanned cards and their observations (empty on failure).
    """
    try:
        # A card that's already open is only a meaningful "first sighting" if a
        # recent earlier scan would have caught it before it was posted.
        last = events.get_last_snapshot(user_tag)
        trust_first_seen = last is not None and now - last <= timedelta(
            hours=2 * APP_CONFIG["snapshot_interval_hours"]
        )
        cards = website.scan_listed_events()
        observations = [
            schedule.to_observation(c, now, trust_first_seen=trust_first_seen) for c in cards
        ]
        cards = [c for c, o in zip(cards, observations) if o]
        observations = [o for o in observations if o]
        events.upsert_observations(user_tag, observations, seen_at=now)
        events.record_snapshot(user_tag, now)
        return cards, observations
    except Exception:
        logger.exception(f"Failed to record event listing for user '{user_tag}'")
        return [], []


def _slot_holder(events, user_tag, registration_time, keep):
    """Another of this user's confirmed or in-progress rows at that time, if any."""
    for row in events.get_rows_at(registration_time, user_tag):
        if (row["event_date"], row["time_range"]) != tuple(keep) and row["status"] in (
            "confirmed",
            "in_progress",
        ):
            return row
    return None


def _displace_rows(events, email_client, user_tag, registration_time, keep, statuses):
    """Enforces one event per registration time per user by removing this
    user's other rows at that time whose status is in `statuses`.

    Rows being registered right now ('in_progress') are never removed.
    Requesters of displaced speculative rows are told.
    """
    keep_label = f"{keep[0]} {keep[1]}"
    for row in events.get_rows_at(registration_time, user_tag):
        if (row["event_date"], row["time_range"]) == tuple(keep) or row["status"] not in statuses:
            continue
        if row["status"] == "in_progress":
            continue
        if not events.remove_event_if_status(
            row["event_date"], row["time_range"], user_tag, row["status"]
        ):
            continue  # changed under us; leave it to whoever changed it
        logger.info(f"Replacing event at the same registration time: {row}")
        if row["status"] == "speculative" and row["request_ref"]:
            _reply_to_request(
                email_client,
                row["request_ref"],
                f"Your request for {row['event_date']} {row['time_range']} was replaced by "
                f"{keep_label}, which registers at the same time ({registration_time}). "
                "I'll only register for that one.",
                user_tag,
            )


def _supersede_existing_row(events, event_date, time_range, user_tag):
    """Clears the way for an explicit add of an event the user already has.

    A speculative row for the same event is removed (the new add replaces it)
    so refresh won't also register it. Returns False if the row is being
    registered right now, in which case the add must leave it alone.
    """
    status = events.get_status(event_date, time_range, user_tag)
    if status == "speculative" and not events.remove_event_if_status(
        event_date, time_range, user_tag, "speculative"
    ):
        status = events.get_status(event_date, time_range, user_tag)
    return status != "in_progress"


def _drop_rows_already_registered(events, event_date, time_range, user_tag):
    """Removes this user's speculative or confirmed row for an event they're
    already registered for, so nothing tries to register it again. A row
    being registered right now ('in_progress') is left to that run."""
    status = events.get_status(event_date, time_range, user_tag)
    if status in ("speculative", "confirmed") and events.remove_event_if_status(
        event_date, time_range, user_tag, status
    ):
        logger.info(f"Removed {status} row for {event_date} {time_range} ('{user_tag}'): already registered.")


def _take_slot_for_speculative(events, email_client, row, registration_time):
    """Makes room for a speculative row at its real registration time.

    A speculative row never displaces a confirmed or in-progress one: if the
    user already has one at that time, this row is dropped and its requester
    told. Otherwise other speculative rows at that time give way. Returns
    whether the row may proceed.
    """
    keep = (row["event_date"], row["time_range"])
    holder = _slot_holder(events, row["user_tag"], registration_time, keep)
    if holder:
        _drop_speculative(
            events,
            email_client,
            row,
            f"{holder['event_date']} {holder['time_range']} is already set to register at the "
            f"same time ({registration_time}), so I'll register for that one instead of "
            f"{row['event_date']} {row['time_range']}.",
        )
        return False
    _displace_rows(events, email_client, row["user_tag"], registration_time, keep, {"speculative"})
    return True


def _handle_unlisted_request(
    events, website, email, user_tag, event_date, time_range, email_client=None
):
    """Tries to accept a request for an event that isn't on the website yet.

    Returns (reply text for the user, whether a speculative row was created).
    """
    now = datetime.now()
    not_found = f"I couldn't find {event_date} {time_range} on the website."

    # The lookup may have left the browser on a series' details page, so
    # reload the list before recording it. Only history depends on this.
    try:
        website.display_all_events()
    except Exception:
        logger.exception(f"Could not reload the events list for user '{user_tag}'")
    else:
        _record_listing(events, website, user_tag, now)

    if not APP_CONFIG["speculative_enabled"]:
        return not_found, False

    parsed = schedule.parse_request(event_date, time_range, now.date())
    if not parsed:
        return not_found, False
    requested_day, slot = parsed

    observations = events.get_observations(
        user_tag, since=now.date() - timedelta(weeks=APP_CONFIG["speculative_lookback_weeks"])
    )
    user_config = load_user_config(user_tag) or {}
    result = schedule.predict(
        observations,
        requested_day,
        slot,
        now,
        lookback_weeks=APP_CONFIG["speculative_lookback_weeks"],
        min_matches=APP_CONFIG["speculative_min_matches"],
        max_weeks_ahead=APP_CONFIG["speculative_max_weeks_ahead"],
        registration_clock=website.default_registration_time,
        lead_override=user_config.get("registration_lead_days"),
    )
    if isinstance(result, schedule.Rejection):
        logger.info(f"Speculative request rejected for user '{user_tag}': {result.reason}")
        return (
            f"{not_found} It isn't posted yet and I can't schedule it ahead of time: {result.reason}",
            False,
        )

    # The predicted time is only a guess, so a newer speculative request
    # replaces an older one at that time, but never a confirmed row. Real
    # conflicts are settled when the session is posted.
    _displace_rows(
        events, email_client, user_tag, result.registration_time, (event_date, time_range),
        {"speculative"},
    )

    matched = ", ".join(f"{d:%b} {d.day}" for d in result.matched_days)
    events.insert_event(
        event_date=event_date,
        time_range=time_range,
        registration_time=result.registration_time,
        user_tag=user_tag,
        additional_info=f"Not posted yet; same slot seen {matched}",
        status="speculative",
        expected_event_day=requested_day,
        request_ref={
            "from": email.From,
            "to": getattr(email, "To", None) or [],
            "cc": getattr(email, "Cc", None) or [],
            "thread_id": email.thread_id,
            "message_id": email.message_id,
            "subject": email.subject,
        },
    )

    reply = (
        f"That session isn't posted on the website yet, but the same {requested_day:%A} "
        f"{time_range} slot was listed on {matched}. I expect registration to open at "
        f"{result.registration_time} and will try to register then. If it opens at a "
        f"different time I'll register as soon as it shows up, and I'll email you once it's posted."
    )
    if result.names:
        reply += f"\n\nRecent sessions in that slot: {', '.join(result.names)}"
    return reply, True


def _submit_registration(executor, item, headless):
    """Starts one registration in the background. Returns a future of its results list.

    `item` needs event_date, time_range, user_tag and registration_time; the
    time is moved up to now if it has passed, never earlier than the real
    opening, and register_for_single_event waits for it the same way the
    scheduler does. Registration threads never touch the database.
    """
    item["registration_time"] = max(item["registration_time"], datetime.now()).replace(
        microsecond=0
    )
    event_info = {
        "event_date": item["event_date"],
        "time_range": item["time_range"],
        "registration_time": item["registration_time"],
        "user_tag": item["user_tag"],
    }

    def work():
        results = []
        register_for_single_event(event_info, headless=headless, results=results)
        return results

    return executor.submit(work)


def _registration_results(future):
    try:
        return future.result()
    except Exception as e:  # register_for_single_event records its own errors
        logger.exception("Background registration crashed")
        return [{"user_tag": None, "event": None, "success": False, "error": str(e)}]


def register_open_events(pending, headless=True):
    """Registers events that were already open (or about to open) when emailed.

    check_for_new_event only queues these. They run after
    register_for_next_event so that these ad-hoc registrations, each a minute
    or two of browser work, never push a scheduled registration past its hold
    window.
    """
    if not pending:
        return
    logger.info(f"Registering {len(pending)} already-open event(s) from email.")

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(pending), 4)) as executor:
        futures = [_submit_registration(executor, item, headless) for item in pending]
        all_results = [_registration_results(f) for f in futures]

    # Database and Gmail work stays on this thread: the sqlite connection
    # can't be shared across threads.
    events = Events()
    email_client = _make_email_client()

    failed = []
    for item, results in zip(pending, all_results):
        event_date, time_range, user_tag = item["event_date"], item["time_range"], item["user_tag"]
        additional_info = item["additional_info"]

        reopens_at = next(
            (r["reopens_at"] for r in results if r.get("reopens_at") and r["reopens_at"] > datetime.now()),
            None,
        )
        if not any(r["success"] for r in results) and reopens_at:
            # Not open after all, but the site says when it opens: schedule it.
            events.insert_event(
                event_date=event_date,
                time_range=time_range,
                registration_time=reopens_at,
                user_tag=user_tag,
                additional_info=additional_info,
            )
            reply = (
                f"Registration turned out not to be open yet. It opens at {reopens_at} "
                "and I'll register then."
            )
            subject = f"Event Registration Confirmation: {event_date} {time_range}"
        elif any(r["success"] for r in results):
            # Recorded so the report shows it; its time is already past, so
            # the scheduler won't try it again.
            events.insert_event(
                event_date=event_date,
                time_range=time_range,
                registration_time=item["registration_time"],
                user_tag=user_tag,
                additional_info=additional_info,
            )
            reply = "Registration was already open, so I registered you right away."
            subject = f"Event Registration Confirmation: {event_date} {time_range}"
        elif any(r.get("unverified") for r in results):
            # Most likely registered, so it's recorded (with a warning) like a
            # success, but the user is asked to check and the owner is told.
            failed.extend(r for r in results if not r["success"])
            events.insert_event(
                event_date=event_date,
                time_range=time_range,
                registration_time=item["registration_time"],
                user_tag=user_tag,
                additional_info=_with_warning(additional_info),
            )
            reply = "Registration was already open. " + _unverified_reply(f"{event_date} {time_range}")
            subject = f"Event Registration: {event_date} {time_range}"
        else:
            failed.extend(r for r in results if not r["success"])
            reply = (
                "Registration was already open, but my attempt to register didn't go through. "
                "Please check the website."
            )
            subject = f"Event Registration: {event_date} {time_range}"

        if additional_info:
            reply += f"\n\nAdditional info: {additional_info}"

        if email_client is None:
            continue
        try:
            email_client.reply_to_email(
                item["email"],
                reply_plaintext=reply,
                reply_html=textile.textile(reply),
                subject=subject,
                user_tag=user_tag,
            )
        except Exception:
            logger.exception(f"Failed to reply about {event_date} {time_range} for '{user_tag}'")

    events.close()
    _notify_registration_failures(failed, headless)


def check_for_new_event(headless=True, pending_open=None):
    """Processes command emails.

    Events that are already open are appended to `pending_open` for the caller
    to register later (see register_open_events). Appending as we go keeps
    them even if a later email raises. Without a list, they're registered at
    the end of this call.
    """
    register_open_now = pending_open is None
    if register_open_now:
        pending_open = []
    logger.info("Checking for new events via email.")
    email_client = EmailClient()
    email_client.authenticate_email()
    new_emails = email_client.read_new_emails()

    if not new_emails:
        logger.info("No new emails found.")
        return

    websites = {}  # Per-user Website instances keyed by user_tag
    events = Events()
    deferred_reports = []  # Store report requests until all other emails are processed

    # Browsers and the database are closed however processing ends.
    try:
        for email in new_emails:
            # Reset per email so a failure handler never sees the previous email's tag.
            user_tag = None
            # Set once the sender passes both authorization layers; until then a
            # failure must never reply.
            authorized = False
            failed = False
            deferred = False  # a report, sent (and its count cleared) later
            try:
                # A From that doesn't name exactly one address (ambiguous, so
                # dropped by the parser) can't be authorized: archive it quietly
                # rather than fail and retry it.
                if len(email.From or []) != 1:
                    logger.warning(
                        "SECURITY: From does not name exactly one address, so "
                        f"the email was archived unread: {getattr(email, 'raw_from', email.From)!r} "
                        f"(subject {getattr(email, 'subject', '')!r})"
                    )
                    email_client.mark_email_as_read(email)
                    email_client.archive_email(email)
                    continue

                # LAYER 1: Global authorization - sender must be in Google Contacts
                # This is a first-pass filter to reject unknown senders before any processing
                if email_client.is_sender_authorized(email.From):
                    logger.info(f"Authorized sender (in contacts): {email.From}")
                else:
                    logger.info(f"Unauthorized sender (not in contacts): {email.From}")
                    email_client.mark_email_as_read(email)
                    email_client.archive_email(email)

                    continue

                # Extract user tag from the To address (filter by system email to avoid mismatches)
                try:
                    if not email.To:
                        # An empty list would mean "default": not for the bot.
                        raise ValueError("no To address")
                    user_tag = extract_user_tag(email.To, system_email=email_client.user)
                except ValueError as e:
                    # Missing system_email or other extraction error - treat as security event
                    logger.error(f"Failed to extract user tag: {e}")
                    email_client.mark_email_as_read(email)
                    email_client.archive_email(email)
                    continue

                logger.info(f"Processing email for user tag: {user_tag}")

                # Validate user tag exists and is properly configured
                try:
                    user_tag = validate_user_tag(user_tag)
                except (ValueError, FileNotFoundError) as e:
                    logger.warning(f"Invalid user tag '{user_tag}': {e}")
                    # Silent archive to prevent user enumeration via response timing.
                    email_client.mark_email_as_read(email)
                    email_client.archive_email(email)
                    continue

                # LAYER 2: User-specific authorization - sender must be authorized for this user_tag
                # Even if sender passed global check (is in contacts), they must be explicitly
                # authorized for the specific user account they're trying to access
                # email.From is already parsed: check the same address the
                # contacts check did, without parsing it again.
                sender_email = email.From[0]
                # Compared by mailbox (Gmail dots and tags folded), as the
                # contacts check and the copy-on-replies check do.
                if not is_sender_allowed(sender_email, user_tag, normalize=mailbox):
                    logger.warning(
                        f"SECURITY: Unauthorized access attempt - sender '{sender_email}' "
                        f"tried to access user tag '{user_tag}'"
                    )
                    # Silent failure - do NOT reply to prevent confirmation of valid tags
                    email_client.mark_email_as_read(email)
                    email_client.archive_email(email)
                    continue
                authorized = True

                action, event_details = extract_user_intent(email)
                event_date, time_range = event_details or (None, None)

                if action == "report":
                    logger.info(
                        f"Deferring report for user '{user_tag}' until all other emails are processed."
                    )
                    deferred_reports.append((email, user_tag))
                    deferred = True
                    continue

                elif action == "add":
                    logger.info(f"Adding event for user '{user_tag}': {event_date, time_range}")
                    if user_tag not in websites:
                        websites[user_tag] = Website(headless=headless)
                    website = websites[user_tag]
                    website.login(user_tag=user_tag)

                    try:
                        registration_time, additional_info = website.determine_access_date(
                            event_date, time_range
                        )
                    except AlreadyRegistered as e:
                        # Not a failure, so no webmaster notice.
                        logger.info(f"Already registered for user '{user_tag}': {e}")
                        _drop_rows_already_registered(events, event_date, time_range, user_tag)
                        email_client.reply_to_email(
                            email,
                            f"You're already registered for {event_date} {time_range}.",
                            subject=f"Event Registration: {event_date} {time_range}",
                            user_tag=user_tag,
                        )
                        email_client.mark_email_as_read(email)
                        email_client.archive_email(email)
                        continue
                    except SkillLevelIneligible as e:
                        logger.info(
                            f"Event not eligible for user '{user_tag}' due to skill level: {e}"
                        )
                        email_client.reply_to_email(email, str(e), user_tag=user_tag)
                        email_client.mark_email_as_read(email)
                        email_client.archive_email(email)
                        continue
                    except EventFull as e:
                        logger.info(f"Event full for user '{user_tag}': {e}")
                        email_client.reply_to_email(
                            email,
                            f"{event_date} {time_range} is already full, so I can't register you. "
                            "You can join the waitlist on the website.",
                            subject=f"Event Registration: {event_date} {time_range}",
                            user_tag=user_tag,
                        )
                        email_client.mark_email_as_read(email)
                        email_client.archive_email(email)
                        continue
                    except EventNotFound:
                        logger.info(
                            f"Event not listed for user '{user_tag}': {event_date} {time_range}; trying speculative."
                        )
                        try:
                            reply, accepted = _handle_unlisted_request(
                                events, website, email, user_tag, event_date, time_range,
                                email_client=email_client,
                            )
                        except Exception:
                            # Never let one request (e.g. a bad config value) stall the
                            # whole inbox; it would be retried and fail every run.
                            logger.exception("Speculative handling failed; replying not found.")
                            reply = f"I couldn't find {event_date} {time_range} on the website."
                            accepted = False
                        # An accepted speculative request isn't a failure, so only a
                        # rejected one is reported to the webmaster.
                        if APP_CONFIG["notify_webmaster_on_unlisted_request"] and not accepted:
                            try:
                                email_client.send_notification(
                                    subject="Event registration failed",
                                    body=_format_failure_body(
                                        {
                                            "user_tag": user_tag,
                                            "event_date": event_date,
                                            "time_range": time_range,
                                            "reason": "event not listed on the website",
                                            "reply": reply,
                                        },
                                        headless_flag=headless,
                                    ),
                                    user_tag=user_tag,
                                )
                            except Exception:
                                logger.exception("Failed to send webmaster notification for unlisted request")
                        email_client.reply_to_email(
                            email,
                            reply,
                            subject=f"Event Registration: {event_date} {time_range}",
                            user_tag=user_tag,
                        )
                        email_client.mark_email_as_read(email)
                        email_client.archive_email(email)
                        continue

                    _record_details_rows(events, website, user_tag)

                    if registration_time is None:
                        logger.info(
                            f"Could not determine the registration time for {event_date, time_range}."
                        )
                        reply = "I could not determine the registration time."
                        if additional_info:
                            reply += f"\n\nI found this info on the page (check if you are in an eligible tier): {additional_info}"

                        email_client.reply_to_email(email, reply, user_tag=user_tag)
                        try:
                            notifier = EmailClient()
                            ctx = {
                                "user_tag": user_tag,
                                "event_date": event_date,
                                "time_range": time_range,
                                "reason": "could not determine registration time",
                                "additional_info": additional_info,
                            }
                            notifier.send_notification(
                                subject="Event registration failed",
                                body=_format_failure_body(ctx, headless_flag=headless),
                                user_tag=user_tag,
                            )
                        except Exception:
                            logger.exception(
                                "Failed to send failure notification for undetermined registration time"
                            )
                    elif not _supersede_existing_row(events, event_date, time_range, user_tag):
                        email_client.reply_to_email(
                            email,
                            f"I'm already registering for {event_date} {time_range} right now. "
                            "I'll email you the result.",
                            subject=f"Event Registration: {event_date} {time_range}",
                            user_tag=user_tag,
                        )
                    elif registration_time <= datetime.now() + ALREADY_OPEN_MARGIN:
                        # determine_access_date returns "now" when the event is already
                        # open. Storing that (or a time seconds away, which slips into
                        # the past while later emails are processed) would never
                        # register: the scheduler only picks up future times. Queue it;
                        # the email is marked read below, before any registration.
                        logger.info(
                            f"Registration open or about to open for user '{user_tag}': "
                            f"{event_date} {time_range}; queued."
                        )
                        pending_open.append(
                            {
                                "email": email,
                                "user_tag": user_tag,
                                "event_date": event_date,
                                "time_range": time_range,
                                "additional_info": additional_info,
                                "registration_time": registration_time,
                            }
                        )
                    else:
                        logger.debug(
                            f"Inserting {event_date, time_range} into database at {registration_time} for user '{user_tag}'"
                        )
                        # An explicit add replaces the user's other events at the same
                        # registration time (confirmed or speculative), never one that's
                        # being registered right now.
                        _displace_rows(
                            events, email_client, user_tag, registration_time, (event_date, time_range),
                            {"confirmed", "speculative"},
                        )
                        events.insert_event(
                            event_date=event_date,
                            time_range=time_range,
                            registration_time=registration_time,
                            user_tag=user_tag,
                            additional_info=additional_info,
                        )

                        reply = f"I determined I need to register at {registration_time} and will do so."

                        if additional_info:
                            reply += f"\n\nAdditional info: {additional_info}"

                        reply_html = textile.textile(reply)

                        email_client.reply_to_email(
                            email,
                            reply_plaintext=reply,
                            reply_html=reply_html,
                            subject=f"Event Registration Confirmation: {event_date} {time_range}",
                            user_tag=user_tag,
                        )

                        logger.info(
                            f"Inserted and emailed {event_date} {time_range} into database at {registration_time} for user '{user_tag}' with additional info: {additional_info}"
                        )

                elif action == "remove":
                    logger.info(
                        f"Removing event for user '{user_tag}': {event_date, time_range}"
                    )
                    events.remove_event(event_date, time_range, user_tag=user_tag)
                    email_client.reply_to_email(
                        email,
                        "I am not going to register for the event.",
                        subject=f"Event Registration Cancellation: {event_date} {time_range}",
                        user_tag=user_tag,
                    )

                elif action == "ignore":
                    # An out-of-office, or a reply to the redirect: answering it
                    # would only start another round, so just archive it below.
                    logger.info("Automatic reply or reply to the redirect; archiving.")

                elif action == "redirect":
                    # Replies and forwards are never acted on. Answer only their
                    # sender, so the people copied on the thread don't get another email.
                    # Once per sender per thread, and once a day at most (the
                    # answer says so): a sender that keeps replying without
                    # marking itself automatic must not loop with the bot.
                    sender = mailbox(email.From[0])
                    try:
                        told = events.was_redirected(email.thread_id, sender) or (
                            # Header-less replies (a responder that strips them
                            # starts a new thread each time) are also capped per
                            # day; a person's reply in another thread is not.
                            not getattr(email, "in_reply_to", None)
                            and events.was_redirected_since(sender, datetime.now() - REDIRECT_MIN_INTERVAL)
                        )
                    except Exception:
                        # Fail closed: answering without the record could loop.
                        logger.exception("Could not check earlier redirects; not answering.")
                        told = True
                    if told:
                        logger.info("Sender already told to send a new email here; archiving.")
                    else:
                        logger.info("Reply or forward; asking the sender for a new email.")
                        sent = email_client.reply_to_email(
                            email, REDIRECT_TEXT, user_tag=user_tag, reply_all=False, auto_submitted=True
                        )
                        # Recorded only once it went out, so a failed send is retried
                        # on their next reply rather than never told.
                        if sent:
                            try:
                                events.mark_redirected(email.thread_id, sender)
                            except Exception:
                                logger.exception("Could not record the redirect.")

                elif action is None:
                    logger.info("Could not determine the action from the email.")
                    email_client.reply_to_email(
                        email, "I am not sure what you want me to do.", user_tag=user_tag
                    )
                    try:
                        notifier = EmailClient()
                        ctx = {
                            "user_tag": user_tag,
                            "email_from": email.From,
                            "email_subject": email.subject,
                            "reason": "could not determine action",
                            "email_body": email.body,
                        }
                        notifier.send_notification(
                            subject="Event registration failed",
                            body=_format_failure_body(ctx, headless_flag=headless),
                            user_tag=user_tag,
                        )
                    except Exception:
                        logger.exception(
                            "Failed to send failure notification for unknown action"
                        )

                email_client.mark_email_as_read(email)
                email_client.archive_email(email)
            except Exception as e:
                # One failing request (e.g. the site not rendering) must not stall
                # the inbox: the email would stay unread and fail every run.
                failed = True
                _handle_email_failure(
                    email_client, email, websites, user_tag, e, headless,
                    events=events, authorized=authorized,
                )
            finally:
                if not failed and not deferred:
                    # Handled, so earlier failed attempts at it no longer count.
                    _clear_email_failures(events, email)

        # Process deferred report requests now that all add/remove actions are complete
        for report_email, report_user_tag in deferred_reports:
            try:
                _send_report(email_client, events, report_email, report_user_tag)
                _clear_email_failures(events, report_email)
            except Exception as e:
                logger.exception(f"Failed to send the report for user '{report_user_tag}'")
                attempts = _count_email_failure(events, report_email)
                if attempts < EMAIL_FAILURE_LIMIT:
                    # Left unread, so the next run tries again.
                    logger.warning(
                        f"Leaving the report request unread (attempt {attempts} of {EMAIL_FAILURE_LIMIT})."
                    )
                    continue
                try:
                    email_client.send_notification(
                        subject="Event registration failed",
                        body=_format_failure_body(
                            {
                                "user_tag": report_user_tag,
                                "reason": f"could not send a requested report after {attempts} attempts",
                                "error": f"{type(e).__name__}: {e}",
                                "traceback": traceback.format_exc(),
                            },
                            headless_flag=headless,
                        ),
                        user_tag=report_user_tag,
                    )
                except Exception:
                    logger.exception("Could not notify the webmaster about the failed report")
                try:
                    email_client.mark_email_as_read(report_email)
                    email_client.archive_email(report_email)
                except Exception:
                    logger.exception("Could not mark the failed report request as read")
                _clear_email_failures(events, report_email)

    finally:
        logger.info("Closing website and database connections.")
        for tag, website in websites.items():
            try:
                website.close()
            except Exception as e:
                logger.error(f"Error closing website for user '{tag}': {e}")
        events.close()

    if register_open_now:
        register_open_events(pending_open, headless=headless)


def _send_report(email_client, events, report_email, user_tag):
    logger.info(f"Reporting events for user '{user_tag}' (deferred).")
    event_list = events.list_all_events(user_tag=user_tag)
    # Omit user_tag column (last element) from each row for privacy
    event_list = [row[:-1] for row in event_list]

    headers = ["event date", "time range", "registration time", "additional info", "status"]
    reply = tabulate(event_list, headers=headers)
    reply_html = tabulate(event_list, headers=headers, tablefmt="html")

    email_client.reply_to_email(
        report_email,
        reply_plaintext=reply,
        reply_html=reply_html,
        user_tag=user_tag,
    )

    email_client.mark_email_as_read(report_email)
    email_client.archive_email(report_email)


def _drop_speculative(events, email_client, row, message):
    """Removes a speculative row (only if it's still speculative) and tells its requester."""
    if not events.remove_event_if_status(
        row["event_date"], row["time_range"], row["user_tag"], "speculative"
    ):
        logger.info(f"Not dropping {row['event_date']} {row['time_range']}: it changed under us.")
        return
    logger.info(f"Dropping speculative event {row['event_date']} {row['time_range']} for '{row['user_tag']}'.")
    _reply_to_request(email_client, row["request_ref"], message, row["user_tag"])


def _check_speculative_row(events, website, email_client, row, now, executor, headless):
    """Looks for one speculative event on the site and acts on what it finds.

    If it should be registered this run, claims it, starts the registration on
    `executor`, and returns (row, item, future); otherwise returns None. Every
    path logs one "Speculative check" line with the decision and why, so a
    row's history can be followed with a single grep.
    """
    event_date, time_range, user_tag = row["event_date"], row["time_range"], row["user_tag"]
    label = f"{event_date} {time_range}"

    def decide(decision, reason):
        logger.info(
            f"Speculative check {label} for '{user_tag}': {decision} - {reason} "
            f"(predicted opening {row['registration_time']}, expected day {row['expected_event_day']})"
        )

    # The due list was read when the refresh started, possibly minutes ago:
    # skip rows another run claimed or resolved, or that were removed since.
    status = events.get_status(event_date, time_range, user_tag)
    if status != "speculative":
        decide("skip", f"status is now {status!r}")
        return None

    expected_day = row["expected_event_day"]
    # Before its predicted opening, a missing card can still show up (even on
    # the event day itself when the lead is 0 days).
    opening_passed = now >= row["registration_time"]
    event_over = bool(expected_day and expected_day < now.date())
    event_day_reached = bool(expected_day and expected_day <= now.date())

    try:
        registration_time, additional_info = website.determine_access_date(event_date, time_range)
    except AlreadyRegistered as e:
        # The user signed up some other way; that's the outcome they asked
        # for. Confirmed with a past time so the scheduler doesn't try again.
        if not events.confirm_event(
            event_date, time_range, user_tag, datetime.now(), "already registered", expected="speculative"
        ):
            decide("skip", "changed by another run before confirming")
            return None
        decide("confirm", f"already registered: {e}")
        _reply_to_request(
            email_client, row["request_ref"],
            f"The {label} session is posted, and you're already registered for it.", user_tag,
        )
        return None
    except SkillLevelIneligible as e:
        decide("drop", f"skill-ineligible: {e}")
        _drop_speculative(events, email_client, row, str(e))
        return None
    except EventFull as e:
        decide("drop", f"posted but already full: {e}")
        _drop_speculative(
            events, email_client, row,
            f"The {label} session is posted but already full, so I couldn't register you. "
            "You can join the waitlist on the website.",
        )
        return None
    except EventNotFound as e:
        parsed = schedule.parse_request(event_date, time_range, now.date())
        skipped = bool(
            expected_day
            and parsed
            and schedule.later_occurrence_listed(
                events.get_observations(user_tag, since=expected_day), expected_day, parsed[1]
            )
        )
        if skipped or event_over or (event_day_reached and opening_passed):
            reason = (
                "a later week of the slot is listed" if skipped
                else "event day has passed" if event_over
                else "event day reached and predicted opening passed"
            )
            decide("drop", f"not posted ({e}); {reason}")
            _drop_speculative(
                events,
                email_client,
                row,
                f"The {label} session never posted on the website (it looks cancelled or "
                f"skipped this week), so I won't register for it.",
            )
        else:
            decide("wait", f"not posted yet ({e})")
            events.mark_checked(event_date, time_range, user_tag, when=now)
        return None

    _record_details_rows(events, website, user_tag)

    if registration_time is None:
        if event_day_reached:
            decide("drop", "posted but registration time unreadable; event day reached")
            _drop_speculative(
                events,
                email_client,
                row,
                f"The {label} session is posted, but I couldn't tell when registration opens, "
                "so I couldn't register for it. Please check the website.",
            )
        else:
            decide("wait", "posted but registration time unreadable; keeping prediction")
            events.mark_checked(event_date, time_range, user_tag, when=now)
        return None

    if not _take_slot_for_speculative(events, email_client, row, registration_time):
        decide("drop", f"another booking already holds {registration_time}")
        return None

    # register_for_next_event already ran this cron cycle; anything opening
    # before the next run would be missed unless it's handled here.
    next_run = datetime.now() + timedelta(minutes=APP_CONFIG["cron_interval_minutes"])
    if registration_time <= next_run:
        if not events.claim(event_date, time_range, user_tag):
            decide("skip", "claimed by another run")
            return None
        item = {
            "event_date": event_date,
            "time_range": time_range,
            "user_tag": user_tag,
            "registration_time": registration_time,
            "additional_info": additional_info,
        }
        decide("register now", f"posted; opens {registration_time}, before the next run")
        return row, item, _submit_registration(executor, item, headless)

    if not events.confirm_event(
        event_date, time_range, user_tag, registration_time, additional_info, expected="speculative"
    ):
        decide("skip", "changed by another run before confirming")
        return None
    decide("confirm", f"posted; registration opens {registration_time}")
    reply = (
        f"The {label} session is now posted. Registration opens at {registration_time} "
        "and I'll register then."
    )
    if additional_info:
        reply += f"\n\nAdditional info: {additional_info}"
    _reply_to_request(email_client, row["request_ref"], reply, user_tag)
    return None


def _finish_speculative_registrations(events, email_client, started, headless):
    """Resolves registrations started by the refresh step (rows claimed 'in_progress')."""
    failed = []
    for row, item, future in started:
        results = _registration_results(future)
        label = f"{item['event_date']} {item['time_range']}"
        if any(r["success"] for r in results):
            events.confirm_event(
                item["event_date"], item["time_range"], item["user_tag"],
                item["registration_time"], item["additional_info"], expected="in_progress",
            )
            message = f"The {label} session is posted and I registered you for it."
        elif any(r.get("unverified") for r in results):
            # Most likely registered: confirmed so nothing retries it, with a
            # warning the report shows. The owner is still told.
            events.confirm_event(
                item["event_date"], item["time_range"], item["user_tag"],
                item["registration_time"], _with_warning(item["additional_info"]),
                expected="in_progress",
            )
            failed.extend(r for r in results if not r["success"])
            message = _unverified_reply(label)
        elif any(r.get("not_open") for r in results):
            count = _count_not_open(events, item)
            if count >= NOT_OPEN_LIMIT:
                events.set_status(
                    item["event_date"], item["time_range"], item["user_tag"], "failed",
                    expected="in_progress",
                )
                failed.extend(
                    dict(r, error=f"still not open after {count} attempts: {r.get('error')}")
                    for r in results if not r["success"]
                )
                message = (
                    f"I tried to register for {label} several times, but registration never "
                    "opened when the website said it would. Please check the website."
                )
            else:
                # Posted but not open after all (the countdown read was off):
                # back to speculative, due right away, so the next run reads
                # the real opening time.
                events.release_claim(item["event_date"], item["time_range"], item["user_tag"])
                message = (
                    _not_posted_message({"event": label, "not_open": True}, item["registration_time"])
                    if count == 1 else None
                )
        else:
            events.set_status(
                item["event_date"], item["time_range"], item["user_tag"], "failed",
                expected="in_progress",
            )
            failed.extend(r for r in results if not r["success"])
            message = (
                f"I tried to register for {label} when registration opened, but it didn't go "
                "through. Please check the website."
            )
        if message is None:
            continue
        try:
            _reply_to_request(email_client, row["request_ref"], message, item["user_tag"])
        except Exception:
            logger.exception(f"Failed to send follow-up for {label}")
    _notify_registration_failures(failed, headless)


@contextlib.contextmanager
def _exclusive_lock(path, stale_after):
    """Non-blocking cross-process lock file. Yields True if acquired.

    A lock older than stale_after is assumed to be left by a crashed run. On
    exit the file is only removed if it's still ours, so a run whose lock was
    taken over as stale can't delete the new owner's lock.
    """
    try:
        if os.path.exists(path) and time.time() - os.path.getmtime(path) > stale_after.total_seconds():
            logger.warning(f"Removing stale lock file {path}")
            os.remove(path)
    except OSError:
        pass

    token = f"{os.getpid()}-{time.time()}"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:  # exists, or (on Windows) mid-delete
        yield False
        return

    try:
        os.write(fd, token.encode())
        os.close(fd)
        yield True
    finally:
        try:
            with open(path) as f:
                still_ours = f.read() == token
            if still_ours:
                os.remove(path)
        except OSError:
            pass


def refresh_schedule_and_confirm_speculative(headless=True):
    """Records schedule history and follows up on speculative registrations.

    Each user's listing is snapshotted every snapshot_interval_hours so the
    weekly pattern builds up even when no one is emailing. Speculative rows
    are rechecked every speculative_recheck_hours, and on every run for
    speculative_fast_poll_hours once their predicted registration time passes.
    Only one process runs this at a time; an overlapping run skips it.
    """
    stale_after = timedelta(minutes=APP_CONFIG["speculative_claim_stale_minutes"])
    with _exclusive_lock(REFRESH_LOCK_FILE, stale_after) as acquired:
        if not acquired:
            logger.info("Another run is refreshing speculative registrations; skipping.")
            return
        _refresh_schedule_and_confirm_speculative(headless)


def _refresh_schedule_and_confirm_speculative(headless):
    logger.info("Refreshing schedule history and checking speculative registrations.")
    now = datetime.now()
    events = Events()
    snapshot_interval = timedelta(hours=APP_CONFIG["snapshot_interval_hours"])
    recheck_interval = timedelta(hours=APP_CONFIG["speculative_recheck_hours"])
    fast_poll = timedelta(hours=APP_CONFIG["speculative_fast_poll_hours"])
    claim_stale = timedelta(minutes=APP_CONFIG["speculative_claim_stale_minutes"])

    # Release claims left behind by a run that died mid-registration. Released
    # rows have last_checked cleared so they're rechecked right away.
    for row in events.get_speculative_events(status="in_progress"):
        if row["last_checked"] is None or now - row["last_checked"] >= claim_stale:
            logger.warning(
                f"Releasing stale claim on {row['event_date']} {row['time_range']} for '{row['user_tag']}'."
            )
            events.release_claim(row["event_date"], row["time_range"], row["user_tag"])

    due_rows = {}
    for row in events.get_speculative_events():
        since_opening = now - row["registration_time"]
        if (
            row["last_checked"] is None
            or timedelta(0) <= since_opening <= fast_poll
            or now - row["last_checked"] >= recheck_interval
        ):
            due_rows.setdefault(row["user_tag"], []).append(row)

    stale_users = set()
    for tag in list_user_tags():
        # Back off on attempts, not just successes, so a failing login isn't
        # retried every run.
        last = events.get_last_snapshot_attempt(tag)
        if last is None or now - last >= snapshot_interval:
            stale_users.add(tag)

    user_tags = sorted(stale_users | set(due_rows))
    if not user_tags:
        logger.info("No snapshots or speculative checks due.")
        events.close()
        return

    email_client = _make_email_client() if due_rows else None
    started = []

    # Registrations start in the background as soon as they're found, so one
    # user's wait for an opening never delays the next user's check.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        for tag in user_tags:
            website = None
            try:
                if tag in stale_users:
                    events.record_snapshot_attempt(tag, now)
                website = Website(headless=headless)
                website.login(user_tag=tag)
                website.display_all_events()
                _record_listing(events, website, tag, now)

                for row in due_rows.get(tag, []):
                    try:
                        found = _check_speculative_row(
                            events, website, email_client, row, now, executor, headless
                        )
                        if found:
                            started.append(found)
                    except Exception:
                        logger.exception(
                            f"Failed to check speculative event {row['event_date']} {row['time_range']} for '{tag}'"
                        )
                        _capture_failure(website, f"speculative_check_{tag}")
            except Exception:
                logger.exception(f"Failed to refresh schedule for user '{tag}'")
            finally:
                if website is not None:
                    try:
                        website.close()
                    except Exception as close_error:
                        logger.warning(f"Failed to close website for user '{tag}': {close_error}")

        if started:
            _finish_speculative_registrations(events, email_client, started, headless)

    events.remove_old_observations(n_days=APP_CONFIG["observed_retention_days"])
    events.close()


def _scheduled_registration_due():
    """True if the next scheduled registration's hold window is already open."""
    try:
        events = Events()
        try:
            next_events = events.get_next_event_after()
        finally:
            events.close()
    except Exception:
        logger.exception("Could not check for a due scheduled registration")
        return False
    return bool(next_events) and is_within_offset(
        next_events[0]["registration_time"], offset_minutes=HOLD_BUFFER
    )


def run(headless):
    """One cron cycle: read email, run scheduled registrations, then
    register anything that was already open when emailed."""
    pending_open = []

    # Reading email visits the website once per command and can take minutes
    # when the site is slow. If a scheduled registration's hold window is
    # already open, run it first so email can't push it past the opening.
    if _scheduled_registration_due():
        try:
            register_for_next_event(headless=headless)
        except Exception as e:
            logger.error(f"Scheduled registration failed: {e}", exc_info=True)

    try:
        check_for_new_event(headless=headless, pending_open=pending_open)
    except Exception as e:
        logger.error(f"An error occurred: {e}")

    # Picks up anything due that email just added (or the usual case, when
    # nothing was due before email).
    try:
        register_for_next_event(headless=headless)
    except Exception as e:
        logger.error(f"Scheduled registration failed: {e}", exc_info=True)

    register_open_events(pending_open, headless=headless)

    # Runs last so a slow scan never delays an imminent hold.
    try:
        refresh_schedule_and_confirm_speculative(headless=headless)
    except Exception as e:
        logger.error(f"Speculative refresh failed: {e}", exc_info=True)


def _format_failure_body(context: dict, headless_flag: bool = True) -> str:
    """Build a generalized failure body from a context dictionary.

    Includes timestamp, environment info, and all provided context keys.
    """
    lines = []
    lines.append(f"Timestamp: {datetime.now(timezone.utc).isoformat().replace('+00:00','Z')}")
    lines.append("Environment:")
    lines.append(f"  Python: {platform.python_version()}")
    lines.append(f"  OS: {platform.system()} {platform.release()}")
    lines.append(f"  Headless: {headless_flag}")
    lines.append("")

    # Add context fields in a stable order
    for key in sorted(context.keys()):
        val = context.get(key)
        # Pretty-print large values (like tracebacks) with separation
        if isinstance(val, str) and "\n" in val:
            lines.append(f"{key}:")
            lines.append(val)
        else:
            lines.append(f"{key}: {val}")

    return "\n".join(lines)


if __name__ == "__main__":
    run(headless=headless)
