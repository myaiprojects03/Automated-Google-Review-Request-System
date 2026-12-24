# Deployment

The app runs in two ways:

- **On Vercel**, with a Postgres database and an outside timer. See [Vercel](#vercel).
- **On a host that keeps it running**, such as your own server or a container service. See
  [Hosts that keep the app running](#hosts-that-keep-the-app-running).

## Vercel

Vercel runs the app only while a request is being handled. So the database is Postgres, and something
outside calls the app to look for paid invoices and send due emails. This fits the free Vercel, Neon
and cron-job.org plans for a demo. Vercel's free plan is for non-commercial use.

### 1. Create the project

1. Push the code to GitHub.
2. At <https://vercel.com>, **Add New > Project** and import the repository. It is detected as FastAPI.
3. Under **Storage**, add **Neon** (Postgres) from the Marketplace and connect it to the project. This
   sets `DATABASE_URL`. Choose a region in the US East, where Vercel runs the app by default.

### 2. Add the settings

In **Settings > Environment Variables**, for **Production**:

| Setting | Value |
|---|---|
| `ADMIN_PASSWORD` | At least 12 characters. Not the one used locally. |
| `SECRET_KEY` | At least 32 random characters |
| `CRON_SECRET` | At least 16 random characters, different from the key |
| `COMPANY_NAME`, `REVIEW_LINK` | Your business name and Google review link |
| `QB_MODE` | `simulated` for a public demo |
| `EMAIL_MODE` | `outbox` for a public demo |

This prints a suitable random value:

```powershell
.\.venv\Scripts\python -c "import secrets; print(secrets.token_hex(32))"
```

`BASE_URL` is taken from the project's Vercel address. Set it only if you use your own domain.

Deploy, then open `https://<your-app>.vercel.app/health`. It should report `"status": "ok"`. If it
shows an error, the reason is in the project's **Logs**, usually "Refusing to start" with the setting
to fix.

### 3. Load example data (optional)

Do this before setting up the timer, from your own computer, while the database is empty. Copy the
connection string from the Neon page, then:

```powershell
$env:DATABASE_URL = Read-Host "Paste the Neon connection string"
```

```powershell
$env:QB_MODE='simulated'; $env:EMAIL_MODE='outbox'; $env:BASE_URL='https://<your-app>.vercel.app'
```

The example emails use `COMPANY_NAME` and `REVIEW_LINK` from your computer's `.env`, so give them the
same values there as on Vercel first.

```powershell
.\.venv\Scripts\python -m scripts.load_demo_data
```

It takes a few minutes from far away. Close that terminal afterwards, so later runs use your own
database again. The unsubscribe links inside these example emails only work if `SECRET_KEY` on your
computer matches the one on Vercel.

### 4. Set up the timer

At <https://cron-job.org> (or any similar service), create a job:

- **Address:** `https://<your-app>.vercel.app/cron/run`
- **How often:** every **15 minutes**
- **Header:** `Authorization` with the value `Bearer <CRON_SECRET>`

A successful call answers with the result of the sync and of the email run.

Why not every 5 minutes: Neon's free plan includes
[100 compute hours a month](https://neon.com/docs/introduction/plans) and sleeps after 5 idle minutes.
Calls every 5 minutes would keep it awake all month and use the allowance up about halfway through.

`vercel.json` also has Vercel call the address once a day, as a backstop if the outside timer stops.

### 5. Real QuickBooks sandbox and real email (optional)

- QuickBooks: set `QB_MODE=sandbox`, `QB_CLIENT_ID` and `QB_CLIENT_SECRET`, add
  `https://<your-app>.vercel.app/qb/callback` to your app's redirect URIs at Intuit, redeploy, and
  press **Connect to QuickBooks** under **Tools**. Use a fresh database if example data is in this one.
- Email: set `EMAIL_MODE=smtp` and the `SMTP_*` settings, with `SMTP_PORT` 587 or 465.

### Good to know on Vercel

- Each change pushed to GitHub is deployed automatically. The database is kept.
- Preview deployments have no settings unless you add them, so they will not start. That keeps a test
  branch from emailing anyone.
- Logs are in the Vercel dashboard. There is no log file.
- Backups are those of your Neon plan.

## Hosts that keep the app running

### What the host must provide

| Need | Why |
|---|---|
| **Always running** (no sleeping when idle) | The timer that finds paid invoices and sends reminders runs inside the app |
| **Exactly one instance** | A second copy would have its own timer and could email people twice |
| **Persistent storage at `/data`** | The database and logs live there. Without it, a redeploy erases the history, and customers could be emailed again |
| **HTTPS** | The dashboard password travels over the connection |

A free plan that sleeps or has no persistent disk does not meet these needs.

### Settings to set on the host

Enter these as environment variables or secrets in the host's own screens. Never put `.env` in the
repository or the image.

| Setting | Value |
|---|---|
| `ADMIN_PASSWORD` | New, at least 12 characters. Not the one used locally. |
| `SECRET_KEY` | New, at least 32 random characters. Keep it: changing it breaks unsubscribe links already sent, signs you out and requires reconnecting QuickBooks. |
| `BASE_URL` | The public address, for example `https://reviews.example.com` |
| `TRUSTED_PROXY_HOPS` | Usually `1`: the number of proxies between visitors and the app |
| `COMPANY_NAME`, `REVIEW_LINK` | Your business name and Google review link |
| `QB_MODE` | `simulated` for a public demo, or `sandbox` |
| `EMAIL_MODE` | `outbox` for a public demo, or `smtp` with the `SMTP_*` settings |

The image already sets `PRODUCTION=true`, `DATABASE_URL`, `LOG_DIR` and `PORT=8000`. If the host sets
`PORT` itself, the app uses that.

With `PRODUCTION=true` or a public `BASE_URL`, the app **refuses to start** if the password or key is
weak, or a public address is not HTTPS. The log says which setting to fix.

For sandbox mode also set `QB_CLIENT_ID`, `QB_CLIENT_SECRET` and
`QB_REDIRECT_URI=<BASE_URL>/qb/callback`, and add that same address to the redirect URIs of your app
at <https://developer.intuit.com>.

### Run it

#### A hosting service that builds from a Dockerfile

1. Create a service from the GitHub repository.
2. Attach a persistent volume mounted at `/data`.
3. Add the settings above.
4. Keep it at one instance, with sleeping turned off.
5. Point the health check at `/health`.

#### Your own server with Docker

```bash
git clone https://github.com/myaiprojects03/Automated-Google-Review-Request-System.git
cd Automated-Google-Review-Request-System
cp .env.example .env    # then fill it in, including TRUSTED_PROXY_HOPS=1
docker compose up -d --build
```

The app listens on `127.0.0.1:8000` only. Put an HTTPS reverse proxy in front of it. With
[Caddy](https://caddyserver.com), which gets the certificate itself, the whole configuration is:

```
reviews.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

### After the first start

1. Open `<BASE_URL>/health`. It should report `"status": "ok"`.
2. Log in and check **Tools**.
3. For a public demo, load example data once, in the container's shell, while the database is empty:

   ```bash
   python -m scripts.load_demo_data
   ```

   With compose: `docker compose exec -u appuser app python -m scripts.load_demo_data`
4. For sandbox mode, press **Connect to QuickBooks**.

### Looking after it

- **Backups:** copy the whole `/data` folder with the app stopped. While it runs, copying only
  `app.db` can miss recent changes.
- **Updates:** pull the new code and redeploy. The database is kept, and new columns are added on start.
- **Logs:** the host's log view, `/data/logs/app.log`, or **Activity** in the dashboard for problems
  worth acting on.

### If something is wrong

| Symptom | Cause |
|---|---|
| Stops at start with "Refusing to start" | A weak or missing setting; the message names it |
| Unsubscribe links point to `localhost` | `BASE_URL` is not set to the public address |
| Intuit says the redirect URI is invalid | `QB_REDIRECT_URI` and the address registered at Intuit differ |
| "Saved QuickBooks sign-in cannot be read" | `SECRET_KEY` changed; connect again |
| Everyone is locked out after wrong passwords | Wait 15 minutes, or restart. Check `TRUSTED_PROXY_HOPS` |
| Emails wait with "could not reach the mail server" | Some hosts block SMTP ports on cheaper plans; try port 2525 or 587 |
