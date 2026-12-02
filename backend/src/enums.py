from enum import StrEnum


class Role(StrEnum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    READER = "reader"
    FINANCE = "finance"


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class Grade(StrEnum):
    FIRST = "grade_1"
    SECOND = "grade_2"
    THIRD = "grade_3"

    @property
    def number(self) -> int:
        return int(self.value.split("_")[1])


class LedgerEvent(StrEnum):
    PRICE = "price"
    PAYMENT = "payment"
    CORRECTION = "correction"
