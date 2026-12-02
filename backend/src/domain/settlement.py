"""Roll material payment settlement.

The approved fuzzy grading run hands off, for every sampled coupon, an ordered
grade and a membership.  A roll is only partially sampled, so each coupon is
weighted by the inverse of its sampling inclusion probability (a Horvitz-Thompson
style estimator) before the grade memberships are folded into whole-roll grade
proportions.  The proportions and per-grade unit prices then determine the
amount payable for the roll.

Money is handled with explicit cent precision.  A supplier carries a single
signed running balance (``credit_balance``), interpreted as the adjustment to
the next cash payment:

* ``> 0``  overpayment held back: it is deducted from the next roll's cash
  (any unused portion keeps carrying forward);
* ``< 0``  underpayment to top up: its absolute value is added to the next
  roll's cash and the debt is cleared in that payment;
* corrections after the first voucher never touch the original voucher; the
  difference is routed to this balance and carried to the next roll.

These functions are deliberately free of I/O so the weighting and the
difference-destination rules can be exercised without a database.
"""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from src.enums import Grade

CENT = Decimal("0.01")
GRADE_COUNT = len(Grade)


def money(value) -> Decimal:
    """Round a value to whole cents using commercial (half-up) rounding."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def membership_vector(record) -> list[float]:
    """Reconstruct the full grade membership vector from a published record.

    The artifact stores only the two strongest memberships; the residual sits
    on the remaining grade.  Coupons in a three-grade workflow therefore keep
    every grade represented even when one membership is tiny.
    """
    vector = [0.0] * GRADE_COUNT
    first = int(record["texture_grade"]) - 1
    second = int(record["alternate_grade"]) - 1
    if first == second or not (0 <= first < GRADE_COUNT and 0 <= second < GRADE_COUNT):
        raise ValueError("Published grade labels must reference distinct, in-range grades.")
    vector[first] = float(record["grade_membership"])
    vector[second] = float(record["alternate_membership"])
    residual = 1.0 - vector[first] - vector[second]
    remaining = [index for index in range(GRADE_COUNT) if index not in (first, second)]
    if len(remaining) != 1 or residual < -1e-9:
        raise ValueError("Published memberships do not sum to a valid grade vector.")
    vector[remaining[0]] = max(residual, 0.0)
    return vector


@dataclass(frozen=True)
class WeightedSample:
    coupon_id: str
    inclusion_probability: Decimal
    weight: Decimal
    memberships: tuple[Decimal, ...]


def weighted_samples(samples, membership_by_coupon):
    """Validate samples and attach 1/pi weights and grade membership vectors."""
    result = []
    seen = set()
    for sample in samples:
        coupon_id = sample["coupon_id"]
        if coupon_id in seen:
            raise ValueError(f"Coupon {coupon_id} is listed more than once for the roll.")
        seen.add(coupon_id)
        probability = Decimal(str(sample["inclusion_probability"]))
        if not (Decimal("0") < probability <= Decimal("1")):
            raise ValueError(f"Inclusion probability for {coupon_id} must lie within (0, 1].")
        record = membership_by_coupon.get(coupon_id)
        if record is None:
            raise ValueError(f"Coupon {coupon_id} is absent from the approved grading handoff.")
        vector = membership_vector(record)
        result.append(
            WeightedSample(
                coupon_id=coupon_id,
                inclusion_probability=probability,
                weight=Decimal(1) / probability,
                memberships=tuple(Decimal(str(value)) for value in vector),
            )
        )
    if not result:
        raise ValueError("A roll needs at least one sampled coupon before it can be settled.")
    return result


def grade_proportions(samples, membership_by_coupon):
    """Inverse-probability-weighted memberships normalised to whole-roll shares.

    Each coupon contributes ``membership_g / pi`` towards grade ``g``.  The
    grade totals are divided by the same weighted denominator so the returned
    proportions sum to one regardless of how much of the roll was sampled.
    """
    weighted = weighted_samples(samples, membership_by_coupon)
    grade_totals = [Decimal(0)] * GRADE_COUNT
    denominator = Decimal(0)
    for item in weighted:
        denominator += item.weight
        for grade in range(GRADE_COUNT):
            grade_totals[grade] += item.weight * item.memberships[grade]
    if denominator <= 0:
        raise ValueError("Weighted sample mass must be positive.")
    proportions = [(grade_totals[grade] / denominator).quantize(CENT) for grade in range(GRADE_COUNT)]
    # Absorb the rounding remainder on the dominant grade so shares still sum to 1.
    proportions[max(range(GRADE_COUNT), key=lambda grade: grade_totals[grade])] += money(
        Decimal(1) - sum(proportions)
    )
    return proportions


def validate_prices(unit_prices):
    """Return cent-rounded, fully-specified per-grade unit prices."""
    prices = {}
    for grade in Grade:
        if grade.value not in unit_prices:
            raise ValueError(f"Unit price for grade {grade.value} is required.")
        price = money(unit_prices[grade.value])
        if price < 0:
            raise ValueError(f"Unit price for grade {grade.value} cannot be negative.")
        prices[grade.value] = price
    return prices


def roll_amount(length_m, proportions, unit_prices):
    """Amount payable = roll length x sum(grade share x grade unit price)."""
    length = Decimal(str(length_m))
    if length <= 0:
        raise ValueError("Roll length must be positive.")
    if len(proportions) != GRADE_COUNT or money(sum(proportions)) != Decimal("1.00"):
        raise ValueError("Grade proportions must cover every grade and sum to one.")
    prices = validate_prices(unit_prices)
    per_unit = sum(
        proportions[grade.number - 1] * prices[grade.value] for grade in Grade
    )
    return money(length * per_unit)


def settle_roll(length_m, samples, membership_by_coupon, unit_prices):
    """Whole-roll proportions plus the amount currently payable."""
    proportions = grade_proportions(samples, membership_by_coupon)
    amount = roll_amount(length_m, proportions, unit_prices)
    return {
        "grade_proportions": {grade.value: proportions[grade.number - 1] for grade in Grade},
        "amount": amount,
    }


def correction_delta(previous_amount, current_amount):
    """Signed change a correction introduces (current minus previous)."""
    return money(current_amount) - money(previous_amount)


def corrected_balance(credit_balance, delta, already_vouchered):
    """Route a correction difference.

    Before any voucher exists the roll itself is simply re-priced, so the
    supplier balance is untouched.  Once a voucher has been issued the original
    credential is preserved and the whole difference moves onto the balance:
    a higher recomputed amount reduces what we hold (underpayment), a lower
    one increases it (overpayment to net against the next roll).
    """
    balance = money(credit_balance)
    if already_vouchered:
        balance -= money(delta)
    return balance


def payment_split(open_amount, credit_balance):
    """Split a payment into credit netting and cash, without double counting.

    ``open_amount`` is the roll's currently payable amount for a roll that has
    not yet been vouchered.  A positive balance (prior overpayment) is deducted
    from the cash due, capped at the open amount; any unused credit carries
    forward.  A negative balance (prior underpayment) is added to the cash due
    and the debt is cleared in this same payment.
    """
    open_amount = money(open_amount)
    balance = money(credit_balance)
    credited = min(balance, open_amount)
    cash = money(open_amount - credited)
    remaining_balance = money(balance - credited)
    if cash < 0:
        raise ValueError("Payment split produced a negative cash amount.")
    return {
        "open_amount": open_amount,
        "balance_before": balance,
        "credited": credited,
        "cash": cash,
        "balance_after": remaining_balance,
    }
