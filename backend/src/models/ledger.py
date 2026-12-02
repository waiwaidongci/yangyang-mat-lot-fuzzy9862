from decimal import Decimal

from psycopg.types.json import Jsonb


def _jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _json(value):
    return Jsonb(_jsonable(value))


def next_seq(conn, roll_id):
    row = conn.execute(
        "SELECT coalesce(max(seq), 0) + 1 AS next_seq FROM roll_ledger_events WHERE roll_id=%s",
        (roll_id,),
    ).fetchone()
    return row["next_seq"]


def find_idempotent(conn, roll_id, event_type, key):
    if key is None:
        return None
    return conn.execute(
        "SELECT * FROM roll_ledger_events WHERE roll_id=%s AND event_type=%s AND idempotency_key=%s",
        (roll_id, event_type, key),
    ).fetchone()


def add(conn, roll_id, seq, event_type, amount, balance_after, key, payload, actor_id):
    return conn.execute(
        """INSERT INTO roll_ledger_events(roll_id,seq,event_type,amount,supplier_balance_after,
        idempotency_key,payload,actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (roll_id, seq, event_type, Decimal(str(amount)), Decimal(str(balance_after)),
         key, _json(payload), actor_id),
    ).fetchone()


def for_roll(conn, roll_id):
    return conn.execute(
        "SELECT * FROM roll_ledger_events WHERE roll_id=%s ORDER BY seq, id",
        (roll_id,),
    ).fetchall()
