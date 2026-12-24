# Phase 6: End-to-end test report

**Result: all 583 automated tests pass, including 87 end-to-end tests written for this phase.**
The end-to-end tests were run three times in a row with the same result.

## How the end-to-end tests work

They use the running system the way an admin would, not its internals:

| Real thing | In the tests |
|---|---|
| Admin clicking buttons | The dashboard's own forms and buttons (add customer, record payment, check now, Review Received, retry) |
| The scheduler | The exact job it runs every few minutes (`_cycle_job`: look for paid invoices, then send emails). One test starts the real background scheduler and waits |
| QuickBooks | The project's simulator, wrapped so it can fail on demand |
| Mail server | A recording inbox, **or a real SMTP server running on a local port**, so the genuine mail code talks to a genuine connection |
| "Six months later" | The demo clock, which jumps forward (to the minute where it matters) |

Code is in `tests/e2e/`. Run it with:

```powershell
.\.venv\Scripts\python -m pytest tests/e2e -q
```

## Scope section 7, requirement by requirement

| # | The developer must verify | Tests | What is proven |
|---|---|---|---|
| 7.1 | Fully paid invoices trigger review emails | 4 | One personalised email (name, company, review link, unsubscribe link) to the right person; email date, customer, invoice and status saved; paid in two instalments triggers only after the last one; each customer gets only their own email |
| 7.2 | Partially paid invoices do not trigger emails | 4 | No email and no request for part-paid, one cent short, unpaid, voided and part-paid-then-voided invoices; the dashboard counts none of them; completing the payment later does trigger |
| 7.3 | Duplicate payment events do not generate duplicate requests | 5 | Five replayed events, a full re-read from scratch, the same invoice twice in one batch, and a replayed skipped invoice all leave one request and at most one email; two invoices of one customer in one check send one email |
| 7.4 | Customers with recent requests are skipped | 5 | Skipped the next day and five months later, with the reason recorded, logged and visible; the same person under a second QuickBooks record (different capitals) is skipped; other customers are not held back; the "active request" rule works on its own |
| 7.5 | Initial emails are delivered successfully | 4 | Over real SMTP: correct sender, recipient, subject, plain and HTML bodies, review link and one-click unsubscribe header; no cross-delivery between customers; the delivered unsubscribe link works (opening it alone changes nothing, confirming opts out for good); email wording is editable without a restart |
| 7.6 | Reminders are sent after 7 days if no review is recorded | 4 | Not one hour early, sent at 7 days, exactly one per request however long the system runs; each customer on their own schedule; a reminder weeks overdue is cancelled instead of sent |
| 7.7 | Marking a review as received cancels pending reminders | 7 | Reminder cancelled with the date stored; real review date accepted; only that customer is affected; an already-sent reminder stays recorded as sent; pressing twice changes nothing; an older reminder still waiting for the same customer is also stopped; a never-emailed request cannot be marked |
| 7.8 | Customers become eligible again after six months | 3 | Blocked one minute before the six calendar months end, eligible two minutes after; the six months restart after each new request; after a review the six months count from the review date, not the email date |
| 7.9 | Missing or invalid emails are handled correctly | 18 | Missing and 11 kinds of malformed address are skipped, logged as warnings and flagged on the dashboard; four unusual but valid addresses are not wrongly rejected; one bad address never stops the others |
| 7.10 | Failed API/email operations are logged and retried safely | 19 | See below |

### 7.10 in detail

- **QuickBooks down:** logged once (not once per attempt) with a "recovered" entry later; the invoice paid during the outage is emailed exactly once afterwards; reminders still go out during an outage; an unexpected bug in the source cannot crash the scheduler.
- **Mail errors:** temporary errors are retried and the email arrives exactly once, with the 7 days counted from when it really went out; rejected addresses fail at once and are never retried; the retry limit is respected; a down mail server stops the round instead of being hammered; one customer's bad address does not hold up others; the admin's Retry button works.
- **Reminders** follow the same rules.
- **Crash while sending:** an email whose outcome is unknown is never re-sent automatically (a person decides); the same for reminders.
- **Over real SMTP:** server "try later" replies (451, 421) are retried; a refused recipient is permanent; a switched-off server and a wrong password are reported clearly, nothing is lost.

