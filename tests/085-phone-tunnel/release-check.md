# Phone tunnel checks

1. Feature off (the default). Sign in, open `/l/anything/`. Pass if it is a 404, `GET /api/local-lunas` answers `{"enabled": false, "lunas": []}`, and hosted Lunas under `/a/` work as before.
2. Switch `remote_enabled` on for the owner only (`remote_allowed_emails`). Open Luna on the Mac with remote access on for one Luna. Pass if `GET /api/local-lunas` lists it with `online: true`.
3. On a phone, signed in as the owner, open the Luna's `/l/<slug>/` address. Pass if the page says to approve on the Mac, the Mac asks, and after Allow the page continues by itself to the Luna, already signed in.
4. Send a chat message from the phone. Pass if the answer streams word by word and the Mac shows that a phone is connected.
5. Revoke the phone under "Phones and browsers". Pass if the phone's next request is refused.
6. Quit Luna on the Mac. Pass if the phone shows "This Mac is offline" and continues by itself when Luna is opened again.
7. Sign in as a member of another account and open the same address. Pass if it is a 404.
8. Switch `remote_enabled` off. Pass if `/l/…` is a 404 within 30 seconds and the Mac's tunnel is closed within 60.
