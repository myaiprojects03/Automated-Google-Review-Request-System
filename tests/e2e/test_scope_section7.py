"""End-to-end tests for section 7 of the scope: "The developer must verify ...".

Each group below is one bullet of that list (7.1 to 7.9; 7.10 is in test_resilience.py).
The tests use the running system the way an admin does, not its internals:
dashboard buttons, the scheduler's own job, the simulated QuickBooks, and the
demo clock to skip waiting.
"""

import re
from datetime import timedelta
from urllib.parse import urlparse

import pytest

from app.models import EmailStatus, ReminderStatus, ReviewStatus
from app.timeutil import add_months
from tests.e2e.conftest import REVIEW_LINK


def kpi(page: str, key: str) -> int:
    return int(re.search(rf'data-kpi="{key}".*?<span data-value>(\d+)</span>', page, re.S).group(1))


# =====================================================================================
# 7.1  Fully paid invoices trigger review emails
# =====================================================================================


def test_7_1_a_fully_paid_invoice_sends_one_personalised_review_email(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali, "150.00")

    world.cycle()

    assert len(world.inbox.sent) == 1
    mail = world.inbox.sent[0]
    assert mail.to == "ali@example.com"
    for needed in ("Ali Khan", "Acme Home Services", REVIEW_LINK, mail.unsubscribe_url):
        assert needed in mail.text, f"the email should contain {needed!r}"
    assert REVIEW_LINK in mail.html  # the HTML version has the link too

    request = world.req(invoice)
    assert request.email_status is EmailStatus.SENT
    assert abs(request.initial_email_sent_at - world.now()) < timedelta(minutes=1)
    assert request.review_status is ReviewStatus.PENDING

    # what the scope says must be saved: email date, customer, invoice, status
    [record] = world.emails(kind="initial", status="sent")
    assert record.recipient == "ali@example.com" and record.review_request_id == request.id
    assert request.customer.qb_customer_id == ali and request.invoice_id == invoice
    assert any(e.event == "email_sent" for e in world.log())


