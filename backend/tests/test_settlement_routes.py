"""HTTP wiring: auth/role guards and the payment Idempotency-Key requirement."""
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")

from src.app import app  # noqa: E402
from src.enums import Role  # noqa: E402
from tests.fakes import FakeDB, install  # noqa: E402


FINANCE = {"id": uuid4(), "username": "fin", "role": Role.FINANCE}
READER = {"id": uuid4(), "username": "rd", "role": Role.READER}


@pytest.fixture
def client(monkeypatch):
    database = FakeDB()
    install(monkeypatch, database)
    # Bypass the Redis write-quota probe and the real client for the in-process tests.
    monkeypatch.setattr("src.routes.settlement.write_allowed", lambda *a, **k: True)
    monkeypatch.setattr("src.cache.client", type("StubRedis", (), {"close": lambda self: None,
                                                                    "ping": lambda self: True})())
    # The lifespan would otherwise open real pools and run migrations.
    monkeypatch.setattr("src.lifecycle.pool", type("StubPool", (), {
        "open": lambda self, wait=False: None, "close": lambda self: None})())
    monkeypatch.setattr("src.lifecycle.migrate", lambda: None)

    def override(user):
        def _dep():
            return user
        return _dep

    from src.principal import current_user, require
    app.dependency_overrides[current_user] = override(FINANCE)
    app.dependency_overrides[require(Role.FINANCE)] = override(FINANCE)
    with TestClient(app) as test_client:
        yield test_client, database
    app.dependency_overrides.clear()


def _roll_payload():
    return {
        "roll_no": "R-HTTP-1",
        "supplier_code": "SUP-A",
        "grading_run_id": str(uuid4()),
        "length_m": "100",
        "unit_prices": {"grade_1": "10", "grade_2": "8", "grade_3": "5"},
        "samples": [{"coupon_id": "C1", "inclusion_probability": "0.5"}],
    }


def test_supplier_creation_requires_finance_role(client):
    test_client, _ = client
    response = test_client.post("/api/roll-settlements/suppliers", json={"code": "SUP-A", "name": "Acute Mats"})
    assert response.status_code == 201
    assert response.json()["code"] == "SUP-A"


def test_payment_without_idempotency_key_is_rejected(client):
    test_client, database = client
    database.add_approved_run(uuid4(), [
        {"id": "C1", "texture_grade": 1, "alternate_grade": 2,
         "grade_membership": 0.8, "alternate_membership": 0.15},
    ])
    # Drive the service directly up to a priced roll, then hit the payment route.
    from src.schemas.settlement import RollInput, SupplierInput
    from src.services import settlement as service
    run_id = next(iter(database.runs))
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), FINANCE["id"])
    payload = _roll_payload()
    payload["grading_run_id"] = str(run_id)
    service.create_roll(RollInput(**payload), FINANCE["id"])

    response = test_client.post("/api/roll-settlements/rolls/R-HTTP-1/payments", json={"note": ""})
    assert response.status_code == 422
    assert response.json()["code"] == "idempotency_key_required"


def test_payment_with_idempotency_key_succeeds_and_is_replay_safe(client):
    test_client, database = client
    from src.schemas.settlement import RollInput, SupplierInput
    from src.services import settlement as service
    database.add_approved_run(uuid4(), [
        {"id": "C1", "texture_grade": 1, "alternate_grade": 2,
         "grade_membership": 0.8, "alternate_membership": 0.15},
    ])
    run_id = next(iter(database.runs))
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), FINANCE["id"])
    payload = _roll_payload()
    payload["grading_run_id"] = str(run_id)
    service.create_roll(RollInput(**payload), FINANCE["id"])

    headers = {"Idempotency-Key": "http-pay-1"}
    first = test_client.post("/api/roll-settlements/rolls/R-HTTP-1/payments", json={}, headers=headers)
    second = test_client.post("/api/roll-settlements/rolls/R-HTTP-1/payments", json={}, headers=headers)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["vouchers"][0]["voucher_no"] == second.json()["vouchers"][0]["voucher_no"]
    assert len(first.json()["vouchers"]) == 1


def test_reader_cannot_create_supplier(client):
    test_client, _ = client
    from src.principal import current_user
    # The route's role guard wraps current_user; presenting a non-finance user denies it.
    app.dependency_overrides[current_user] = lambda: READER
    response = test_client.post("/api/roll-settlements/suppliers", json={"code": "XX", "name": "Nope"})
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
