"""Local HTTP receiver for Valve Game State Integration."""

import hmac
import json
import secrets
from collections.abc import Callable, Mapping

from aiohttp import web

from .config import GsiConfig


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


class GsiServer:
    def __init__(self, config: GsiConfig, on_payload: Callable[[dict], bool | None], *,
                 status: Callable[[], Mapping[str, object]] | None = None,
                 on_shutdown: Callable[[], None] | None = None) -> None:
        if config.host != "127.0.0.1":
            raise ValueError("GSI must listen on 127.0.0.1")
        if not config.auth_token.strip() or config.auth_token == "auto":
            raise ValueError("GSI requires a configured auth_token; run init-config or install-gsi")
        self.config = config
        self.control_key = secrets.token_bytes(32)
        self._token = config.auth_token.encode("utf-8")
        self._on_payload = on_payload
        self._status = status
        self._on_shutdown = on_shutdown
        self._shutdown_requested = False
        self._runner: web.AppRunner | None = None
        self.port: int | None = None

    async def start(self) -> int:
        if self.port is not None:
            return self.port
        app = web.Application(client_max_size=1024 * 1024)
        app.add_routes([
            web.post("/gsi", self._post),
            web.get("/healthz", self._health),
            web.get("/status", self._status_get),
            web.post("/control/shutdown", self._shutdown),
        ])
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2.0)
        try:
            await runner.setup()
            await web.TCPSite(runner, self.config.host, self.config.port, reuse_address=False).start()
            self.port = runner.addresses[0][1]
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            finally:
                self._runner = None
                self.port = None

    async def _post(self, request: web.Request) -> web.Response:
        try:
            payload = json.loads(await request.read(), parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected a JSON object"}, status=400)
        auth = payload.get("auth")
        token = auth.get("token") if isinstance(auth, dict) else None
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode("utf-8", errors="surrogatepass"), self._token
        ):
            return web.json_response({"error": "invalid token"}, status=403)
        if self._shutdown_requested or self._on_payload(payload) is False:
            return web.json_response({"error": "service not accepting GSI"}, status=503)
        return web.json_response({"ok": True})

    async def _health(self, request: web.Request) -> web.Response:
        status = self._status() if self._status is not None else {"ok": True}
        # The public endpoint must never expose paths or private match data.
        health = {key: status[key] for key in ("ok", "live", "ready", "degraded", "workers") if key in status}
        return web.json_response(health, status=200 if health["ok"] else 503)

    @staticmethod
    def _bearer(request: web.Request) -> str | None:
        value = request.headers.get("Authorization", "")
        scheme, separator, token = value.partition(" ")
        return token if separator and scheme.lower() == "bearer" and token else None

    def _authorized(self, request: web.Request, token: object = None) -> bool:
        if token is None:
            token = self._bearer(request)
        if not isinstance(token, str):
            return False
        value = token.encode("utf-8", errors="surrogatepass")
        return hmac.compare_digest(value, self._token) or hmac.compare_digest(value, self.control_key.hex().encode())

    async def _status_get(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "invalid token"}, status=403)
        status = self._status() if self._status is not None else {"ok": True}
        return web.json_response(status)

    async def _shutdown(self, request: web.Request) -> web.Response:
        bearer = self._bearer(request)
        if bearer is not None:
            token = bearer
        else:
            try:
                payload = json.loads(await request.read(), parse_constant=_invalid_constant)
            except (ValueError, RecursionError):
                return web.json_response({"error": "invalid JSON"}, status=400)
            if not isinstance(payload, dict):
                return web.json_response({"error": "expected a JSON object"}, status=400)
            auth = payload.get("auth")
            token = auth.get("token") if isinstance(auth, dict) else payload.get("token")
        if not self._authorized(request, token):
            return web.json_response({"error": "invalid token"}, status=403)
        instance = request.query.get("instance")
        if instance is not None and (self._status is None or self._status().get("instance_id") != instance):
            return web.json_response({"error": "instance changed"}, status=409)
        if not self._shutdown_requested:
            self._shutdown_requested = True
            if self._on_shutdown is not None:
                self._on_shutdown()
        return web.json_response({"ok": True, "stopping": True}, headers={"Connection": "close"})
