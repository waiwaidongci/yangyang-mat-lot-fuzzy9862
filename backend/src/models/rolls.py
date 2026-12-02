from decimal import Decimal
from uuid import uuid4

from psycopg.types.json import Jsonb


def _jsonable(value):
    # jsonb has no decimal type; these values are cent-quantised, so float is exact enough.
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _json(value):
    return Jsonb(_jsonable(value))


ROLL_COLUMNS = (
    "id, roll_no, supplier_id, grading_run_id, length_m, unit_prices, computed_amount, "
    "grade_proportions, original_amount, first_voucher_id, vouchered, basis_sha256, created_at"
)


def insert(conn, roll_no, supplier_id, grading_run_id, length_m, unit_prices, settlement, basis_sha256, actor_id):
    return conn.execute(
        f"""INSERT INTO material_rolls(id,roll_no,supplier_id,grading_run_id,length_m,unit_prices,
        computed_amount,grade_proportions,basis_sha256,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {ROLL_COLUMNS}""",
        (uuid4(), roll_no, supplier_id, grading_run_id, length_m, _json(unit_prices),
         settlement["amount"], _json(settlement["grade_proportions"]), basis_sha256, actor_id),
    ).fetchone()


def by_roll_no(conn, roll_no):
    return conn.execute(f"SELECT * FROM material_rolls WHERE roll_no=%s", (roll_no,)).fetchone()


def retrieve(conn, roll_id, lock=False):
    statement = f"SELECT * FROM material_rolls WHERE id=%s FOR UPDATE" if lock \
        else f"SELECT {ROLL_COLUMNS} FROM material_rolls WHERE id=%s"
    return conn.execute(statement, (roll_id,)).fetchone()


def latest(conn, limit, offset):
    return conn.execute(
        f"SELECT {ROLL_COLUMNS} FROM material_rolls ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def list_for_supplier(conn, supplier_id):
    return conn.execute(
        f"SELECT {ROLL_COLUMNS} FROM material_rolls WHERE supplier_id=%s ORDER BY created_at, id",
        (supplier_id,),
    ).fetchall()


def update_basis(conn, roll_id, computed_amount, grade_proportions, basis_sha256):
    return conn.execute(
        """UPDATE material_rolls SET computed_amount=%s, grade_proportions=%s, basis_sha256=%s
        WHERE id=%s RETURNING *""",
        (computed_amount, _json(grade_proportions), basis_sha256, roll_id),
    ).fetchone()


def mark_vouchered(conn, roll_id, voucher_id, original_amount):
    return conn.execute(
        """UPDATE material_rolls SET vouchered=true, original_amount=%s, first_voucher_id=%s
        WHERE id=%s AND vouchered=false RETURNING id""",
        (original_amount, voucher_id, roll_id),
    ).fetchone()
