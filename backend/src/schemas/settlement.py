from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.enums import Grade


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class SupplierInput(StrictModel):
    code: str = Field(min_length=2, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=2, max_length=160)


class SupplierItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    code: str
    name: str
    credit_balance: Decimal
    created_at: datetime


class RollSampleInput(StrictModel):
    coupon_id: str = Field(min_length=1, max_length=48)
    inclusion_probability: Decimal = Field(gt=0, le=1)

    @field_validator("inclusion_probability")
    @classmethod
    def finite_probability(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("Inclusion probability must be finite.")
        return value


class RollInput(StrictModel):
    roll_no: str = Field(min_length=2, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    supplier_code: str = Field(min_length=2, max_length=48)
    grading_run_id: UUID
    length_m: Decimal = Field(gt=0)
    unit_prices: dict[str, Decimal] = Field(min_length=1)
    samples: list[RollSampleInput] = Field(min_length=1)

    @field_validator("unit_prices")
    @classmethod
    def complete_prices(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        missing = [grade.value for grade in Grade if grade.value not in value]
        if missing:
            raise ValueError(f"Missing unit price for: {', '.join(missing)}.")
        for key, price in value.items():
            if key not in [grade.value for grade in Grade]:
                raise ValueError(f"Unknown grade key: {key}.")
            if price < 0 or not price.is_finite():
                raise ValueError(f"Unit price for {key} must be a non-negative finite number.")
        return value


class SampleBasisInput(StrictModel):
    # Late sampling records arrive here; upserting a coupon with a new
    # inclusion_probability is the probability correction that triggers repricing.
    samples: list[RollSampleInput] = Field(min_length=1)


class PaymentInput(StrictModel):
    note: str = Field(default="", max_length=300)


class RollItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    roll_no: str
    supplier_id: UUID
    grading_run_id: UUID
    length_m: Decimal
    unit_prices: dict[str, Decimal]
    computed_amount: Decimal
    grade_proportions: dict[str, Decimal]
    original_amount: Decimal | None
    vouchered: bool
    basis_sha256: str
    created_at: datetime
