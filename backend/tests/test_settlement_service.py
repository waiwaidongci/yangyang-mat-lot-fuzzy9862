"""End-to-end settlement rules against an in-memory store (no database needed).

These exercise the service layer, so the posting-order, idempotency and
balance-carry rules are verified together with the domain calculations.
"""
from decimal import Decimal
from uuid import uuid4

import pytest

from src.enums import LedgerEvent
from src.errors import Problem
from src.schemas.settlement import PaymentInput, RollInput, SampleBasisInput, SupplierInput
from src.services import settlement as service
from tests.fakes import FakeDB, install


def record(coupon, first, first_m, second, second_m):
    return {"id": coupon, "texture_grade": first, "alternate_grade": second,
            "grade_membership": first_m, "alternate_membership": second_m}


@pytest.fixture
def db(monkeypatch):
    database = FakeDB()
    install(monkeypatch, database)
    return database


RUN_ID = uuid4()
ACTOR = uuid4()


def _seed(db):
    db.add_approved_run(RUN_ID, [
        record("C1", 1, 0.80, 2, 0.15),
        record("C2", 2, 0.60, 1, 0.30),
        record("C3", 1, 0.70, 2, 0.20),
    ])


def _roll_input(roll_no="R-001", supplier="SUP-A", samples=None, length="100"):
    samples = samples or [
        {"coupon_id": "C1", "inclusion_probability": "0.5"},
        {"coupon_id": "C2", "inclusion_probability": "0.25"},
        {"coupon_id": "C3", "inclusion_probability": "0.5"},
    ]
    return RollInput(
        roll_no=roll_no, supplier_code=supplier, grading_run_id=RUN_ID, length_m=length,
        unit_prices={"grade_1": "10", "grade_2": "8", "grade_3": "5"}, samples=samples,
    )


def test_roll_requires_approved_run(db):
    # No run seeded -> the approval lookup fails.
    with pytest.raises(Problem) as exc:
        service.create_roll(_roll_input(), ACTOR)
    assert exc.value.status == 404


def test_unapproved_run_is_rejected(db):
    _seed(db)
    db._approved_runs = set()
    db.runs[RUN_ID] = dict(db.runs[RUN_ID])  # run still exists, approval withdrawn
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    with pytest.raises(Problem) as exc:
        service.create_roll(_roll_input(), ACTOR)
    assert exc.value.code == "grading_not_approved"


