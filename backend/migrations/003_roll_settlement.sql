-- Roll material payment settlement, downstream of the approved fuzzy grading.
-- All monetary columns store whole-currency units at two decimal places.

ALTER TABLE users DROP CONSTRAINT users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check
    CHECK (role IN ('analyst','reviewer','reader','finance'));

CREATE TABLE suppliers (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE CHECK (char_length(code) BETWEEN 2 AND 48 AND code ~ '^[A-Za-z0-9._-]+$'),
    name text NOT NULL CHECK (char_length(name) BETWEEN 2 AND 160),
    -- Signed running balance: >0 overpayment held for netting, <0 underpayment to top up.
    credit_balance numeric(14,2) NOT NULL DEFAULT 0 CHECK (credit_balance = round(credit_balance, 2)),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE material_rolls (
    id uuid PRIMARY KEY,
    roll_no text NOT NULL UNIQUE CHECK (char_length(roll_no) BETWEEN 2 AND 48 AND roll_no ~ '^[A-Za-z0-9._-]+$'),
    supplier_id uuid NOT NULL REFERENCES suppliers(id),
    grading_run_id uuid NOT NULL REFERENCES runs(id),
    length_m numeric(12,3) NOT NULL CHECK (length_m > 0),
    unit_prices jsonb NOT NULL CHECK (jsonb_typeof(unit_prices) = 'object'),
    -- Amount currently payable, recomputed whenever the sampling basis changes.
    computed_amount numeric(14,2) NOT NULL CHECK (computed_amount >= 0),
    grade_proportions jsonb NOT NULL CHECK (jsonb_typeof(grade_proportions) = 'object'),
    -- The amount locked on the first payment voucher; NULL until the roll is vouchered.
    original_amount numeric(14,2),
    first_voucher_id uuid,
    vouchered boolean NOT NULL DEFAULT false,
    basis_sha256 char(64) NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE roll_samples (
    roll_id uuid NOT NULL REFERENCES material_rolls(id) ON DELETE CASCADE,
    coupon_id text NOT NULL CHECK (char_length(coupon_id) BETWEEN 1 AND 48),
    inclusion_probability numeric(10,6) NOT NULL CHECK (inclusion_probability > 0 AND inclusion_probability <= 1),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (roll_id, coupon_id)
);

CREATE TABLE roll_ledger_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    roll_id uuid NOT NULL REFERENCES material_rolls(id),
    -- Per-roll ordering: corrections and payments are applied in posting order.
    seq integer NOT NULL,
    event_type text NOT NULL CHECK (event_type IN ('price','payment','correction')),
    amount numeric(14,2) NOT NULL,
    supplier_balance_after numeric(14,2) NOT NULL,
    idempotency_key text,
    payload jsonb NOT NULL,
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (roll_id, seq),
    UNIQUE (roll_id, event_type, idempotency_key)
);

CREATE TABLE payment_vouchers (
    id uuid PRIMARY KEY,
    voucher_no text NOT NULL UNIQUE,
    roll_id uuid NOT NULL REFERENCES material_rolls(id),
    supplier_id uuid NOT NULL REFERENCES suppliers(id),
    ledger_event_id bigint NOT NULL REFERENCES roll_ledger_events(id),
    -- Cash actually moved; the credit portion is recorded on the ledger event.
    cash_amount numeric(14,2) NOT NULL CHECK (cash_amount >= 0),
    open_amount numeric(14,2) NOT NULL,
    credit_applied numeric(14,2) NOT NULL DEFAULT 0,
    supplier_balance_before numeric(14,2) NOT NULL,
    supplier_balance_after numeric(14,2) NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE material_rolls ADD CONSTRAINT material_rolls_first_voucher_fkey
    FOREIGN KEY (first_voucher_id) REFERENCES payment_vouchers(id);

CREATE INDEX material_rolls_supplier ON material_rolls (supplier_id, created_at DESC);
CREATE INDEX roll_ledger_roll ON roll_ledger_events (roll_id, seq);
CREATE INDEX payment_vouchers_roll ON payment_vouchers (roll_id, created_at);