### Also verified

- **Restarts** (3 tests): the demo clock, retry counts and progress survive a restart; nothing is sent twice; an invoice paid while the app was off is found on the next start.
- **No manual intervention** (1 test): the real scheduler sends the review request and later the reminder with nobody pressing anything, and sends nothing extra afterwards.
- **Completion criteria, section 10** (2 tests): the full story from a paid invoice to the email, the scheduled reminder, the review confirmation and six-month suppression, checked on the dashboard pages at every stage.
- **Database, section 3** (5 tests): every listed field exists; status values are exactly those in the scope; the database itself refuses a second record for the same invoice and any invalid status.
- **Admin interface, section 4** (3 tests): customer list, email history, all three statuses, Review Received, error logs and the CSV export agree with the data after a busy period with every kind of outcome.

## Do the tests really catch mistakes?

Passing tests only mean something if they would fail when the system is wrong. I deliberately broke the real code in 12 ways, one at a time, and ran the end-to-end suite each time (then restored the code):

| Deliberate mistake | Caught? |
|---|---|
| A part-paid invoice counts as paid | Yes |
| Waiting period set to 5 months | Yes |
| Reminder after 6 days | Yes |
| Six-month rule switched off | Yes |
| Two invoices of one customer both pass in one check | Yes |
| A failing mail server is hammered | Yes |
| Permanent mail errors are retried | Yes |
| A review no longer cancels the reminder | Yes |
| The "send started" marker is not saved before sending | Yes |
| Invalid emails get through | Yes |
| Unsubscribe is ignored | Yes |
| Reminder safety check for reviewed customers removed | **No at first** |

The one miss was a second line of defence that only matters in a rare case (an older reminder still waiting when the review is recorded on a newer request). I added a test for exactly that case (in 7.7), and the same breakage is now caught.

## Findings: behaviours to know about

**Correction (found in Phase 7):** the tests missed one defect. A customer who had ever left a review
never got a reminder again, even on a new request more than six months later. It is fixed, and a
7.7 test now covers it.

Apart from that, these are real behaviours worth stating (also relevant for the handover document in Phase 7):

1. **A customer's email address is refreshed only when a new paid invoice arrives.** If a customer's address changes in QuickBooks between the first email and the reminder, the reminder goes to the address saved at payment time. (The sync only re-reads invoices that changed, and editing a customer may not count as a change to their old invoices, so this is worth confirming against the real QuickBooks sandbox before relying on it.)
2. **A skipped request is final.** Fixing a missing or invalid address afterwards helps the customer's next invoice, not the one already skipped. This matches "skip and log the reason".
3. **A reminder more than 14 days late is cancelled, not sent** (for example after a long outage). The limit is the setting `reminder_max_delay_days`.
4. **After a crash in the middle of sending, the email is marked failed and needs the admin's Retry.** This is deliberate: sending again could mean a duplicate.
5. **Timing precision follows the polling interval.** The system checks every 5 minutes, so a reminder goes out within about 5 minutes after the 7-day mark, never before it.
6. **The system polls QuickBooks rather than using webhooks.** The scope allows either.

## Not covered by these automated tests

- **The real QuickBooks sandbox.** Automated tests use the simulator; the live sandbox connection and payment detection were checked by hand in Phase 2 and are covered by unit tests with a fake QuickBooks server.
- **A real inbox.** Delivery over SMTP is tested against a local server; a live send to the Mailtrap test inbox was checked by hand in Phase 4. Gmail/Outlook rendering and spam filtering are untested.
- **The deployed app.** Hosting, HTTPS and the production database come in Phase 7.
