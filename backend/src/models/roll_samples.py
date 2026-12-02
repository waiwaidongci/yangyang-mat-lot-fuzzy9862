from decimal import Decimal


def for_roll(conn, roll_id):
    rows = conn.execute(
        "SELECT coupon_id, inclusion_probability FROM roll_samples WHERE roll_id=%s ORDER BY coupon_id",
        (roll_id,),
    ).fetchall()
    return [
        {"coupon_id": row["coupon_id"], "inclusion_probability": Decimal(row["inclusion_probability"])}
        for row in rows
    ]


def upsert_many(conn, roll_id, samples):
    for sample in samples:
        conn.execute(
            """INSERT INTO roll_samples(roll_id,coupon_id,inclusion_probability) VALUES (%s,%s,%s)
            ON CONFLICT (roll_id,coupon_id) DO UPDATE
            SET inclusion_probability=EXCLUDED.inclusion_probability, updated_at=now()""",
            (roll_id, sample["coupon_id"], Decimal(str(sample["inclusion_probability"]))),
        )
