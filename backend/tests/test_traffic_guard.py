from fastapi import HTTPException, Request
import pytest
from app.core.config import Settings
from app.core.traffic_guard import login_attempt, asset_budget
from app.core.preview_cache import read_preview


def test_campus():
    settings = Settings(rate_limit_backend="local", rate_limit_enabled=True)
    request = Request({"type": "http", "client": ("192.0.2.5", 1234), "headers": []})
    for n in range(8):
        with pytest.raises(HTTPException) as exc:
            with login_attempt(settings, request, "sample1"):
                raise HTTPException(401)
        assert exc.value.status_code == (401 if n < 7 else 429)
    with pytest.raises(HTTPException) as exc:
        with login_attempt(settings, request, " SAMPLE1 "):
            pytest.fail("no further login while cooling down")
    assert exc.value.status_code == 429
    for n in range(100):
        with login_attempt(settings, request, f"student-{n}"):
            asset_budget(settings, "test", str(n), 1)
    with pytest.raises(HTTPException) as exc:
        asset_budget(settings, "test", "1", 1)
    assert exc.value.status_code == 429


def test_preview_bytes():
    class Store:
        reads = 0
        def read_bytes(self, key, *, max_size_bytes):
            self.reads += 1
            return key.encode()
    store = Store()
    for key in ("page-a", "page-a", "page-b"):
        assert read_preview(store, key, 120) == key.encode()
    assert store.reads == 2
