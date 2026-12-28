from datetime import date
from typing import Annotated

from pydantic import BaseModel, Field, PositiveInt, StrictInt


class SessionCreate(BaseModel):
    session_date: date
    activity_code_id: int
    employee_id: int
    proposal_id: PositiveInt
    proposal_participant_ids: list[Annotated[StrictInt, Field(gt=0)]] = Field(min_length=1)
    hours: float | None = None


class SessionOut(BaseModel):
    session_id: int
    residential_id: int | None = None
    control_number: str | None = None
    session_date: date
    activity_code_id: int
    employee_id: int
    proposal_id: int | None
    hours: float | None

    class Config:
        from_attributes = True
