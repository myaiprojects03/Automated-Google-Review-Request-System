"""Lets an outside timer run the sync and send due emails.

Used where the app cannot keep a timer of its own (Vercel). The caller sends
"Authorization: Bearer <CRON_SECRET>". Without that setting the address does not
exist. Calling it more often than needed is harmless.
"""

import hmac

from fastapi import APIRouter, HTTPException, Request

from app.scheduler import _cycle_job

router = APIRouter(tags=["Timer"])


@router.api_route("/cron/run", methods=["GET", "POST"], include_in_schema=False)
def run(request: Request):
    secret = request.app.state.settings.cron_secret.get_secret_value()
    if not secret:
        raise HTTPException(status_code=404)
    sent = request.headers.get("authorization", "")
    if not hmac.compare_digest(sent.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(status_code=401, detail="Wrong or missing secret")

    synced, emailed = _cycle_job(request.app)
    return {
        "sync": {"status": synced.status, "message": synced.message},
        "emails": {"status": emailed.status, "message": emailed.message},
    }
