from collections import OrderedDict
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock
from time import monotonic

from fastapi import HTTPException, Request
from app.core.config import Settings
from app.core.rate_limit import client_key_for_request, rate_limit_key_allowed


_cooldowns: OrderedDict[str, float] = OrderedDict()
_lock = Lock()


def _limited() -> HTTPException:
    return HTTPException(429, "请求过于频繁，请稍后重试", headers={"Retry-After": "60"})


@contextmanager
def login_attempt(settings: Settings, request: Request, identifier: str):
    if not settings.rate_limit_enabled:
        yield
        return
    # A failed password must never lock out unrelated accounts on a shared IP.
    pair = client_key_for_request(settings, request) + ":" + identifier.strip().casefold()
    key = "login-failure:" + sha256(pair.encode()).hexdigest()
    with _lock:
        now = monotonic()
        while _cooldowns and next(iter(_cooldowns.values())) <= now:
            _cooldowns.popitem(last=False)
        if key in _cooldowns:
            raise _limited()
    try:
        yield
    except HTTPException as exc:
        if exc.status_code == 401 and not rate_limit_key_allowed(settings, key, limit=7, window_seconds=60):
            with _lock:
                _cooldowns[key] = monotonic() + 60
                _cooldowns.move_to_end(key)
                if len(_cooldowns) > 4096:
                    _cooldowns.popitem(last=False)
            raise _limited() from exc
        raise


def asset_budget(settings: Settings, group: str, identity: str, limit: int) -> None:
    if settings.rate_limit_enabled:
        key = group + ":" + sha256(identity.encode()).hexdigest()
        if not rate_limit_key_allowed(settings, key, limit=limit, window_seconds=60):
            raise _limited()
