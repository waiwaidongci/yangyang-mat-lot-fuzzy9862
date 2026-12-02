from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.settlement import (
    PaymentInput,
    RollInput,
    RollItem,
    SampleBasisInput,
    SupplierInput,
    SupplierItem,
)
from src.services import settlement


router = APIRouter(prefix="/roll-settlements", tags=["Roll material settlement"])


def _quota(user, bucket, limit):
    if not write_allowed(f"{bucket}:{user['id']}", limit):
        raise Problem(429, "settlement_limited", "Settlement write quota reached.")


@router.post("/suppliers", response_model=SupplierItem, status_code=201)
def create_supplier(data: SupplierInput, user=Depends(require(Role.FINANCE))):
    _quota(user, "supplier", 20)
    return settlement.create_supplier(data, user["id"])


@router.get("/suppliers/{code}", response_model=None)
def supplier_detail(code: str, _user=Depends(current_user)):
    return settlement.supplier_detail(code)


@router.post("/rolls", response_model=RollItem, status_code=201)
def create_roll(data: RollInput, user=Depends(require(Role.FINANCE))):
    _quota(user, "roll", 20)
    return settlement.create_roll(data, user["id"])


@router.get("/rolls", response_model=list[RollItem])
def list_rolls(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return settlement.list_rolls(limit, offset)


@router.get("/rolls/{roll_no}", response_model=None)
def readback(roll_no: str, _user=Depends(current_user)):
    # Reads back the original voucher, the current amount payable and where the difference went.
    return settlement.readback(roll_no)


@router.put("/rolls/{roll_no}/samples", response_model=None)
def correct_basis(
    roll_no: str,
    data: SampleBasisInput,
    user=Depends(require(Role.FINANCE)),
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
):
    _quota(user, "correction", 30)
    body, _replayed = settlement.correct_basis(roll_no, data, key, user["id"])
    return body


@router.post("/rolls/{roll_no}/payments", response_model=None, status_code=201)
def pay(
    roll_no: str,
    data: PaymentInput,
    user=Depends(require(Role.FINANCE)) ,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
):
    if key is None:
        raise Problem(422, "idempotency_key_required",
                      "Payments require an Idempotency-Key so retries cannot double-charge.")
    _quota(user, "payment", 30)
    body, _replayed = settlement.pay(roll_no, data, key, user["id"])
    return body