def test_7_1_the_admin_can_see_the_email_that_went_out(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()
    history = world.page("/dashboard/emails")
    assert "ali@example.com" in history and "Initial" in history and "sent" in history


def test_7_1_an_invoice_paid_in_two_instalments_triggers_once_the_last_one_arrives(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.invoice(ali, "150.00")
    world.pay(invoice, "100.00")
    world.cycle()
    assert world.inbox.sent == [] and not world.has_request(invoice)

    world.advance(days=1)
    world.pay(invoice, "50.00")
    world.cycle()

    assert len(world.inbox.sent) == 1
    # the request records the date of the payment that completed it
    assert world.req(invoice).payment_date.date() == world.now().date()


def test_7_1_each_customer_gets_their_own_email_and_only_their_own(world):
    people = {"Ali Khan": "ali@example.com", "Dana Lee": "dana@example.com", "Lee Chen": "lee@example.com"}
    for name, address in people.items():
        world.paid_invoice(world.customer(name, address))

    world.cycle()

    assert sorted(m.to for m in world.inbox.sent) == sorted(people.values())
    for name, address in people.items():
        [mail] = world.inbox.to(address)
        assert name in mail.text
        assert all(other not in mail.text for other in people if other != name)


# =====================================================================================
# 7.2  Partially paid invoices do not trigger emails
# =====================================================================================


def test_7_2_a_partly_paid_invoice_sends_nothing_and_creates_no_request(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.invoice(ali, "200.00")
    world.pay(invoice, "50.00")

    for _ in range(3):  # however often the system looks, the answer stays the same
        world.cycle()

    assert world.inbox.sent == []
    assert not world.has_request(invoice)
    assert world.requests() == []
    assert kpi(world.page("/dashboard"), "paid") == 0


def test_7_2_one_cent_short_is_still_partly_paid(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.invoice(ali, "200.00")
    world.pay(invoice, "199.99")
    world.cycle()
    assert world.inbox.sent == [] and not world.has_request(invoice)

    world.pay(invoice, "0.01")  # now it is complete
    world.cycle()
    assert len(world.inbox.sent) == 1


def test_7_2_unpaid_and_voided_invoices_send_nothing(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    unpaid = world.invoice(ali, "80.00")
    voided = world.invoice(ali, "90.00")
    world.void(voided)  # a voided invoice has a zero balance, but nobody paid anything
    part_then_void = world.invoice(ali, "60.00")
    world.pay(part_then_void, "10.00")
    world.void(part_then_void)

    world.cycle()

    assert world.inbox.sent == []
    assert not any(world.has_request(ref) for ref in (unpaid, voided, part_then_void))


def test_7_2_a_partly_paid_invoice_does_not_block_the_customers_next_paid_invoice(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.pay(world.invoice(ali, "200.00"), "50.00")
    complete = world.paid_invoice(ali, "75.00")
    world.cycle()
    assert [m.to for m in world.inbox.sent] == ["ali@example.com"]
    assert world.req(complete).email_status is EmailStatus.SENT


# =====================================================================================
# 7.3  Duplicate payment events do not generate duplicate requests
# =====================================================================================


def test_7_3_replayed_payment_events_never_make_a_second_request_or_email(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()

    for _ in range(5):
        world.replay(invoice)  # QuickBooks announcing the same payment again
        world.cycle()

    assert len(world.requests()) == 1
    assert len(world.inbox.sent) == 1
    assert len(world.emails()) == 1


def test_7_3_re_reading_everything_from_scratch_creates_nothing_new(world):
    """Resetting the clock makes the system forget its place and re-read every invoice."""
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=2)

    world.act("/dashboard/tools/sim/clock-reset")
    world.cycle()
    world.cycle()

    assert len(world.requests()) == 1 and len(world.inbox.sent) == 1
    assert world.req(invoice).email_status is EmailStatus.SENT


def test_7_3_the_same_invoice_arriving_twice_in_one_batch_is_one_request(world):
    """A webhook and a scheduled sync can both report the same payment at once."""
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.source.deliver_twice = True

    world.cycle()

    assert len(world.requests()) == 1
    assert len(world.inbox.sent) == 1


def test_7_3_an_invoice_that_was_skipped_stays_skipped_when_it_is_replayed(world):
    nobody = world.customer("No Email", "")
    invoice = world.paid_invoice(nobody)
    world.cycle()
    assert world.req(invoice).email_status is EmailStatus.SKIPPED

    world.set_email(nobody, "now.has.email@example.com")  # fixed in QuickBooks afterwards
    world.replay(invoice)
    world.cycle()

    assert world.req(invoice).email_status is EmailStatus.SKIPPED
    assert world.inbox.sent == [] and len(world.requests()) == 1


def test_7_3_two_paid_invoices_of_one_customer_in_the_same_check_send_one_email(world):
    dana = world.customer("Dana Lee", "dana@example.com")
    first = world.paid_invoice(dana)
    second = world.paid_invoice(dana)

    world.cycle()

    assert len(world.inbox.sent) == 1
    assert world.req(first).email_status is EmailStatus.SENT  # the earlier payment wins
    assert world.req(second).email_status is EmailStatus.SKIPPED
    assert "already being processed" in world.req(second).skip_reason


# =====================================================================================
# 7.4  Customers with recent requests are skipped
# =====================================================================================


def test_7_4_a_customer_asked_recently_is_skipped_and_the_reason_is_recorded(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()
    waiting_until = world.customer_row("Ali Khan").next_eligible_at

    world.advance(days=1)
    again = world.paid_invoice(ali)
    world.cycle()

    request = world.req(again)
    assert request.email_status is EmailStatus.SKIPPED
    assert f"next request allowed from {waiting_until.date().isoformat()}" in request.skip_reason
    assert len(world.inbox.sent) == 1  # still just the first one
    assert any(again in e.message for e in world.log(event="request_skipped"))
    assert request.skip_reason in world.page("/dashboard/requests")  # the admin can see why


def test_7_4_five_months_later_the_customer_is_still_skipped(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()

    world.advance(days=150)
    again = world.paid_invoice(ali)
    world.cycle()

    assert world.req(again).email_status is EmailStatus.SKIPPED
    assert len(world.inbox.sent) == 1


def test_7_4_the_same_person_under_a_second_quickbooks_record_is_also_skipped(world):
    world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    duplicate_record = world.customer("A. Khan", "ALI@Example.com")  # same mailbox, different spelling

    again = world.paid_invoice(duplicate_record)
    world.cycle()

    assert world.req(again).email_status is EmailStatus.SKIPPED
    assert len(world.inbox.sent) == 1


def test_7_4_a_different_customer_is_not_held_back_by_someone_elses_request(world):
    world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    other = world.paid_invoice(world.customer("Dana Lee", "dana@example.com"))
    world.cycle()
    assert world.req(other).email_status is EmailStatus.SENT
    assert len(world.inbox.sent) == 2


def test_7_4_a_customer_with_an_active_request_does_not_get_another(make_world):
    """The "active request" rule on its own: with the waiting period switched off, a request
    whose reminder is still to come is the only thing that holds the next one back."""
    world = make_world(suppression_months=0)
    ali = world.customer("Ali Khan", "ali@example.com")
    first = world.paid_invoice(ali)
    world.cycle()

    world.advance(days=2)
    second = world.paid_invoice(ali)
    world.cycle()
    assert world.req(second).email_status is EmailStatus.SKIPPED
    assert "still active" in world.req(second).skip_reason and first in world.req(second).skip_reason

    world.advance(days=6)  # the first request has run its course (reminder date passed)
    third = world.paid_invoice(ali)
    world.cycle()
    assert world.req(third).email_status is EmailStatus.SENT


# =====================================================================================
# 7.5  Initial emails are delivered successfully
# =====================================================================================


def test_7_5_the_email_really_arrives_at_the_mail_server_complete_and_correct(smtp_world):
    ali = smtp_world.customer("Ali Khan", "ali@example.com")
    invoice = smtp_world.paid_invoice(ali)

    smtp_world.cycle()

    [message] = smtp_world.smtp.messages
    [(sender, recipients)] = smtp_world.smtp.envelopes
    assert recipients == ["<ali@example.com>"] and "reviews@acme.test" in sender
    assert message["To"] == "ali@example.com" and message["From"] == "reviews@acme.test"
    assert message["Subject"] == "Thank you from Acme Home Services"
    text = message.get_body(("plain",)).get_content()
    page = message.get_body(("html",)).get_content()
    for part in (text, page):
        assert "Ali Khan" in part and REVIEW_LINK in part
    assert message["List-Unsubscribe"].startswith("<http") and message["List-Unsubscribe-Post"]

    assert smtp_world.req(invoice).email_status is EmailStatus.SENT
    [record] = smtp_world.emails()
    assert record.mode == "smtp" and record.status == "sent" and record.error is None


def test_7_5_each_customer_receives_only_their_own_email(smtp_world):
    smtp_world.paid_invoice(smtp_world.customer("Ali Khan", "ali@example.com"))
    smtp_world.paid_invoice(smtp_world.customer("Dana Lee", "dana@example.com"))

    smtp_world.cycle()

    got = {m["To"]: m.get_body(("plain",)).get_content() for m in smtp_world.smtp.messages}
    assert set(got) == {"ali@example.com", "dana@example.com"}
    assert "Ali Khan" in got["ali@example.com"] and "Dana Lee" not in got["ali@example.com"]
    assert "Dana Lee" in got["dana@example.com"] and "Ali Khan" not in got["dana@example.com"]


def test_7_5_the_unsubscribe_link_in_the_delivered_email_works(smtp_world):
    ali = smtp_world.customer("Ali Khan", "ali@example.com")
    smtp_world.paid_invoice(ali)
    smtp_world.cycle()
    text = smtp_world.smtp.messages[0].get_body(("plain",)).get_content()
    link = urlparse(re.search(r"https?://\S+/unsubscribe/\S+", text).group(0)).path

    opened = smtp_world.client.get(link)  # a mail scanner or a curious click: changes nothing
    assert opened.status_code == 200 and smtp_world.customer_row("Ali Khan").unsubscribed_at is None
    smtp_world.client.post(link)  # the confirm button
    assert smtp_world.customer_row("Ali Khan").unsubscribed_at is not None

    smtp_world.advance_to(smtp_world.customer_row("Ali Khan").next_eligible_at + timedelta(days=1))
    later = smtp_world.paid_invoice(ali)  # long after the waiting period, but they opted out
    smtp_world.cycle()
    assert smtp_world.req(later).email_status is EmailStatus.SKIPPED
    assert "unsubscribed" in smtp_world.req(later).skip_reason
    assert len(smtp_world.smtp.messages) == 1


def test_7_5_the_email_wording_can_be_edited_in_the_configuration(make_world, tmp_path):
    custom = tmp_path / "templates.toml"
    custom.write_text(
        '[initial]\nsubject = "Hello {customer_name}!"\nbody = "Dear {customer_name}, review {company_name}: {review_link}\\n{unsubscribe_link}"\n'
        '[reminder]\nsubject = "Reminder"\nbody = "Please {review_link} {unsubscribe_link}"\n',
        encoding="utf-8",
    )
    world = make_world(email_templates_file=custom)
    world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    assert world.inbox.sent[0].subject == "Hello Ali Khan!"
    assert world.inbox.sent[0].text.startswith("Dear Ali Khan, review Acme Home Services")

    custom.write_text(custom.read_text(encoding="utf-8").replace("Hello", "Greetings"), encoding="utf-8")
    world.paid_invoice(world.customer("Dana Lee", "dana@example.com"))
    world.cycle()  # no restart needed
    assert world.inbox.to("dana@example.com")[0].subject == "Greetings Dana Lee!"


# =====================================================================================
# 7.6  Reminders are sent after 7 days if no review is recorded
# =====================================================================================


def test_7_6_the_reminder_goes_out_after_seven_days_and_not_before(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    sent_at = world.req(invoice).initial_email_sent_at
    assert world.req(invoice).reminder_due_at == sent_at + timedelta(days=7)

    world.advance(days=6, hours=23)  # one hour early
    world.cycle()
    assert len(world.inbox.sent) == 1
    assert world.req(invoice).reminder_status is ReminderStatus.PENDING

    world.advance(hours=1)  # now it is seven days
    world.cycle()
    assert len(world.inbox.sent) == 2
    reminder = world.inbox.sent[1]
    assert reminder.to == "ali@example.com" and reminder.subject == "A quick reminder from Acme Home Services"
    assert "Ali Khan" in reminder.text and REVIEW_LINK in reminder.text

    request = world.req(invoice)
    assert request.reminder_status is ReminderStatus.SENT
    assert timedelta(days=7) <= request.reminder_sent_at - sent_at < timedelta(days=7, hours=2)
    assert [e.kind for e in world.emails()] == ["initial", "reminder"]


def test_7_6_never_more_than_one_reminder_per_request(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=8)
    for _ in range(3):
        world.cycle()
        world.send()
    world.advance(days=60)
    world.cycle()
    world.advance(days=200)
    world.cycle()

    assert [e.kind for e in world.emails(invoice_ref=invoice)] == ["initial", "reminder"]
    assert len(world.inbox.to("ali@example.com")) == 2


def test_7_6_each_customer_gets_their_own_reminder_on_their_own_schedule(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()
    world.advance(days=3)
    dana = world.customer("Dana Lee", "dana@example.com")
    world.paid_invoice(dana)
    world.cycle()

    world.advance(days=4, hours=1)  # day 7 for Ali, day 4 for Dana
    world.cycle()
    assert len(world.inbox.to("ali@example.com")) == 2 and len(world.inbox.to("dana@example.com")) == 1

    world.advance(days=3)  # day 7 for Dana
    world.cycle()
    assert len(world.inbox.to("dana@example.com")) == 2


def test_7_6_a_reminder_that_is_weeks_late_is_cancelled_instead_of_sent(world):
    """If the app was switched off for a month, a stale nudge would only annoy people."""
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()

    world.advance(days=27)  # the reminder was due 20 days ago
    world.cycle()

    request = world.req(invoice)
    assert request.reminder_status is ReminderStatus.CANCELLED
    assert "days late" in request.reminder_note
    assert len(world.inbox.sent) == 1
    assert any(invoice in e.message for e in world.log(event="reminder_cancelled"))


# =====================================================================================
# 7.7  Marking a review as received cancels pending reminders
# =====================================================================================


def test_7_7_marking_a_review_received_cancels_the_reminder_for_good(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=3)

    flash = world.review_received(invoice)

    assert flash.kind == "ok" and "reminder was cancelled" in flash.text
    request = world.req(invoice)
    assert request.review_status is ReviewStatus.RECEIVED
    assert request.review_received_at.date() == world.now().date()  # the confirmation date is stored
    assert request.reminder_status is ReminderStatus.CANCELLED and request.reminder_note == "Review received"
    assert any(invoice in e.message for e in world.log(event="review_received"))

    world.advance(days=10)  # well past the day the reminder would have gone out
    world.cycle()
    world.send()
    assert len(world.inbox.sent) == 1
    assert world.emails(kind="reminder") == []
    assert "Received" in world.page(f"/dashboard/requests/{request.id}")


def test_7_7_the_review_date_can_be_the_day_it_really_happened(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=4)
    happened = (world.now() - timedelta(days=2)).date()

    world.review_received(invoice, on=happened.isoformat())

    request = world.req(invoice)
    assert request.review_received_at.date() == happened
    assert request.customer.next_eligible_at >= add_months(request.review_received_at, 6)


def test_7_7_only_the_customer_marked_loses_their_reminder(world):
    ali_invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.paid_invoice(world.customer("Dana Lee", "dana@example.com"))
    world.cycle()

    world.review_received(ali_invoice)
    world.advance(days=8)
    world.cycle()

    assert len(world.inbox.to("ali@example.com")) == 1
    assert len(world.inbox.to("dana@example.com")) == 2


def test_7_7_marking_after_the_reminder_already_went_out_keeps_the_record_straight(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=8)
    world.cycle()
    assert world.req(invoice).reminder_status is ReminderStatus.SENT

    flash = world.review_received(invoice)

    assert flash.kind == "ok" and "cancelled" not in flash.text  # nothing was left to cancel
    request = world.req(invoice)
    assert request.review_status is ReviewStatus.RECEIVED and request.reminder_status is ReminderStatus.SENT


def test_7_7_pressing_the_button_twice_changes_nothing_the_second_time(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    world.review_received(invoice)
    first_date = world.req(invoice).review_received_at
    world.advance(days=3)

    flash = world.review_received(invoice)

    assert "already" in flash.text
    assert world.req(invoice).review_received_at == first_date


def test_7_7_a_review_also_stops_an_older_reminder_that_is_still_waiting(make_world):
    """The review is recorded on the customer's newer request, but an older request of theirs
    still has a reminder waiting (its first attempt failed). It must not go out."""
    from tests.e2e.test_resilience import temporary

    world = make_world(suppression_months=0)  # lets two requests of one customer exist
    ali = world.customer("Ali Khan", "ali@example.com")
    older = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=8)  # the older reminder is due
    newer = world.paid_invoice(ali)
    world.inbox.plan = [None, temporary()]  # newer email goes out; the older reminder hits a mail error
    world.cycle()
    assert world.req(newer).email_status is EmailStatus.SENT
    assert world.req(older).reminder_status is ReminderStatus.PENDING

    world.review_received(newer)  # Ali tells us he left a review
    world.cycle()

    request = world.req(older)
    assert request.reminder_status is ReminderStatus.CANCELLED and request.reminder_note == "Review already received"
    assert world.emails(kind="reminder", status="sent") == []


def test_7_7_an_old_review_does_not_stop_the_reminder_for_a_later_request(world):
    """Six months on, the customer is asked again. That new request has no review yet,
    so it gets its own reminder."""
    ali = world.customer("Ali Khan", "ali@example.com")
    first = world.paid_invoice(ali)
    world.cycle()
    world.review_received(first)

    world.advance(days=200)  # past the six months
    second = world.paid_invoice(ali)
    world.cycle()
    assert world.req(second).email_status is EmailStatus.SENT

    world.advance(days=7)
    world.cycle()

    assert world.req(second).reminder_status is ReminderStatus.SENT
    assert len(world.emails(kind="reminder", status="sent", invoice_ref=second)) == 1


def test_7_7_a_request_that_was_never_emailed_cannot_be_marked_received(world):
    invoice = world.paid_invoice(world.customer("No Email", ""))
    world.cycle()

    flash = world.review_received(invoice)

    assert flash.kind == "error"
    assert world.req(invoice).review_status is ReviewStatus.PENDING


# =====================================================================================
# 7.8  Customers become eligible again after six months
# =====================================================================================


def test_7_8_the_waiting_period_is_six_calendar_months_to_the_minute(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()
    sent_at = world.req("SIM-I1").initial_email_sent_at
    eligible_again = world.customer_row("Ali Khan").next_eligible_at
    assert eligible_again == add_months(sent_at, 6)  # calendar months, not 180 days

    world.advance_to(eligible_again - timedelta(minutes=1))
    too_early = world.paid_invoice(ali)
    world.cycle()
    assert world.req(too_early).email_status is EmailStatus.SKIPPED
    assert eligible_again.date().isoformat() in world.req(too_early).skip_reason
    assert len(world.inbox.sent) == 1

    world.advance(minutes=2)
    on_time = world.paid_invoice(ali)
    world.cycle()
    assert world.req(on_time).email_status is EmailStatus.SENT
    assert len(world.inbox.to("ali@example.com")) == 2


def test_7_8_after_a_new_request_the_six_months_start_over(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    world.paid_invoice(ali)
    world.cycle()
    first_wait = world.customer_row("Ali Khan").next_eligible_at
    world.advance_to(first_wait + timedelta(days=1))
    world.paid_invoice(ali)
    world.cycle()

    second_wait = world.customer_row("Ali Khan").next_eligible_at
    assert second_wait > first_wait and second_wait == add_months(world.req("SIM-I2").initial_email_sent_at, 6)

    world.advance(days=30)
    blocked = world.paid_invoice(ali)
    world.cycle()
    assert world.req(blocked).email_status is EmailStatus.SKIPPED


def test_7_8_after_a_review_the_six_months_count_from_the_review_date(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    first = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=100)
    world.review_received(first)  # confirmed on day 100
    reviewed_on = world.req(first).review_received_at
    free_from = add_months(reviewed_on, 6)

    # 6 months after the *email* has passed, but 6 months after the *review* has not
    world.advance_to(add_months(world.req(first).initial_email_sent_at, 6) + timedelta(days=1))
    blocked = world.paid_invoice(ali)
    world.cycle()
    assert world.req(blocked).email_status is EmailStatus.SKIPPED
    assert free_from.date().isoformat() in world.req(blocked).skip_reason
    assert len(world.inbox.sent) == 1

    world.advance_to(free_from + timedelta(days=1))
    allowed = world.paid_invoice(ali)
    world.cycle()
    assert world.req(allowed).email_status is EmailStatus.SENT
    assert len(world.inbox.to("ali@example.com")) == 2


# =====================================================================================
# 7.9  Missing or invalid emails are handled correctly
# =====================================================================================


def test_7_9_a_customer_without_an_email_is_skipped_logged_and_flagged_to_the_admin(world):
    invoice = world.paid_invoice(world.customer("Sara Ahmed", ""))

    world.cycle()

    request = world.req(invoice)
    assert request.email_status is EmailStatus.SKIPPED and request.skip_reason == "No email address on file"
    assert world.inbox.sent == [] and world.emails() == []
    [entry] = world.log(event="request_skipped")
    assert entry.level == "warning" and invoice in entry.message and "No email address" in entry.message
    assert invoice in world.page("/dashboard/log?level=problems")  # listed with the problems
    assert 'class="badge"' in world.page("/dashboard")  # the bell shows something needs a look


@pytest.mark.parametrize(
    "bad",
    ["omar@", "omar", "@example.com", "omar@@example.com", "omar@example", "omar@.com", "o mar@example.com",
     "omar@example..com", ".omar@example.com", "omar@exam_ple.com", "omar@example.c"],
)
def test_7_9_an_invalid_email_address_is_skipped_and_logged(world, bad):
    invoice = world.paid_invoice(world.customer("Omar Raza", bad))

    world.cycle()

    request = world.req(invoice)
    assert request.email_status is EmailStatus.SKIPPED
    assert request.skip_reason.startswith("Invalid email address")
    assert world.inbox.sent == []
    assert world.log(event="request_skipped", level="warning")


@pytest.mark.parametrize("good", ["first.last+tag@sub.example.co.uk", "UPPER@EXAMPLE.COM", "o'brien@example.ie", "a@b.io"])
def test_7_9_ordinary_but_unusual_addresses_are_not_wrongly_rejected(world, good):
    invoice = world.paid_invoice(world.customer("Test Person", good))
    world.cycle()
    assert world.req(invoice).email_status is EmailStatus.SENT
    assert [m.to for m in world.inbox.sent] == [good]


def test_7_9_one_bad_address_does_not_stop_the_good_ones(world):
    world.paid_invoice(world.customer("Bad", "nobody@"))
    good = world.paid_invoice(world.customer("Good", "good@example.com"))
    world.paid_invoice(world.customer("Blank", ""))

    world.cycle()

    assert [m.to for m in world.inbox.sent] == ["good@example.com"]
    assert world.req(good).email_status is EmailStatus.SENT
    assert sorted(r.email_status.value for r in world.requests()) == ["sent", "skipped", "skipped"]
    assert len(world.log(event="request_skipped", level="warning")) == 2


def test_7_9_fixing_the_address_later_helps_the_next_invoice_not_the_skipped_one(world):
    omar = world.customer("Omar Raza", "omar@")
    skipped = world.paid_invoice(omar)
    world.cycle()
    world.set_email(omar, "omar@example.com")
    world.cycle()
    assert world.req(skipped).email_status is EmailStatus.SKIPPED and world.inbox.sent == []

    next_invoice = world.paid_invoice(omar)
    world.cycle()
    assert world.req(next_invoice).email_status is EmailStatus.SENT
    assert [m.to for m in world.inbox.sent] == ["omar@example.com"]
