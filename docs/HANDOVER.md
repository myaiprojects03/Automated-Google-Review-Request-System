# Technical handover

## How it works

```
QuickBooks sandbox or simulator
        |  on a timer: invoices changed since the last check
        v
   sync  ->  eligibility rules  ->  email  ->  reminder after 7 days
        |
        v
   SQLite or Postgres  <-  admin dashboard
```

On a server, one Python process does everything: the web pages and a 5-minute timer. On Vercel, no
process stays running, so an outside timer calls `/cron/run` (every 15 minutes is recommended) and
the database holds the lock that stops two runs from emailing the same person.

## Daily use

The system needs no routine work. The admin steps in to:

| Task | Where |
|---|---|
| Record that a customer left a review | Open the request, **Confirm: review received** (today, or an earlier date) |
| Retry an email that failed | Open the request, **Queue for another try** |
| See why someone was not emailed | **Requests**, filter by skipped; the reason is on the request |
| Check for problems | **Activity** |
| Reconnect QuickBooks | **Tools**. Needed if Intuit ends the sign-in; **Activity** says so |

The app cannot see Google reviews. Matching reviews to customers was excluded from the scope, so
this button is how it learns about one.

## Rules, as built

- Only fully paid invoices count. Voided invoices do not.
- A customer is recognised by QuickBooks ID and by email address, so a duplicate customer record
  is not emailed twice.
- Not asked again for 6 calendar months after a request, or after the review date if one is recorded.
- One reminder, 7 days after the first email, never earlier.
- Unsubscribing stops all future emails to that person.

## Decisions worth knowing

1. **A reminder more than 14 days late is cancelled, not sent.** This can happen after a long outage.
   It goes slightly beyond the scope and was kept on purpose. Change it with `REMINDER_MAX_DELAY_DAYS`.
2. **A skipped request is final.** Fixing an address helps that customer's next invoice.
3. **A changed email address is picked up with the next paid invoice.** A reminder goes to the
   address held when the invoice was paid. This has not been checked against the real sandbox.
4. **If the app stops while sending an email, that email is marked failed** and waits for the admin,
   because sending it again could duplicate it.
5. **The system polls QuickBooks** rather than receiving webhooks, so an email can follow a payment
   by up to one timer interval: 5 minutes on a server, 15 on Vercel as set up.
6. **Payments dated before the go-live date are never emailed**, so connecting an existing company
   does not email years of past customers.

## Security

- One admin password; five wrong tries from an address block it for 15 minutes, and 30 wrong tries
  from anywhere block all logins for 15 minutes.
- QuickBooks tokens are encrypted in the database with a key derived from `SECRET_KEY`.
- Secrets come from the environment or `.env`, which is never committed or built into the image.
- The mail password is only sent over an encrypted connection (except to a server on the same machine).
- Customer names, addresses and email text are stored unencrypted in the database. Protect the server
  and its backups accordingly.

## Before using it with a real business

This is a portfolio build. These are needed first:

- **Real QuickBooks access.** The code calls the sandbox address only. A live company needs Intuit's
  production keys, their app review, and a change in `app/sources/quickbooks.py`.
- **A real email provider** with a verified sending domain (any SMTP service, including SendGrid).
  Delivery to Gmail and Outlook and spam filtering are untested.
- **The real Google review link** in `REVIEW_LINK`.
- **A check of the rules that apply** to emailing your customers, and a postal address in the
  template if your law requires one.

## Not included (outside the scope)

Automatic review matching, analytics, multiple locations, several email providers, user roles,
a CRM and campaigns.
