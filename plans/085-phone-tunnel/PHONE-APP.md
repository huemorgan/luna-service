# The iPhone app (luna-control) and local Lunas

Status: plan only. The app's source is not on GitHub and was not found on the iMac, the Studio
or the MacBook Pro. This moves to the app's own repository once there is one.

## What the app does today (from luna-service)

- Sign-in: the browser hand-off to `lunacontrol://`, then `POST /auth/mobile/token` (code and
  PKCE verifier) for a session token, sent as `X-Luna-Session`.
- `GET /api/feed`, `GET /api/feed/stream`, `POST /api/feed/{agent}/{conversation}/read`.
- A hosted Luna is opened at `/a/<slug>/`.

## What is added for Lunas on a Mac

1. **The list.** `GET /api/local-lunas` next to the hosted ones: name, the Mac's label, and
   `online`. `enabled: false` means the section is not shown at all. Poll while the list is on
   screen (the service caches the tunnel's answer for five seconds).
2. **This phone's identity.** Once per install: `POST /api/remote-clients`
   `{"kind": "ios", "label": "<device name>"}`. The answer's `credential` goes to the Keychain
   (this device only, not synced) and is sent as `X-Luna-Client` on every `/l/` request.
3. **Opening a Luna.** A `WKWebView` at `https://luna.com.ai/l/<slug>/`. A web view cannot add
   headers to the page's own requests, so before loading the app puts two cookies into the web
   view's store for `luna.com.ai`: `luna_session` (the session token) and `luna_client` (the
   credential, path `/l/`). Both are what the route reads from a browser.
4. **The states.** The route answers with `x-luna-remote-state`: `not_approved` (show "Allow
   this phone at your Mac", it reloads by itself), `device_offline`, `remote_off`, `luna_down`.
   The page the service sends for each is already readable on a phone; the app may show its
   own.
5. **Face ID** before a local Luna opens, with the device passcode as the fallback. A local
   Luna is the owner's whole Luna.
6. **Sign out** revokes the client (`POST /api/remote-clients/{id}/revoke`) and deletes the
   Keychain item and the web view's cookies.

## TestFlight, from the iMac

- One App Store Connect API key (Key ID, Issuer ID, the `.p8`), kept outside the repository on
  the iMac.
- `scripts/testflight.sh`: bumps the build number from the commit count, `xcodebuild archive`,
  `xcodebuild -exportArchive` with `destination: upload` and automatic signing through the key
  (`-allowProvisioningUpdates -authenticationKeyPath … -authenticationKeyID …
  -authenticationKeyIssuerID …`). No fastlane, no third-party service.
- An update is: push to the repository, then run the script on the iMac (by hand or from a
  thread with Remote Control there). The build shows in TestFlight after Apple's processing.

## If the source is lost

Rebuild as a small SwiftUI app against the same API: sign-in, the feed, the list of hosted and
local Lunas, the web view, Face ID, push later. The bundle id of the existing App Store Connect
record is reused so TestFlight testers keep the app.
