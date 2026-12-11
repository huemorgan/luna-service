# luna-tunnel

Holds the outbound connections of Luna for Mac and forwards requests from luna-service down
them. Design: `plans/085-phone-tunnel/PLAN.md`.

- `GET /connect` (websocket): a Mac, with its device gateway token.
- `ANY /t/<agent id>/<luna key>/<path>` (HTTP and websocket): luna-service only.
- `POST /devices`, `POST /devices/<agent id>/disconnect`: luna-service only.
- `GET /healthz`.

Environment: `TUNNEL_SERVICE_SECRET` (luna-service → tunnel), `TUNNEL_CALLBACK_SECRET`
(tunnel → luna-service), `TUNNEL_LUNA_SERVICE_URL`. With no service secret every call is refused.

Run one worker only. Tests, from the repository root:

```bash
uv venv --python 3.12 .venv-tunnel
uv pip install --python .venv-tunnel/bin/python fastapi "uvicorn[standard]" httpx pytest pytest-asyncio websockets
.venv-tunnel/bin/python -m pytest tunnel -c tunnel/pytest.ini
```
