"""Pure-logic tests for IPW grade weighting, amount and difference routing."""
from decimal import Decimal

import pytest

from src.domain import settlement as s


def record(coupon, first, first_m, second, second_m):
    return {
        "id": coupon,
        "texture_grade": first,
        "alternate_grade": second,
        "grade_membership": first_m,
        "alternate_membership": second_m,
    }


# Coupon C3 carries (g1=0.7, g2=0.2, g3=0.1) to exercise the residual reconstruction.
INDEX = {
    "C1": record("C1", 1, 0.80, 2, 0.15),
    "C2": record("C2", 2, 0.60, 1, 0.30),
    "C3": record("C3", 1, 0.70, 2, 0.20),
}
SAMPLES = [
    {"coupon_id": "C1", "inclusion_probability": Decimal("0.5")},  # weight 2
    {"coupon_id": "C2", "inclusion_probability": Decimal("0.25")},  # weight 4
    {"coupon_id": "C3", "inclusion_probability": Decimal("0.5")},  # weight 2
]
PRICES = {"grade_1": Decimal("10"), "grade_2": Decimal("8"), "grade_3": Decimal("5")}


def test_membership_vector_reconstructs_residual_grade():
    assert s.membership_vector(INDEX["C3"]) == pytest.approx([0.7, 0.2, 0.1])
    assert sum(s.membership_vector(INDEX["C1"])) == pytest.approx(1.0)


def test_probability_out_of_range_rejected():
    bad = [{"coupon_id": "C1", "inclusion_probability": Decimal("1.2")}]
    with pytest.raises(ValueError):
        s.grade_proportions(bad, INDEX)
    zero = [{"coupon_id": "C1", "inclusion_probability": Decimal("0")}]
    with pytest.raises(ValueError):
        s.grade_proportions(zero, INDEX)


def test_duplicate_and_unknown_coupon_rejected():
    dup = [SAMPLES[0], SAMPLES[0]]
    with pytest.raises(ValueError):
        s.grade_proportions(dup, INDEX)
    unknown = [{"coupon_id": "GHOST", "inclusion_probability": Decimal("0.5")}]
    with pytest.raises(ValueError):
        s.grade_proportions(unknown, INDEX)


def test_ipw_proportions_match_hand_calculation():
    # Reconstructed vectors incl. residual grade; weighted denominator = 8:
    # g1 = 4.20, g2 = 3.15, g3 = 0.65 -> shares 0.525 / 0.39375 / 0.08125.
    proportions = s.grade_proportions(SAMPLES, INDEX)
    assert proportions == [Decimal("0.52"), Decimal("0.39"), Decimal("0.09")]
    assert sum(proportions) == Decimal("1.00")


def test_equal_probabilities_reduce_to_plain_membership_average():
    equal = [
        {"coupon_id": "C1", "inclusion_probability": Decimal("0.5")},
        {"coupon_id": "C2", "inclusion_probability": Decimal("0.5")},
    ]
    proportions = s.grade_proportions(equal, INDEX)
    # g1: (0.80 + 0.30)/2 = 0.55, g2: (0.15 + 0.60)/2 = 0.375, g3: (0.05 + 0.10)/2 = 0.075
    assert sum(proportions) == Decimal("1.00")
    assert proportions[0] == Decimal("0.55")


def test_lower_inclusion_probability_gives_coupon_more_weight():
    sparse = [
        {"coupon_id": "C1", "inclusion_probability": Decimal("0.9")},
        {"coupon_id": "C2", "inclusion_probability": Decimal("0.1")},
    ]
    proportions = s.grade_proportions(sparse, INDEX)
    # C2 (a grade-2 coupon) is heavily up-weighted, raising the grade-2 share.
    baseline = s.grade_proportions(
        [
            {"coupon_id": "C1", "inclusion_probability": Decimal("0.5")},
            {"coupon_id": "C2", "inclusion_probability": Decimal("0.5")},
        ],
        INDEX,
    )
    assert proportions[1] > baseline[1]


