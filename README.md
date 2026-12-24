# Automated Google Review Request System

When a QuickBooks Online invoice is paid in full, the customer gets a short email asking for a
Google review. One reminder follows seven days later unless the review has been recorded, and nobody
is asked again for six months.

A portfolio project. It works with the QuickBooks **sandbox** or with a built-in simulator, so it can
be tried without any account.

## What it does

- Checks for paid invoices every five minutes. Partly paid and unpaid invoices are ignored.
- Sends a personalised email with your review link and an unsubscribe link.
- Sends one reminder after 7 days, cancelled if the review is marked as received.
- Skips customers who were asked in the last 6 months, or who have no valid email address, and records why.
- Gives the admin a dashboard: customers, request and email history, statuses, **review received**,
  retry for failed emails, an activity log and CSV export.

## Try it locally

Needs Python 3.14. All commands are for PowerShell, run in the project folder.

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\python -m pip install -r requirements.txt
```

```powershell
Copy-Item .env.example .env
```

In `.env`, set `ADMIN_PASSWORD` (the dashboard password) and `SECRET_KEY` (long random text). This
prints a suitable key:

```powershell
.\.venv\Scripts\python -c "import secrets; print(secrets.token_hex(32))"
```

Start it, then open <http://localhost:8000> and log in:

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

### With example data

This loads a few weeks of invented activity into a separate database, so your own is not touched.
Nothing is emailed.

```powershell
$env:QB_MODE='simulated'; $env:EMAIL_MODE='outbox'; $env:DATABASE_URL='sqlite:///./data/demo.db'
```

```powershell
.\.venv\Scripts\python -m scripts.load_demo_data
```

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

Those settings last as long as that terminal window. Open a new one to return to your usual data.

To walk through the flow by hand, use **Tools** in the dashboard: add a customer and an invoice, pay
it, press **Check for paid invoices now**, then **Send due emails now**. The app's clock can be moved
forward to see the reminder and the six-month rule.

## Settings

All settings are in `.env`; `.env.example` explains each one. The ones you are most likely to change:

| Setting | Meaning |
|---|---|
| `COMPANY_NAME`, `REVIEW_LINK` | Shown in the emails. Replace the placeholder link with your own. |
| `QB_MODE` | `simulated` or `sandbox` |
| `EMAIL_MODE` | `outbox` (store only) or `smtp` (really send) |
| `BASE_URL` | The address of the app. Unsubscribe links use it. |
| `REMINDER_AFTER_DAYS`, `SUPPRESSION_MONTHS` | 7 and 6 |
| `GO_LIVE_DATE` | Invoices paid before this date are never emailed |

The email wording is in `email_templates.toml`. Changes apply to the next email, with no restart.

### QuickBooks sandbox

1. Create an app at <https://developer.intuit.com> with the **QuickBooks Online Accounting** scope.
2. Add `http://localhost:8000/qb/callback` as a redirect URI in its development settings.
3. In `.env` set `QB_MODE=sandbox`, `QB_CLIENT_ID` and `QB_CLIENT_SECRET`.
4. Start the app, open **Tools**, and press **Connect to QuickBooks**.

### Email

Set `EMAIL_MODE=smtp` and the `SMTP_*` settings. [Mailtrap](https://mailtrap.io)'s test inbox is
safe for trying it out: it catches every message and delivers none.

## Tests

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
```

```powershell
.\.venv\Scripts\python -m pytest
```

Tests use temporary SQLite files. To run them against Postgres instead, set `TEST_DATABASE_URL` to
an empty database with `test` in its name. Its tables are dropped before each test.

## Layout

| Path | Contents |
|---|---|
| `app/` | The application (FastAPI, SQLite or Postgres, server-rendered pages) |
| `app/sources/` | QuickBooks sandbox and simulator |
| `tests/` | Unit and end-to-end tests |
| `scripts/` | Example data loader |
| `vercel.json` | For running it on Vercel |
| `Dockerfile`, `compose.yaml` | For running it on a server |

## More

- [Deployment](docs/DEPLOYMENT.md): Vercel, or a server with Docker
- [Handover](docs/HANDOVER.md): rules, daily use, decisions and limits
- [Test report](docs/PHASE6_TEST_REPORT.md)
