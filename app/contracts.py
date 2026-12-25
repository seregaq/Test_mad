"""Contract shared by the two store intake paths."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class Hook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    merchant_payment_id: UUID
    provider_payment_id: UUID
    version: int = Field(strict=True, ge=1, le=2**63 - 1)
    amount_cents: int = Field(strict=True, gt=0, le=2**63 - 1)
    currency: str = Field(min_length=3, max_length=3)
    status: Literal["created", "pending", "succeeded", "declined", "cancelled"]
    updated_at: AwareDatetime
    paid_at: AwareDatetime | None = None
