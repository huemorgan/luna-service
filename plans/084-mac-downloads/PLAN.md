# 084 — Luna for Mac download, after sign-in only

Status: approved and done. The owner asked on 2026-12-01 in the Luna Local project chat for the
Luna Local DMG to be on luna.com.ai rather than on GitHub ("why not put it on luna.com.ai? on
render", "deploy downloads here"), then decided where it lives: "The site's repo, next to the
images ... place it there but place a download link ... only after the login". That covers the
push to `main` and the deploy it starts.

## What

- The DMG, its `.sha256` and `latest.json` are in `cloud/downloads/mac/`. They ship in the image
  with `COPY cloud/` and are not part of the UI bundle, so nothing serves them but the routes below.
- `GET /api/downloads/mac` (signed in): version, build, file, size, sha256 and `url` of the
  newest build, from `latest.json`. 401 when signed out, 404 when `latest.json` names no DMG in
  the folder.
- `GET /download/mac`: signed out, a 302 to `/auth/login`; signed in, the newest DMG as an
  attachment (`cache-control: private, no-store`).
- `GET /download/mac/<file>`: one file of that folder; only plain names ending in `.dmg`,
  `.sha256` or `.json` (no slash, no leading dot, no `..`); 404 otherwise.
- The dashboard (`/dashboard`, where a signed-in user lands) shows "Download Luna for Mac
  (<version>)" with the build and size, above "My Agents", when `/api/downloads/mac` answers.
  The marketing pages show nothing.

## Trade-offs, known

- The repository `huemorgan/luna-service` is public, so the DMG can also be fetched from GitHub by
  anyone who looks there. The sign-in gates the luna.com.ai link only. The owner chose this.
- Each build adds about 30 MB to the repository's history.

## A new build

Copy the DMG and its `.sha256` into `cloud/downloads/mac/`, update `latest.json` (file, version,
build, size, sha256), remove the old DMG if it is no longer wanted, commit, push. The test
`test_the_shipped_latest_json_names_a_dmg_that_matches_its_sha256` checks the three agree.

## Tests

`cloud/tests/test_084_mac_downloads.py`: signed-out redirects and 401, signed-in DMG and info,
file-name checks, a `latest.json` naming no DMG, and the shipped files' sha256.