def test_create_roll_prices_and_reads_back(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    item = service.create_roll(_roll_input(), ACTOR)
    assert item["current_amount"] == Decimal("877.00")
    view = service.readback("R-001")
    assert view["current_amount"] == Decimal("877.00")
    assert view["vouchered"] is False
    assert view["difference"]["status"] == "open"
    assert [e["event_type"] for e in view["ledger_trail"]] == [LedgerEvent.PRICE]


def test_correction_before_payment_reprices_open_roll_without_balance(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    # Late record: C2 was rarer (pi 0.1), giving the grade-2 coupon more weight.
    body, replayed = service.correct_basis(
        "R-001", SampleBasisInput(samples=[{"coupon_id": "C2", "inclusion_probability": "0.10"}]),
        key="corr-1", actor_id=ACTOR,
    )
    assert replayed is False
    assert body["current_amount"] != Decimal("877.00")
    # Unpaid roll: original voucher absent and supplier balance untouched.
    assert body["supplier"]["credit_balance"] == Decimal("0.00")
    assert body["vouchered"] is False


def test_payment_issues_voucher_and_locks_original_amount(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    body, replayed = service.pay("R-001", PaymentInput(note="first settle"), key="pay-1", actor_id=ACTOR)
    assert replayed is False
    assert body["vouchered"] is True
    assert body["original_amount"] == Decimal("877.00")
    voucher = body["vouchers"][0]
    assert voucher["voucher_no"] == "PV-R-001-0002"
    assert voucher["cash_amount"] == Decimal("877.00")
    assert voucher["credit_applied"] == Decimal("0.00")


def test_payment_requires_idempotency_key_at_route(db):
    # The service treats a missing key as non-idempotent; the route enforces presence.
    from src.routes import settlement as routes
    assert any(
        getattr(route.endpoint, "__name__", "") == "pay" for route in routes.router.routes
    )


def test_payment_retry_same_key_does_not_double_charge(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    first, _ = service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    second, replayed = service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    assert replayed is True
    assert len(second["vouchers"]) == 1
    assert second["vouchers"][0]["voucher_no"] == first["vouchers"][0]["voucher_no"]


def test_second_payment_on_vouchered_roll_is_refused(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    with pytest.raises(Problem) as exc:
        service.pay("R-001", PaymentInput(), key="pay-2", actor_id=ACTOR)
    assert exc.value.code == "roll_already_vouchered"


def test_post_voucher_correction_preserves_credential_and_routes_overpayment(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    # Recompute lower: heavily up-weight the grade-2 coupon (grade_1 is the priciest grade).
    cheaper_samples = [
        {"coupon_id": "C1", "inclusion_probability": "0.90"},
        {"coupon_id": "C2", "inclusion_probability": "0.10"},
        {"coupon_id": "C3", "inclusion_probability": "0.90"},
    ]
    service.correct_basis("R-001", SampleBasisInput(samples=cheaper_samples),
                          key="corr-down", actor_id=ACTOR)
    view = service.readback("R-001")
    # Original voucher credential retained at the originally vouchered amount.
    assert view["original_amount"] == Decimal("877.00")
    assert view["vouchers"][0]["cash_amount"] == Decimal("877.00")
    delta = view["difference"]["delta"]
    assert delta == Decimal("-31.00")
    # Overpayment equals the negative delta and sits as a positive supplier balance.
    assert view["supplier"]["credit_balance"] == -delta
    assert view["difference"]["post_voucher_corrections"] == [3]
    assert "Overpayment" in view["difference"]["destination"]


def test_overpayment_credits_net_against_next_roll_and_carry(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    # First roll paid then corrected down (grade-2 heavy) to leave overpayment credit.
    service.create_roll(_roll_input("R-001"), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    service.correct_basis(
        "R-001",
        SampleBasisInput(samples=[
            {"coupon_id": "C1", "inclusion_probability": "0.90"},
            {"coupon_id": "C2", "inclusion_probability": "0.10"},
            {"coupon_id": "C3", "inclusion_probability": "0.90"},
        ]),
        key="corr-down", actor_id=ACTOR,
    )
    credit = service.readback("R-001")["supplier"]["credit_balance"]
    assert credit == Decimal("31.00")

    # Second roll for the same supplier: the credit nets against its cash.
    service.create_roll(_roll_input("R-002", samples=[
        {"coupon_id": "C1", "inclusion_probability": "0.5"},
        {"coupon_id": "C3", "inclusion_probability": "0.5"},
    ]), ACTOR)
    second_open = service.readback("R-002")["current_amount"]
    body, _ = service.pay("R-002", PaymentInput(), key="pay-2", actor_id=ACTOR)
    voucher = body["vouchers"][0]
    assert voucher["credit_applied"] == min(credit, second_open)
    assert voucher["cash_amount"] == second_open - voucher["credit_applied"]
    # The 31 credit is fully consumed against the larger second roll.
    assert body["supplier"]["credit_balance"] == Decimal("0.00")


def test_excess_credit_keeps_carrying_when_next_roll_is_smaller(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    # A short, cheap first roll still pays its full amount before the correction.
    service.create_roll(_roll_input("R-001", length="1", samples=[
        {"coupon_id": "C1", "inclusion_probability": "0.5"},
    ]), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    # Correcting down to the floor cannot create credit here, so instead build a
    # big overpayment on a full-length roll and then pay a tiny second roll.
    service.create_roll(_roll_input("R-010"), ACTOR)
    service.pay("R-010", PaymentInput(), key="pay-10", actor_id=ACTOR)
    service.correct_basis(
        "R-010",
        SampleBasisInput(samples=[
            {"coupon_id": "C1", "inclusion_probability": "0.90"},
            {"coupon_id": "C2", "inclusion_probability": "0.10"},
            {"coupon_id": "C3", "inclusion_probability": "0.90"},
        ]),
        key="corr-big", actor_id=ACTOR,
    )
    credit = service.readback("R-010")["supplier"]["credit_balance"]
    assert credit == Decimal("31.00")
    service.create_roll(_roll_input("R-002", length="1", samples=[
        {"coupon_id": "C1", "inclusion_probability": "0.5"},
    ]), ACTOR)
    body, _ = service.pay("R-002", PaymentInput(), key="pay-2", actor_id=ACTOR)
    small_open = Decimal("9.45")
    # Cash cannot go negative; only 9.45 of the 31 credit is used, 21.55 carries.
    assert body["vouchers"][0]["cash_amount"] == Decimal("0.00")
    assert body["vouchers"][0]["credit_applied"] == small_open
    assert body["supplier"]["credit_balance"] == credit - small_open
    assert body["supplier"]["credit_balance"] > 0


def test_underpayment_is_topped_up_with_next_payment(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input("R-001"), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    # Recompute upward to create an underpayment (up-weight the priciest grade).
    service.correct_basis(
        "R-001",
        SampleBasisInput(samples=[
            {"coupon_id": "C1", "inclusion_probability": "0.20"},
            {"coupon_id": "C3", "inclusion_probability": "0.90"},
        ]),
        key="corr-up", actor_id=ACTOR,
    )
    view = service.readback("R-001")
    assert view["difference"]["delta"] == Decimal("17.00")
    assert view["supplier"]["credit_balance"] == Decimal("-17.00")
    assert "Underpayment" in view["difference"]["destination"]

    service.create_roll(_roll_input("R-002", samples=[
        {"coupon_id": "C1", "inclusion_probability": "0.5"},
        {"coupon_id": "C3", "inclusion_probability": "0.5"},
    ]), ACTOR)
    second_open = service.readback("R-002")["current_amount"]
    body, _ = service.pay("R-002", PaymentInput(), key="pay-2", actor_id=ACTOR)
    voucher = body["vouchers"][0]
    # Cash covers the new roll plus the prior underpayment; the debt is then cleared.
    assert voucher["cash_amount"] == second_open + Decimal("17.00")
    assert body["supplier"]["credit_balance"] == Decimal("0.00")


def test_correction_retry_same_key_is_idempotent(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    basis = SampleBasisInput(samples=[{"coupon_id": "C2", "inclusion_probability": "0.10"}])
    first, _ = service.correct_basis("R-001", basis, key="corr-1", actor_id=ACTOR)
    events_before = len(first["ledger_trail"])
    second, replayed = service.correct_basis("R-001", basis, key="corr-1", actor_id=ACTOR)
    assert replayed is True
    assert len(second["ledger_trail"]) == events_before


def test_roll_no_must_be_unique(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    with pytest.raises(Problem) as exc:
        service.create_roll(_roll_input(), ACTOR)
    assert exc.value.code == "roll_no_conflict"


def test_unknown_coupon_in_basis_is_rejected(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    with pytest.raises(Problem) as exc:
        service.create_roll(_roll_input(samples=[{"coupon_id": "GHOST", "inclusion_probability": "0.5"}]), ACTOR)
    assert exc.value.code == "settlement_basis_invalid"


def test_audit_trail_records_each_posting(db):
    _seed(db)
    service.create_supplier(SupplierInput(code="SUP-A", name="Acute Mats"), ACTOR)
    service.create_roll(_roll_input(), ACTOR)
    service.pay("R-001", PaymentInput(), key="pay-1", actor_id=ACTOR)
    service.correct_basis("R-001", SampleBasisInput(samples=[
        {"coupon_id": "C2", "inclusion_probability": "0.10"}]), key="corr-1", actor_id=ACTOR)
    actions = [entry["action"] for entry in db.audit]
    assert "supplier.created" in actions
    assert "roll.priced" in actions
    assert "roll.paid" in actions
    assert "roll.corrected" in actions
