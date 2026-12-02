"""Design mocks at ``luna.com.ai/mock`` (Luna Local).

Plain HTML pages Roy clicks through before anything is built. They live in
``cloud/mock/`` and ship in the image (``COPY cloud/``). Nothing here reads
user data; the pages are static and marked noindex.

- ``GET /mock``: 308 to ``/mock/``, so the pages' relative links resolve.
- ``GET /mock/``: the index of mocks.
- ``GET /mock/<file>``: one file of that folder, by a plain file name.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

router = APIRouter()

MOCK_DIR = Path(__file__).resolve().parent.parent / "mock"

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(?:html|css|js|svg|png)$")
MEDIA = {
    "html": "text/html; charset=utf-8", "css": "text/css; charset=utf-8",
    "js": "text/javascript; charset=utf-8", "svg": "image/svg+xml", "png": "image/png",
}
HEADERS = {"cache-control": "no-cache", "x-robots-tag": "noindex, nofollow"}


def is_safe_name(name: str) -> bool:
    return bool(SAFE_NAME.match(name))


def _file(name: str) -> FileResponse:
    if not is_safe_name(name) or not (MOCK_DIR / name).is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(MOCK_DIR / name, media_type=MEDIA[name.rsplit(".", 1)[1]], headers=HEADERS)


@router.get("/mock", include_in_schema=False)
async def mock_root():
    return RedirectResponse("/mock/", status_code=308)


@router.get("/mock/", include_in_schema=False)
async def mock_index():
    return _file("index.html")


@router.get("/mock/{name}", include_in_schema=False)
async def mock_file(name: str):
    return _file(name)
