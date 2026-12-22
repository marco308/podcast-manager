"""Which bucket a request's rate limit counts against."""

import pytest
from starlette.requests import Request

from app.rate_limit import _rate_limit_key


def _request(cookie: str | None = None, ip: str = "203.0.113.7") -> Request:
    headers = [(b"cookie", cookie.encode())] if cookie else []
    return Request({"type": "http", "headers": headers, "client": (ip, 1234)})


def test_each_session_has_its_own_bucket():
    first, second = _request("session_id=a"), _request("session_id=b")
    assert _rate_limit_key(first) == "session:a"
    assert _rate_limit_key(first) != _rate_limit_key(second)


def test_a_session_keeps_its_bucket_when_its_address_changes():
    assert _rate_limit_key(_request("session_id=a", "203.0.113.7")) == _rate_limit_key(
        _request("session_id=a", "198.51.100.2")
    )


@pytest.mark.parametrize("cookie", [None, "session_id=", "other=1"])
def test_no_session_falls_back_to_the_address(cookie):
    assert _rate_limit_key(_request(cookie)) == "ip:203.0.113.7"
