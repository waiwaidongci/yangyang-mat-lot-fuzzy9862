from uuid import uuid4


def insert(conn, code, name, actor_id):
    return conn.execute(
        "INSERT INTO suppliers(id,code,name,created_by) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT(code) DO NOTHING RETURNING *",
        (uuid4(), code, name, actor_id),
    ).fetchone()


def by_code(conn, code):
    return conn.execute("SELECT * FROM suppliers WHERE code=%s", (code,)).fetchone()


def retrieve(conn, supplier_id, lock=False):
    statement = "SELECT * FROM suppliers WHERE id=%s FOR UPDATE" if lock else "SELECT * FROM suppliers WHERE id=%s"
    return conn.execute(statement, (supplier_id,)).fetchone()


def latest(conn, limit, offset):
    return conn.execute(
        "SELECT * FROM suppliers ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
