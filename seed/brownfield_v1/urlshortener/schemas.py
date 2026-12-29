from __future__ import annotations

from pydantic import BaseModel


class LinkCreate(BaseModel):
    url: str
    custom_alias: str | None = None


class LinkOut(BaseModel):
    slug: str
    target_url: str
