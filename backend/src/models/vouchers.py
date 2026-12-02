from decimal import Decimal
from uuid import uuid4


def create(conn, roll_id, supplier_id, ledger_event_id, split, actor_id, voucher_no):
    return conn.execute(
        """INSERT INTO payment_vouchers(id,voucher_no,roll_id,supplier_id,ledger_event_id,cash_amount,
        open_amount,credit_applied,supplier_balance_before,supplier_balance_after,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (uuid4(), voucher_no, roll_id, supplier_id, ledger_event_id,
         Decimal(str(split["cash"])), Decimal(str(split["open_amount"])),
         Decimal(str(split["credited"])), Decimal(str(split["balance_before"])),
         Decimal(str(split["balance_after"])), actor_id),
    ).fetchone()


def by_ledger_event(conn, ledger_event_id):
    return conn.execute(
        "SELECT * FROM payment_vouchers WHERE ledger_event_id=%s", (ledger_event_id,),
    ).fetchone()


def first_for_roll(conn, roll_id):
    return conn.execute(
        "SELECT * FROM payment_vouchers WHERE roll_id=%s ORDER BY created_at, id LIMIT 1", (roll_id,),
    ).fetchone()


def all_for_roll(conn, roll_id):
    return conn.execute(
        "SELECT * FROM payment_vouchers WHERE roll_id=%s ORDER BY created_at, id", (roll_id,),
    ).fetchall()
