"""Transactional roll settlement: pricing, corrections, payments and readback.

Corrections and payments serialize on the supplier row (locked first) and then
the roll row, so concurrent postings are applied in the order they reach the
database.  Every posting gets a per-roll monotonic ``seq`` on the ledger.
"""
import hashlib
import json
from decimal import Decimal

from src.database import pool
from src.domain import settlement as domain
from src.enums import LedgerEvent, Verdict
from src.errors import Problem
from src.models import audit, ledger, reviews, rolls, roll_samples, suppliers, vouchers


def _approved_membership_index(conn, grading_run_id):
    run = conn.execute("SELECT * FROM runs WHERE id=%s", (grading_run_id,)).fetchone()
    if run is None:
        raise Problem(404, "run_missing", "Grading run was not found.")
    review = reviews.retrieve(conn, grading_run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "grading_not_approved", "Settlement requires an approved grading run.")
    records = run["report"]["artifact"]["records"]
    return {record["id"]: record for record in records}, run["report"]["dataset_sha256"]


def _basis_hash(grading_run_id, samples, length_m, unit_prices):
    payload = {
        "grading_run_id": str(grading_run_id),
        "length_m": str(length_m),
        "unit_prices": {key: str(value) for key, value in sorted(unit_prices.items())},
        "samples": sorted(
            ({"coupon_id": s["coupon_id"], "inclusion_probability": str(s["inclusion_probability"])}
             for s in samples),
            key=lambda item: item["coupon_id"],
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _sample_dicts(samples):
    return [
        {"coupon_id": s.coupon_id, "inclusion_probability": Decimal(str(s.inclusion_probability))}
        for s in samples
    ]


def create_supplier(data, actor_id):
    with pool.connection() as conn:
        existing = suppliers.by_code(conn, data.code)
        if existing is not None:
            raise Problem(409, "supplier_code_conflict", "That supplier code already exists.")
        supplier = suppliers.insert(conn, data.code, data.name, actor_id)
        audit.record(conn, actor_id, "supplier.created", supplier["id"], {"code": data.code})
    return supplier


def supplier_detail(supplier_code):
    with pool.connection() as conn:
        supplier = suppliers.by_code(conn, supplier_code)
        if supplier is None:
            raise Problem(404, "supplier_missing", "Supplier was not found.")
        roll_rows = rolls.list_for_supplier(conn, supplier["id"])
    return {**supplier, "rolls": roll_rows}


def _compute(conn, roll_row, sample_rows):
    index, _ = _approved_membership_index(conn, roll_row["grading_run_id"])
    try:
        return domain.settle_roll(
            roll_row["length_m"], sample_rows, index, roll_row["unit_prices"],
        )
    except ValueError as error:
        raise Problem(422, "settlement_basis_invalid", str(error)) from None


def create_roll(data, actor_id):
    sample_rows = _sample_dicts(data.samples)
    with pool.connection() as conn:
        supplier = suppliers.retrieve(conn, _supplier_id_by_code(conn, data.supplier_code), lock=True)
        if rolls.by_roll_no(conn, data.roll_no) is not None:
            raise Problem(409, "roll_no_conflict", "That roll number already exists.")
        membership_index, dataset_sha = _approved_membership_index(conn, data.grading_run_id)
        unit_prices = {key: Decimal(str(value)) for key, value in data.unit_prices.items()}
        try:
            result = domain.settle_roll(data.length_m, sample_rows, membership_index, unit_prices)
        except ValueError as error:
            raise Problem(422, "settlement_basis_invalid", str(error)) from None
        basis_sha = _basis_hash(data.grading_run_id, sample_rows, data.length_m, unit_prices)
        roll = rolls.insert(
            conn, data.roll_no, supplier["id"], data.grading_run_id,
            Decimal(str(data.length_m)), unit_prices, result, basis_sha, actor_id,
        )
        roll_samples.upsert_many(conn, roll["id"], sample_rows)
        event = ledger.add(
            conn, roll["id"], ledger.next_seq(conn, roll["id"]), LedgerEvent.PRICE,
            result["amount"], supplier["credit_balance"], None,
            {"grade_proportions": result["grade_proportions"], "dataset_sha256": dataset_sha,
             "basis_sha256": basis_sha}, actor_id,
        )
        audit.record(conn, actor_id, "roll.priced", roll["id"],
                     {"amount": str(result["amount"]), "ledger_seq": event["seq"]})
    return readback(data.roll_no)


def _supplier_id_by_code(conn, code):
    supplier = suppliers.by_code(conn, code)
    if supplier is None:
        raise Problem(404, "supplier_missing", "Supplier was not found.")
    return supplier["id"]


def _locked_roll(conn, roll_no):
    roll = rolls.by_roll_no(conn, roll_no)
    if roll is None:
        raise Problem(404, "roll_missing", "Roll was not found.")
    supplier = suppliers.retrieve(conn, roll["supplier_id"], lock=True)
    roll = rolls.retrieve(conn, roll["id"], lock=True)
    return supplier, roll


def correct_basis(roll_no, data, key, actor_id):
    """Late sampling records / probability corrections reprice the roll."""
    incoming = _sample_dicts(data.samples)
    with pool.connection() as conn:
        supplier, roll = _locked_roll(conn, roll_no)
        repeat = ledger.find_idempotent(conn, roll["id"], LedgerEvent.CORRECTION, key)
        if repeat is not None:
            return _readback(conn, roll), True
        roll_samples.upsert_many(conn, roll["id"], incoming)
        sample_rows = roll_samples.for_roll(conn, roll["id"])
        result = _compute(conn, roll, sample_rows)
        previous_amount = Decimal(roll["computed_amount"])
        current_amount = result["amount"]
        delta = domain.correction_delta(previous_amount, current_amount)
        new_balance = domain.corrected_balance(supplier["credit_balance"], delta, roll["vouchered"])
        basis_sha = _basis_hash(
            roll["grading_run_id"], sample_rows, roll["length_m"], roll["unit_prices"],
        )
        rolls.update_basis(conn, roll["id"], current_amount, result["grade_proportions"], basis_sha)
        conn.execute("UPDATE suppliers SET credit_balance=%s WHERE id=%s",
                     (new_balance, supplier["id"]))
        event = ledger.add(
            conn, roll["id"], ledger.next_seq(conn, roll["id"]), LedgerEvent.CORRECTION,
            delta, new_balance, key,
            {"previous_amount": str(previous_amount), "current_amount": str(current_amount),
             "delta": str(delta), "vouchered": roll["vouchered"],
             "routed_to": "supplier_balance" if roll["vouchered"] else "open_roll",
             "grade_proportions": result["grade_proportions"], "basis_sha256": basis_sha,
             "updated_coupons": [s["coupon_id"] for s in incoming]}, actor_id,
        )
        audit.record(conn, actor_id, "roll.corrected", roll["id"],
                     {"delta": str(delta), "ledger_seq": event["seq"], "balance": str(new_balance)})
    return readback(roll_no), False


def pay(roll_no, data, key, actor_id):
    """Pay the open roll; retries with the same key never deduct or top up twice."""
    with pool.connection() as conn:
        supplier, roll = _locked_roll(conn, roll_no)
        repeat = ledger.find_idempotent(conn, roll["id"], LedgerEvent.PAYMENT, key)
        if repeat is not None:
            existing = vouchers.by_ledger_event(conn, repeat["id"])
            return _readback(conn, roll, existing), True
        if roll["vouchered"]:
            raise Problem(409, "roll_already_vouchered",
                          "This roll already has a payment voucher; corrections route to the supplier balance.")
        split = domain.payment_split(roll["computed_amount"], supplier["credit_balance"])
        seq = ledger.next_seq(conn, roll["id"])
        event = ledger.add(
            conn, roll["id"], seq, LedgerEvent.PAYMENT, split["cash"], split["balance_after"], key,
            {"open_amount": str(split["open_amount"]), "credit_applied": str(split["credited"]),
             "cash": str(split["cash"]), "balance_before": str(split["balance_before"]),
             "balance_after": str(split["balance_after"]), "note": data.note}, actor_id,
        )
        voucher_no = f"PV-{roll['roll_no']}-{seq:04d}"
        voucher = vouchers.create(
            conn, roll["id"], supplier["id"], event["id"], split, actor_id, voucher_no,
        )
        rolls.mark_vouchered(conn, roll["id"], voucher["id"], split["open_amount"])
        conn.execute("UPDATE suppliers SET credit_balance=%s WHERE id=%s",
                     (split["balance_after"], supplier["id"]))
        audit.record(conn, actor_id, "roll.paid", roll["id"],
                     {"voucher_no": voucher_no, "cash": str(split["cash"]),
                      "credit_applied": str(split["credited"]), "ledger_seq": seq})
    return readback(roll_no), False


def _difference_block(roll, events):
    if not roll["vouchered"]:
        return {
            "status": "open",
            "original_amount": None,
            "current_amount": Decimal(roll["computed_amount"]),
            "delta": None,
            "destination": "Unpaid rolls are simply repriced; no voucher has been issued.",
        }
    original = Decimal(roll["original_amount"])
    current = Decimal(roll["computed_amount"])
    delta = current - original
    if delta == 0:
        destination = "No difference: the voucher still matches the recomputed amount."
    elif delta < 0:
        destination = "Overpayment held on the supplier balance and netted against the next roll."
    else:
        destination = "Underpayment added to the supplier balance and topped up with the next payment."
    first_payment_seq = min(
        (event["seq"] for event in events if event["event_type"] == LedgerEvent.PAYMENT),
        default=None,
    )
    return {
        "status": "vouchered",
        "original_amount": original,
        "current_amount": current,
        "delta": domain.money(delta),
        "destination": destination,
        "post_voucher_corrections": [
            event["seq"] for event in events
            if event["event_type"] == LedgerEvent.CORRECTION
            and first_payment_seq is not None and event["seq"] > first_payment_seq
        ],
    }


def _readback(conn, roll, focus_voucher=None):
    supplier = suppliers.retrieve(conn, roll["supplier_id"])
    sample_rows = roll_samples.for_roll(conn, roll["id"])
    events = ledger.for_roll(conn, roll["id"])
    voucher_rows = vouchers.all_for_roll(conn, roll["id"])
    voucher_map = {voucher["ledger_event_id"]: voucher for voucher in voucher_rows}
    trail = []
    for event in events:
        entry = {
            "seq": event["seq"], "event_type": event["event_type"],
            "amount": Decimal(event["amount"]),
            "supplier_balance_after": Decimal(event["supplier_balance_after"]),
            "payload": event["payload"], "created_at": event["created_at"],
        }
        if event["id"] in voucher_map:
            entry["voucher_no"] = voucher_map[event["id"]]["voucher_no"]
        trail.append(entry)
    return {
        "roll_no": roll["roll_no"],
        "supplier": {"code": supplier["code"], "name": supplier["name"],
                     "credit_balance": Decimal(supplier["credit_balance"])},
        "grading_run_id": roll["grading_run_id"],
        "length_m": Decimal(roll["length_m"]),
        "unit_prices": {key: Decimal(str(value)) for key, value in roll["unit_prices"].items()},
        "grade_proportions": {key: Decimal(str(value)) for key, value in roll["grade_proportions"].items()},
        "samples": sample_rows,
        "vouchered": roll["vouchered"],
        "original_amount": Decimal(roll["original_amount"]) if roll["original_amount"] is not None else None,
        "current_amount": Decimal(roll["computed_amount"]),
        "basis_sha256": roll["basis_sha256"],
        "difference": _difference_block(roll, events),
        "vouchers": [
            {
                "voucher_no": voucher["voucher_no"], "cash_amount": Decimal(voucher["cash_amount"]),
                "open_amount": Decimal(voucher["open_amount"]),
                "credit_applied": Decimal(voucher["credit_applied"]),
                "supplier_balance_before": Decimal(voucher["supplier_balance_before"]),
                "supplier_balance_after": Decimal(voucher["supplier_balance_after"]),
                "created_at": voucher["created_at"],
            }
            for voucher in voucher_rows
        ],
        "ledger_trail": trail,
        "focus_voucher": focus_voucher["voucher_no"] if focus_voucher else None,
    }


def readback(roll_no):
    with pool.connection() as conn:
        roll = rolls.by_roll_no(conn, roll_no)
        if roll is None:
            raise Problem(404, "roll_missing", "Roll was not found.")
        return _readback(conn, roll)


def list_rolls(limit, offset):
    with pool.connection() as conn:
        return rolls.latest(conn, limit, offset)
