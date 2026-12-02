"""Luna for Mac downloads (plan 084), for signed-in users only.

The DMGs are in this repository, in ``cloud/downloads/mac/``, beside
``latest.json``, which names the newest one. They ship in the image
(``COPY cloud/``) and are served only here, never by the static UI.

- ``GET /api/downloads/mac``: the newest build (version, build, size, sha256,
  url) for the dashboard; 401 when signed out.
- ``GET /download/mac``: the newest DMG; signed out, a 302 to sign-in.
- ``GET /download/mac/latest.json``: public, for the Mac app's update notice
  (plan 084 section "Public version file"): only version, build and published_at.
- ``GET /download/mac/<file>``: one file of that folder, by a plain file name.
- ``GET /api/agent/local/downloads/mac`` and ``GET /api/agent/local/downloads/mac/<file>``:
  the same record (with ``app_version`` and ``runtime``) and the newest DMG for the Luna for
  Mac app itself, authenticated by the Mac's device token (luna-mac plan 027, the in-app
  update). Never public: no session and no token, no answer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from cloud.auth.deps import require_user
from cloud.db import session as db_session

router = APIRouter()

MAC_DIR = Path(__file__).resolve().parent.parent / "downloads" / "mac"

# A plain file name: no slash, no leading dot, no "..", one of the kinds published.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(?:dmg|sha256|json)$")


def is_safe_name(name: str) -> bool:
    return bool(SAFE_NAME.match(name)) and ".." not in name


def latest(mac_dir: Path | None = None) -> dict | None:
    """What latest.json says, when it names a DMG that is in the folder."""
    folder = mac_dir or MAC_DIR
    try:
        info = json.loads((folder / "latest.json").read_text())
    except (OSError, ValueError):
        return None
    name = info.get("file") if isinstance(info, dict) else None
    if not isinstance(name, str) or not is_safe_name(name) or not name.endswith(".dmg"):
        return None
    if not (folder / name).is_file():
        return None
    return info


async def _signed_in(request: Request) -> bool:
    try:
        await require_user(request)
    except HTTPException:
        return False
    return True


def _file(name: str) -> FileResponse:
    media = "application/x-apple-diskimage" if name.endswith(".dmg") else "text/plain"
    if name.endswith(".json"):
        media = "application/json"
    return FileResponse(
        MAC_DIR / name, media_type=media, filename=name,
        headers={"cache-control": "private, no-store"},
    )


@router.get("/api/downloads/mac")
async def mac_download_info(request: Request):
    if not await _signed_in(request):
        raise HTTPException(status_code=401, detail="Not authenticated")
    info = latest()
    if info is None:
        raise HTTPException(status_code=404, detail="No Mac download yet")
    return {
        "version": info.get("version"),
        "build": info.get("build"),
        "file": info["file"],
        "size": info.get("size"),
        "sha256": info.get("sha256"),
        "url": "/download/mac",
    }


@router.get("/download/mac", include_in_schema=False)
async def mac_download_latest(request: Request):
    if not await _signed_in(request):
        return RedirectResponse("/auth/login", status_code=302)
    info = latest()
    if info is None:
        raise HTTPException(status_code=404, detail="No Mac download yet")
    return _file(info["file"])


@router.get("/download/mac/latest.json", include_in_schema=False)
async def mac_download_latest_public():
    """The newest build's version, for the Mac app's update notice. Public: it names no
    file, size or checksum, and the DMG itself stays behind sign-in. Declared before
    ``/download/mac/{name}`` so it wins over the signed-in file route."""
    info = latest()
    if info is None:
        raise HTTPException(status_code=404, detail="No Mac download yet")
    return JSONResponse(
        {"version": info.get("version"), "build": info.get("build"),
         "published_at": info.get("published_at")},
        headers={"cache-control": "public, max-age=300"},
    )


@router.get("/download/mac/{name}", include_in_schema=False)
async def mac_download_file(name: str, request: Request):
    if not is_safe_name(name):
        raise HTTPException(status_code=404, detail="Not found")
    if not await _signed_in(request):
        return RedirectResponse("/auth/login", status_code=302)
    if not (MAC_DIR / name).is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return _file(name)


# ── For the Mac app itself (luna-mac plan 027) ────────────────────────────────
#
# The app updates itself: it asks for the record of the newest build and then for
# its DMG, each with the device token its Account sign-in gave it (the same token
# and the same checks as /api/agent/local/*: revoked, expired, unlinked, switched
# off, account state, the device's request bucket). The app builds the file's
# address itself from the file name of the record; only the file latest.json names
# is served here.

DEVICE_PREFIX = "/api/agent/local/downloads/mac"


async def _device(authorization: str | None, x_token: str | None) -> None:
    # Imported here: local_agent_routes is large and imports much of the service.
    from cloud.api.local_agent_routes import _device_auth

    async with db_session.get_session() as db:
        await _device_auth(db, authorization, x_token)


def device_record(info: dict) -> dict:
    """What the app needs to fetch and check the newest DMG."""
    return {
        "name": info.get("name"),
        "version": info.get("version"),
        "app_version": info.get("app_version"),
        "build": info.get("build"),
        "runtime": info.get("runtime"),
        "file": info["file"],
        "size": info.get("size"),
        "sha256": info.get("sha256"),
        "published_at": info.get("published_at"),
        "path": f"{DEVICE_PREFIX}/{info['file']}",
    }


@router.get(DEVICE_PREFIX, include_in_schema=False)
async def mac_download_record_for_device(
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    await _device(authorization, x_luna_gateway_token)
    info = latest()
    if info is None:
        raise HTTPException(status_code=404, detail={"code": "no_download", "message": "No Mac download yet."})
    return JSONResponse(device_record(info), headers={"cache-control": "private, no-store"})


@router.get(DEVICE_PREFIX + "/{name}", include_in_schema=False)
async def mac_download_file_for_device(
    name: str,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    await _device(authorization, x_luna_gateway_token)
    info = latest()
    if info is None or name != info.get("file") or not is_safe_name(name) or not name.endswith(".dmg"):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Not found."})
    return _file(name)
