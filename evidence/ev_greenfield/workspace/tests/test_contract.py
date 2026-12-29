from __future__ import annotations

import json
from pathlib import Path
import pytest
from pydantic import ValidationError
from urlshortener.schemas import CreateLinkRequest


def test_request_schema_rejects_invalid_inputs():
    with pytest.raises(ValidationError):
        CreateLinkRequest(url="javascript:alert(1)")
    with pytest.raises(ValidationError):
        CreateLinkRequest(url="https://example.com", custom_alias="bad alias!")


def test_openapi_document_covers_required_endpoints():
    from urlshortener.app import app
    spec = app.openapi()
    for path in ("/health", "/links", "/stats/{slug}", "/metrics", "/{slug}"):
        assert path in spec["paths"]
    assert "post" in spec["paths"]["/links"]
