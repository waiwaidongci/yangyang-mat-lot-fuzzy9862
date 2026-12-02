"""In-memory stand-ins for PostgreSQL so the transactional service can run
without a database.  The fakes implement only the SQL shapes used by the
settlement models: row locks, upserts, sequences, idempotency lookups and JSON.
"""
from contextlib import contextmanager
from decimal import Decimal

from psycopg.types.json import Jsonb


class Row(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._result = None

    def execute(self, sql, args=()):
        self._result = self.db.dispatch(sql, args)
        return self

    def fetchone(self):
        result = self._result
        self._result = None
        return result

    def fetchall(self):
        result = self._result
        self._result = None
        return result


class FakeConn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, args=()):
        cursor = FakeCursor(self.db)
        cursor.execute(sql, args)
        return cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakePool:
    def __init__(self, db):
        self.db = db

    @contextmanager
    def connection(self):
        # Serialize every request, mirroring row locks under a single writer.
        self.db.lock()
        try:
            yield FakeConn(self.db)
        finally:
            self.db.unlock()

    def open(self, wait=False):
        pass

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.suppliers = {}
        self.rolls = {}
        self.samples = {}
        self.events = []
        self.vouchers = {}
        self.audit = []
        self.runs = {}
        self.users = {}
        self._locked = False

    def lock(self):
        self._locked = True

    def unlock(self):
        self._locked = False

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _plain(value):
        if isinstance(value, Jsonb):
            return value.obj
        return value

    def dispatch(self, sql, args):
        text = " ".join(sql.split())
        if text.startswith("SELECT * FROM runs WHERE id="):
            return Row(self.runs[args[0]]) if args[0] in self.runs else None
        if text.startswith("SELECT r.run_id"):
            return self._review(args[0])
        if "FROM suppliers WHERE code=" in text:
            return self._supplier_by_code(args[0])
        if "FROM suppliers WHERE id=" in text:
            return self._supplier_by_id(args[0], "FOR UPDATE" in text)
        if text.startswith("INSERT INTO suppliers"):
            return self._insert_supplier(args)
        if "FROM material_rolls WHERE roll_no=" in text:
            return self._roll_by_no(args[0])
        if text.startswith("INSERT INTO material_rolls"):
            return self._insert_roll(args)
        if "FROM material_rolls WHERE id=" in text:
            return self._roll_by_id(args[0], "FOR UPDATE" in text)
        if text.startswith("UPDATE material_rolls SET computed_amount"):
            return self._update_basis(args)
        if text.startswith("UPDATE material_rolls SET vouchered"):
            return self._mark_vouchered(args)
        if text.startswith("INSERT INTO roll_samples"):
            return self._upsert_sample(args)
        if "FROM roll_samples WHERE roll_id=" in text:
            return self._samples_for(args[0])
        if "coalesce(max(seq)" in text:
            return Row({"next_seq": 1 + max((e["seq"] for e in self.events if e["roll_id"] == args[0]), default=0)})
        if "FROM roll_ledger_events WHERE roll_id=" in text and "idempotency_key=" in text:
            return self._find_idempotent(args)
        if text.startswith("INSERT INTO roll_ledger_events"):
            return self._add_event(args)
        if "FROM roll_ledger_events WHERE roll_id=" in text:
            return [Row(dict(e)) for e in self._events_for(args[0])]
        if text.startswith("INSERT INTO payment_vouchers"):
            return self._create_voucher(args)
        if "FROM payment_vouchers WHERE ledger_event_id=" in text:
            return self._voucher_by_event(args[0])
        if "FROM payment_vouchers WHERE roll_id=" in text and "LIMIT 1" in text:
            return self._first_voucher(args[0])
        if "FROM payment_vouchers WHERE roll_id=" in text:
            return self._vouchers_for(args[0])
        if text.startswith("UPDATE suppliers SET credit_balance"):
            supplier = self.suppliers[args[1]]
            supplier["credit_balance"] = Decimal(str(args[0]))
            return None
        if text.startswith("INSERT INTO audit_events"):
            self.audit.append({"actor_id": args[0], "action": args[1], "resource": args[2], "details": self._plain(args[3])})
            return None
        if "FROM material_rolls ORDER BY" in text:
            limit, offset = args
            rows = sorted(self.rolls.values(), key=lambda r: (r["created_at"], r["id"]), reverse=True)
            return [Row(self._public_roll(r)) for r in rows[offset:offset + limit]]
        if "FROM material_rolls WHERE supplier_id=" in text:
            return [Row(self._public_roll(r)) for r in self.rolls.values() if r["supplier_id"] == args[0]]
        raise AssertionError(f"Unhandled SQL: {text}")

    # -- domain tables -----------------------------------------------------
    def add_approved_run(self, run_id, records, dataset_sha="a" * 64):
        self.runs[run_id] = {
            "id": run_id,
            "state": "succeeded",
            "report": {"dataset_sha256": dataset_sha,
                       "artifact": {"columns": list(records[0]), "records": records}},
        }
        self._approved_runs = getattr(self, "_approved_runs", set()) | {run_id}

    def _review(self, run_id):
        if run_id in getattr(self, "_approved_runs", set()):
            return Row({"run_id": run_id, "verdict": "approve", "note": "ok", "reviewer": "reviewer"})
        return None

    def _insert_supplier(self, args):
        sid, code, name, actor = args
        if code in {s["code"] for s in self.suppliers.values()}:
            return None
        row = Row({"id": sid, "code": code, "name": name, "credit_balance": Decimal("0"),
                   "created_by": actor, "created_at": self._now()})
        self.suppliers[sid] = row
        return Row(dict(row))

    def _supplier_by_code(self, code):
        for supplier in self.suppliers.values():
            if supplier["code"] == code:
                return Row(dict(supplier))
        return None

    def _supplier_by_id(self, sid, lock):
        return Row(dict(self.suppliers[sid])) if sid in self.suppliers else None

    def _insert_roll(self, args):
        (rid, roll_no, supplier_id, run_id, length, prices, amount, proportions, basis, actor) = args
        row = {
            "id": rid, "roll_no": roll_no, "supplier_id": supplier_id, "grading_run_id": run_id,
            "length_m": Decimal(str(length)), "unit_prices": self._plain(prices),
            "computed_amount": Decimal(str(amount)), "grade_proportions": self._plain(proportions),
            "original_amount": None, "first_voucher_id": None, "vouchered": False,
            "basis_sha256": basis, "created_by": actor, "created_at": self._now(),
        }
        self.rolls[rid] = row
        self.samples[rid] = {}
        return Row(self._public_roll(row))

    def _roll_by_no(self, roll_no):
        for roll in self.rolls.values():
            if roll["roll_no"] == roll_no:
                return Row(dict(roll))
        return None

    def _roll_by_id(self, rid, lock):
        return Row(dict(self.rolls[rid])) if rid in self.rolls else None

    @staticmethod
    def _public_roll(roll):
        return {key: roll[key] for key in (
            "id", "roll_no", "supplier_id", "grading_run_id", "length_m", "unit_prices",
            "computed_amount", "grade_proportions", "original_amount", "first_voucher_id",
            "vouchered", "basis_sha256", "created_at")}

    def _update_basis(self, args):
        amount, proportions, basis, rid = args
        roll = self.rolls[rid]
        roll["computed_amount"] = Decimal(str(amount))
        roll["grade_proportions"] = self._plain(proportions)
        roll["basis_sha256"] = basis
        return Row(dict(roll))

    def _mark_vouchered(self, args):
        original, voucher_id, rid = args
        roll = self.rolls[rid]
        if roll["vouchered"]:
            return None
        roll["vouchered"] = True
        roll["original_amount"] = Decimal(str(original))
        roll["first_voucher_id"] = voucher_id
        return Row({"id": rid})

    def _upsert_sample(self, args):
        rid, coupon, probability = args
        self.samples[rid][coupon] = {"coupon_id": coupon, "inclusion_probability": Decimal(str(probability)),
                                     "updated_at": self._now()}
        return None

    def _samples_for(self, rid):
        return [Row(dict(self.samples[rid][coupon])) for coupon in sorted(self.samples[rid])]

    def _find_idempotent(self, args):
        rid, event_type, key = args
        if key is None:
            return None
        for event in self.events:
            if event["roll_id"] == rid and event["event_type"] == event_type and event["idempotency_key"] == key:
                return Row(dict(event))
        return None

    def _add_event(self, args):
        rid, seq, event_type, amount, balance, key, payload, actor = args
        event = {"id": len(self.events) + 1, "roll_id": rid, "seq": seq, "event_type": event_type,
                 "amount": Decimal(str(amount)), "supplier_balance_after": Decimal(str(balance)),
                 "idempotency_key": key, "payload": self._plain(payload), "actor_id": actor,
                 "created_at": self._now()}
        self.events.append(event)
        return Row(dict(event))

    def _events_for(self, rid):
        return [dict(e) for e in self.events if e["roll_id"] == rid]

    def _create_voucher(self, args):
        (vid, voucher_no, rid, sid, event_id, cash, open_amount, credited, before, after, actor) = args
        voucher = {"id": vid, "voucher_no": voucher_no, "roll_id": rid, "supplier_id": sid,
                   "ledger_event_id": event_id, "cash_amount": Decimal(str(cash)),
                   "open_amount": Decimal(str(open_amount)), "credit_applied": Decimal(str(credited)),
                   "supplier_balance_before": Decimal(str(before)),
                   "supplier_balance_after": Decimal(str(after)),
                   "created_by": actor, "created_at": self._now()}
        self.vouchers[vid] = voucher
        return Row(dict(voucher))

    def _voucher_by_event(self, event_id):
        for voucher in self.vouchers.values():
            if voucher["ledger_event_id"] == event_id:
                return Row(dict(voucher))
        return None

    def _first_voucher(self, rid):
        matches = [v for v in self.vouchers.values() if v["roll_id"] == rid]
        return Row(dict(matches[0])) if matches else None

    def _vouchers_for(self, rid):
        return [Row(dict(v)) for v in self.vouchers.values() if v["roll_id"] == rid]

    def _now(self):
        return len(self.events) + len(self.audit)


def install(monkeypatch, db):
    fake = FakePool(db)
    monkeypatch.setattr("src.services.settlement.pool", fake)
    return fake