def test_roll_amount_uses_length_and_weighted_shares():
    proportions = s.grade_proportions(SAMPLES, INDEX)
    # per unit = .52*10 + .39*8 + .09*5 = 8.77 ; length 100 -> 877.00
    assert s.roll_amount(Decimal("100"), proportions, PRICES) == Decimal("877.00")


def test_settle_roll_bundles_shares_and_amount():
    result = s.settle_roll(Decimal("100"), SAMPLES, INDEX, PRICES)
    assert result["grade_proportions"] == {
        "grade_1": Decimal("0.52"), "grade_2": Decimal("0.39"), "grade_3": Decimal("0.09"),
    }
    assert result["amount"] == Decimal("877.00")


def test_prices_must_cover_every_grade_and_be_non_negative():
    with pytest.raises(ValueError):
        s.validate_prices({"grade_1": Decimal("1")})
    with pytest.raises(ValueError):
        s.validate_prices({**PRICES, "grade_2": Decimal("-1")})


def test_correction_delta_is_signed_current_minus_previous():
    assert s.correction_delta(Decimal("100.00"), Decimal("90.00")) == Decimal("-10.00")
    assert s.correction_delta(Decimal("100.00"), Decimal("115.50")) == Decimal("15.50")


def test_correction_before_voucher_reprices_without_touching_balance():
    # Unpaid roll: a lower recomputed amount leaves the supplier balance at zero.
    assert s.corrected_balance(Decimal("0"), Decimal("-10"), already_vouchered=False) == Decimal("0")
    assert s.corrected_balance(Decimal("5"), Decimal("20"), already_vouchered=False) == Decimal("5")


def test_correction_after_voucher_routes_overpayment_to_balance():
    # Voucher paid 100, recompute says 90 -> delta -10 -> overpayment credit grows to 10.
    assert s.corrected_balance(Decimal("0"), Decimal("-10"), already_vouchered=True) == Decimal("10")
    # Recompute says 115 -> delta +15 -> underpayment of 5 after consuming the 10 credit.
    assert s.corrected_balance(Decimal("10"), Decimal("15"), already_vouchered=True) == Decimal("-5")


def test_payment_split_plain_when_balance_zero():
    split = s.payment_split(Decimal("928.00"), Decimal("0"))
    assert split["cash"] == Decimal("928.00")
    assert split["credited"] == Decimal("0.00")
    assert split["balance_after"] == Decimal("0.00")


def test_payment_split_nets_overpayment_credit_against_current_roll():
    # 30 overpayment credit held back from a previous roll reduces cash to 898.
    split = s.payment_split(Decimal("928.00"), Decimal("30.00"))
    assert split["credited"] == Decimal("30.00")
    assert split["cash"] == Decimal("898.00")
    assert split["balance_after"] == Decimal("0.00")


def test_excess_credit_keeps_carrying_forward_when_roll_is_smaller():
    # Credit 100 exceeds the 40 open amount: cash is zero and 60 keeps carrying.
    split = s.payment_split(Decimal("40.00"), Decimal("100.00"))
    assert split["cash"] == Decimal("0.00")
    assert split["credited"] == Decimal("40.00")
    assert split["balance_after"] == Decimal("60.00")


def test_underpayment_is_topped_up_and_debt_cleared_in_next_payment():
    # A prior 25 underpayment is added to this roll's cash and then cleared.
    split = s.payment_split(Decimal("100.00"), Decimal("-25.00"))
    assert split["cash"] == Decimal("125.00")
    assert split["credited"] == Decimal("-25.00")
    assert split["balance_after"] == Decimal("0.00")


def test_end_to_end_overpayment_carries_across_two_rolls():
    # Roll A paid 100, later corrected down to 90 -> 10 overpayment credit.
    balance = s.corrected_balance(Decimal("0"), Decimal("-10"), already_vouchered=True)
    assert balance == Decimal("10")
    # Roll B open amount 250: the 10 credit nets first, cash is 240 and nothing remains.
    split = s.payment_split(Decimal("250.00"), balance)
    assert split["cash"] == Decimal("240.00")
    assert split["balance_after"] == Decimal("0.00")


def test_money_rounds_half_up_to_cents():
    assert s.money("2.345") == Decimal("2.35")
    assert s.money("2.344") == Decimal("2.34")
