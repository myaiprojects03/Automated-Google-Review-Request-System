"""The simulator controls, used the way the dashboard (and /docs) will use them."""

import pytest
from fastapi.testclient import TestClient

from app import clock
from app.main import create_app


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        yield client


def make_invoice(client, amount="150.00", email="ali@example.com"):
    customer = client.post("/sim/customers", json={"name": "Ali Khan", "email": email}).json()
    return client.post(
        "/sim/invoices", json={"customer_id": customer["customer_id"], "amount": amount}
    ).json()


def test_full_workflow_from_invoice_to_queued_request(client):
    invoice = make_invoice(client)
    assert invoice["status"] == "unpaid" and invoice["balance"] == 150.0

    paid = client.post(f"/sim/invoices/{invoice['invoice_id']}/pay").json()
    assert paid["status"] == "paid" and paid["balance"] == 0

    result = client.post("/sync/run").json()
    assert (result["status"], result["new_requests"]) == ("ok", 1)
    assert client.get("/sync/status").json()["review_requests"] == {"pending": 1}


def test_partial_payment_then_the_rest(client):
    invoice = make_invoice(client)
    part = client.post(f"/sim/invoices/{invoice['invoice_id']}/pay", json={"amount": "50.00"}).json()
    assert part["status"] == "partially paid" and part["balance"] == 100.0
    assert client.post("/sync/run").json()["new_requests"] == 0

    client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    assert client.post("/sync/run").json()["new_requests"] == 1


def test_paying_twice_or_overpaying_is_refused(client):
    invoice = make_invoice(client)
    over = client.post(f"/sim/invoices/{invoice['invoice_id']}/pay", json={"amount": "999.00"})
    assert over.status_code == 400
    client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    again = client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    assert again.status_code == 400 and "already" in again.json()["detail"]


def test_touching_a_paid_invoice_does_not_queue_it_again(client):
    invoice = make_invoice(client)
    client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    client.post("/sync/run")
    client.post(f"/sim/invoices/{invoice['invoice_id']}/touch")
    result = client.post("/sync/run").json()
    assert (result["new_requests"], result["already_known"]) == (0, 1)


def test_voided_invoice_is_not_queued(client):
    invoice = make_invoice(client)
    voided = client.post(f"/sim/invoices/{invoice['invoice_id']}/void").json()
    assert voided["status"] == "voided"
    assert client.post("/sync/run").json()["new_requests"] == 0


def test_bad_input_is_a_clear_400_not_a_crash(client):
    assert client.post("/sim/customers", json={"name": "  "}).status_code == 400
    assert client.post("/sim/invoices", json={"customer_id": "SIM-C99", "amount": "10.00"}).status_code == 400
    assert client.post("/sim/invoices/SIM-I99/pay").status_code == 400
    assert client.post("/sim/invoices/nonsense/pay").status_code == 400
    assert client.post("/sim/invoices", json={"customer_id": "SIM-C1", "amount": "-5"}).status_code == 422


def test_invalid_email_can_be_set_to_test_skipping(client):
    invoice = make_invoice(client, email="not-an-email")
    state = client.get("/sim/state").json()
    assert state["customers"][0]["email"] == "not-an-email"
    updated = client.post(f"/sim/customers/{invoice['customer_id']}/email", json={"email": None}).json()
    assert updated["email"] is None


def test_state_lists_customers_invoices_and_clock(client):
    make_invoice(client)
    state = client.get("/sim/state").json()
    assert len(state["customers"]) == 1 and len(state["invoices"]) == 1
    assert state["clock"]["days_ahead"] == 0


def test_clock_can_move_forward_and_reset(client):
    moved = client.post("/sim/clock/advance", json={"days": 7}).json()
    assert moved["days_ahead"] == 7
    assert clock.get_offset().days == 7
    assert client.post("/sim/clock/advance", json={"days": 0}).status_code == 422
    assert client.post("/sim/clock/reset").json()["days_ahead"] == 0


def test_clock_jump_is_remembered_by_a_restarted_app(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as first:
        first.post("/sim/clock/advance", json={"days": 30})
    clock.reset()  # a fresh process starts with no offset
    with TestClient(create_app(settings, start_background_jobs=False)) as second:
        assert second.get("/sim/state").json()["clock"]["days_ahead"] == 30


def test_invoices_created_after_a_reset_are_still_found(client):
    first = make_invoice(client)
    client.post(f"/sim/invoices/{first['invoice_id']}/pay")
    client.post("/sim/clock/advance", json={"days": 60})
    client.post("/sync/run")
    client.post("/sim/clock/reset")  # time moves back, so the progress marker must be forgotten
    second = make_invoice(client)
    client.post(f"/sim/invoices/{second['invoice_id']}/pay")
    assert client.post("/sync/run").json()["new_requests"] == 1
