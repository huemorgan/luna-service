"""Design mocks served at /mock/ (Luna Local)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from cloud.api import mock_routes as m
from cloud.api.auth_routes import RESERVED_SLUGS, _make_slug


@pytest.mark.parametrize("name", ["index.html", "models.html", "pane.js", "mock.css"])
def test_safe_names(name):
    assert m.is_safe_name(name)


@pytest.mark.parametrize("name", [
    "", ".env", "../main.py", "a/b.html", "x.py", "x.HTML", "%2e%2e.html", "a..html", "x.html/",
])
def test_unsafe_names(name):
    assert not m.is_safe_name(name)


def test_mock_is_not_an_account_slug():
    assert "mock" in RESERVED_SLUGS
    assert _make_slug("mock@example.com") == "mock-1"


@pytest.mark.asyncio
async def test_pages_are_public_and_noindex(anon_client):
    r = await anon_client.get("/mock", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/mock/"
    r = await anon_client.get("/mock/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "noindex" in r.headers["x-robots-tag"]
    assert "pane.js" in r.text
    for name, kind in (("models.html", "text/html"), ("pane.js", "javascript"), ("mock.css", "text/css")):
        r = await anon_client.get(f"/mock/{name}")
        assert r.status_code == 200 and kind in r.headers["content-type"], name


@pytest.mark.asyncio
async def test_nothing_else_is_served(anon_client):
    for path in ("/mock/nope.html", "/mock/mock_routes.py", "/mock/.env"):
        r = await anon_client.get(path)
        assert r.status_code == 404, path
    for name in ("../main.py", "../api/mock_routes.py", "..%2fmain.py"):
        with pytest.raises(HTTPException) as e:
            m._file(name)
        assert e.value.status_code == 404
