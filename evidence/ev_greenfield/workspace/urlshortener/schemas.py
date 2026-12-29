from __future__ import annotations

from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

SLUG_PATTERN = r"^[A-Za-z0-9_-]{3,32}$"


class CreateLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(..., description="Absolute http(s) destination URL")
    custom_alias: str | None = Field(default=None, pattern=SLUG_PATTERN)
    expires_in_seconds: int | None = Field(default=None, ge=1, le=31_536_000)

    @field_validator("url")
    @classmethod
    def check_length(cls, v: HttpUrl) -> HttpUrl:
        if len(str(v)) > 2048:
            raise ValueError("URL exceeds 2048 characters")
        return v


class LinkResponse(BaseModel):
    slug: str
    target_url: str
    created_at: str
    expires_at: str | None = None
    clicks: int = 0


class StatsResponse(BaseModel):
    slug: str
    target_url: str
    created_at: str
    expires_at: str | None
    clicks: int
    last_click_at: str | None
    total_click_events: int
    top_referers: list[dict[str, object]]
    recent_clicks: list[dict[str, object]]


class HealthResponse(BaseModel):
    status: str
    db: str
    ts: str
