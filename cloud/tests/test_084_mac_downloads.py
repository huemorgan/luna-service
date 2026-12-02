"""Plan 084: the Luna for Mac download is for signed-in users only."""

from __future__ import annotations

import hashlib
import json

import pytest

from cloud.api import downloads_routes as d

DMG = b"not really a disk image"
NAME = "Luna-Local-0.00.099-0001-arm64.dmg"


@pytest.fixture
def mac_dir(tmp_path, monkeypatch):
    (tmp_path / NAME).write_bytes(DMG)
    (tmp_path / f"{NAME}.sha256").write_text(f"{hashlib.sha256(DMG).hexdigest()}  {NAME}\n")
    (tmp_path / "latest.json").write_text(json.dumps({
        "version": "0.00.099", "build": "20990101.0001", "file": NAME,
        "size": len(DMG), "sha256": hashlib.sha256(DMG).hexdigest(),
        "published_at": "2099-01-01T00:01:00Z",
    }))
    monkeypatch.setattr(d, "MAC_DIR", tmp_path)
    return tmp_path


@pytest.mark.parametrize("name", [
    "Luna-Local-0.00.018-1529-arm64.dmg", "Luna-Local-0.00.018-1529-arm64.dmg.sha256", "latest.json",
])
def test_safe_names(name):
    assert d.is_safe_name(name)


@pytest.mark.parametrize("name", [
    "", ".dmg", ".hidden.dmg", "../x.dmg", "a/../b.dmg", "a..b.dmg", "x.exe", "x.dmg/",
    "x dmg.dmg", "x.DMG", "x.tar.gz", "%2e%2e.dmg", "a" * 140 + ".dmg",
])
def test_unsafe_names(name):
    assert not d.is_safe_name(name)


@pytest.mark.asyncio
async def test_signed_out_goes_to_sign_in(anon_client, mac_dir):
    for path in ("/download/mac", f"/download/mac/{NAME}", f"/download/mac/{NAME}.sha256"):
        r = await anon_client.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/auth/login", path
    r = await anon_client.get("/api/downloads/mac")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_signed_in_gets_the_newest_dmg(regular_client, mac_dir):
    r = await regular_client.get("/download/mac", follow_redirects=False)
    assert r.status_code == 200
    assert r.content == DMG
    assert r.headers["content-type"] == "application/x-apple-diskimage"
    assert NAME in r.headers["content-disposition"]
    assert "no-store" in r.headers["cache-control"]


@pytest.mark.asyncio
async def test_signed_in_sees_the_build_for_the_dashboard(regular_client, mac_dir):
    r = await regular_client.get("/api/downloads/mac")
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == "0.00.099" and body["build"] == "20990101.0001"
    assert body["url"] == "/download/mac" and body["file"] == NAME
    assert body["sha256"] == hashlib.sha256(DMG).hexdigest()


@pytest.mark.asyncio
async def test_one_file_by_name_and_bad_names(regular_client, mac_dir):
    r = await regular_client.get(f"/download/mac/{NAME}.sha256")
    assert r.status_code == 200 and r.text.startswith(hashlib.sha256(DMG).hexdigest())
    for bad in ("..latest.json", "x.exe", "missing.dmg", ".latest.json"):
        r = await regular_client.get(f"/download/mac/{bad}", follow_redirects=False)
        assert r.status_code == 404, bad
    # A slash never reaches the route: the path no longer matches /download/mac/<file>.
    r = await regular_client.get("/download/mac/..%2Flatest.json", follow_redirects=False)
    assert "20990101.0001" not in r.text


@pytest.mark.asyncio
async def test_a_latest_json_naming_no_dmg_in_the_folder_is_404(regular_client, mac_dir):
    for info in ({"file": "../x.dmg"}, {"file": "gone.dmg"}, {"file": "latest.json"}, {}):
        (mac_dir / "latest.json").write_text(json.dumps(info))
        assert (await regular_client.get("/download/mac")).status_code == 404
        assert (await regular_client.get("/api/downloads/mac")).status_code == 404


@pytest.mark.asyncio
async def test_the_public_version_file_for_the_mac_app(anon_client, regular_client, mac_dir):
    for client in (anon_client, regular_client):
        r = await client.get("/download/mac/latest.json", follow_redirects=False)
        assert r.status_code == 200
        assert r.json() == {"version": "0.00.099", "build": "20990101.0001",
                            "published_at": "2099-01-01T00:01:00Z"}
        assert "public" in r.headers["cache-control"]
        assert NAME not in r.text and hashlib.sha256(DMG).hexdigest() not in r.text


@pytest.mark.asyncio
async def test_the_public_version_file_is_404_without_a_dmg(anon_client, mac_dir):
    (mac_dir / "latest.json").write_text(json.dumps({"version": "0.00.100", "file": "gone.dmg"}))
    r = await anon_client.get("/download/mac/latest.json", follow_redirects=False)
    assert r.status_code == 404


def test_the_shipped_latest_json_names_a_dmg_that_matches_its_sha256():
    info = d.latest()
    assert info is not None, "cloud/downloads/mac/latest.json must name a DMG in the folder"
    data = (d.MAC_DIR / info["file"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == info["sha256"]
    assert len(data) == info["size"]
