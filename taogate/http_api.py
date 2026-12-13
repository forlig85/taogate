"""HTTP surface. Thin on purpose: routing and bytes only, all decisions live in ``gateway``.

Every error is JSON with a stable code, every paid response carries PAYMENT-RESPONSE, and the
free routes (``/health``, ``/v1/meta``, ``/v1/stats``, ``/dashboard``) exist so a reviewer can
see the whole machine without a wallet.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import __version__
from .config import GatewayConfig, load_config
from .errors import TaoGateError
from .gateway import Gateway

_INFER_RE = re.compile(r"^/v1/(?:sn(?P<netuid_sn>\d+)|subnets/(?P<netuid_alias>\d+))/infer$")
_SAMPLE_RE = re.compile(r"^/v1/sn(?P<netuid>\d+)/sample$")
_MINERS_RE = re.compile(r"^/v1/miners/(?P<netuid>\d+)$")
_RECEIPT_RE = re.compile(r"^/v1/receipts/(?P<request_id>[A-Za-z0-9_-]+)$")
_DASHBOARD_RE = re.compile(r"^/(?:dashboard|demo)/?.*$")


def make_handler(gateway: Gateway, *, logger: Callable[[str], None] | None = None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"TaoGate/{__version__}"

        # ------------------------------------------------------------- verbs

        def do_OPTIONS(self) -> None:  # noqa: N802 - http.server naming
            self._send(204, b"", {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "GET,POST,OPTIONS"})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        # ---------------------------------------------------------- dispatch

        def _dispatch(self, method: str) -> None:
            started = time.perf_counter()
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parsed.query)
            base_url = self._base_url()
            status = 500
            note = ""
            try:
                status, body, headers, note = self._route(method, path, query, base_url)
            except TaoGateError as exc:
                status, body, headers, note = exc.status, exc.to_dict(), {}, exc.code
            except Exception as exc:  # noqa: BLE001 - last line of defence
                status = 500
                body = {"error": {"code": "internal_error", "message": str(exc)}}
                headers = {}
                note = "internal_error"
            elapsed_ms = (time.perf_counter() - started) * 1000
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if not isinstance(body, bytes) else body
            headers = dict(headers)
            headers.setdefault("Content-Type", "application/json; charset=utf-8")
            headers["Access-Control-Allow-Origin"] = "*"
            self._send(status, payload, headers)
            if logger:
                logger(
                    f"[{time.strftime('%H:%M:%S')}] {method} {parsed.path}{('?' + parsed.query) if parsed.query else ''} "
                    f"-> {status} {elapsed_ms:.0f}ms {note}".rstrip()
                )

        def _route(self, method: str, path: str, query: dict[str, list[str]], base_url: str) -> tuple[int, Any, dict[str, str], str]:
            if method == "GET":
                if path == "/":
                    return 200, self._index(base_url), {}, ""
                if path == "/health":
                    return 200, gateway.health(), {}, ""
                if path == "/v1/meta":
                    return 200, gateway.meta(base_url), {}, ""
                if path == "/v1/subnets":
                    return 200, gateway.subnet_catalogue(base_url), {}, ""
                if path == "/v1/stats":
                    return 200, gateway.stats(), {}, ""
                if path == "/v1/ledger":
                    return 200, gateway.ledger.summary(decimals=gateway.config.decimals), {}, ""
                if path == "/v1/payouts":
                    rows = gateway.ledger.payouts(split_bps=gateway.config.split_bps, decimals=gateway.config.decimals)
                    return 200, {"split_bps": gateway.config.split_bps, "payouts": rows}, {}, ""
                if path == "/v1/miners":
                    return 200, gateway.miners(), {}, ""
                if path == "/facilitator/supported":
                    return 200, gateway.facilitator_supported(), {}, ""
                if _DASHBOARD_RE.match(path):
                    return self._dashboard()

                match = _INFER_RE.match(path)
                if match:
                    netuid = int(match.group("netuid_sn") or match.group("netuid_alias"))
                    prompt = _first(query, "q") or _first(query, "prompt") or ""
                    payment = self.headers.get("x-payment") or self.headers.get("payment-signature")
                    outcome = gateway.handle_infer(netuid, prompt, payment_header=payment, base_url=base_url)
                    note = _note_for(outcome)
                    return outcome.status, outcome.body, outcome.headers, note

                match = _SAMPLE_RE.match(path)
                if match:
                    return 200, gateway.sample(int(match.group("netuid"))), {}, "sample"

                match = _MINERS_RE.match(path)
                if match:
                    return 200, gateway.miners(int(match.group("netuid"))), {}, ""

                match = _RECEIPT_RE.match(path)
                if match:
                    receipt = gateway.receipt(match.group("request_id"))
                    if receipt is None:
                        return 404, {"error": {"code": "receipt_not_found", "message": "unknown request id"}}, {}, ""
                    return 200, receipt, {}, ""

                return 404, {
                    "error": {
                        "code": "not_found",
                        "message": f"no route for {path}",
                        "hint": "GET / lists every route; paid routes look like /v1/sn19/infer?q=17*23+4",
                    }
                }, {}, ""

            if method == "POST":
                if path in ("/facilitator/verify", "/facilitator/settle"):
                    body = self._read_json()
                    if not isinstance(body, dict):
                        return 400, {"error": {"code": "bad_request", "message": "body must be a JSON object"}}, {}, ""
                    status, payload = (
                        gateway.facilitator_settle(body) if path.endswith("settle") else gateway.facilitator_verify(body)
                    )
                    return status, payload, {}, ""

            return 405, {"error": {"code": "method_not_allowed", "message": f"{method} {path} is not allowed"}}, {
                "Allow": "GET, POST, OPTIONS"
            }, ""

        # ----------------------------------------------------------- helpers

        def _index(self, base_url: str) -> dict[str, Any]:
            return {
                "service": "taogate",
                "version": __version__,
                "base_url": base_url,
                "paid": [f"/v1/sn{netuid}/infer?q=17*23+4" for netuid in sorted(gateway.subnets)],
                "free": [
                    "/health",
                    "/v1/meta",
                    "/v1/subnets",
                    "/v1/stats",
                    "/v1/ledger",
                    "/v1/payouts",
                    "/v1/miners",
                    f"/v1/sn{sorted(gateway.subnets)[0]}/sample",
                    "/dashboard",
                    "/facilitator/supported",
                ],
                "docs": "README.md, docs/ARCHITECTURE.md, docs/QUALITY-GATE.md",
            }

        def _dashboard(self) -> tuple[int, Any, dict[str, str], str]:
            candidates = [gateway.config.web_dir / "dashboard.html", gateway.config.web_dir / "index.html"]
            for candidate in candidates:
                if candidate.exists():
                    return 200, candidate.read_bytes(), {"Content-Type": "text/html; charset=utf-8"}, "dashboard"
            return 404, {"error": {"code": "dashboard_missing", "message": "web/dashboard.html not found"}}, {}, ""

        def _read_json(self) -> Any:
            length = int(self.headers.get("content-length") or 0)
            if length <= 0:
                return None
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None

        def _base_url(self) -> str:
            host = self.headers.get("host") or f"{gateway.config.host}:{gateway.config.port}"
            proto = self.headers.get("x-forwarded-proto") or "http"
            return f"{proto}://{host}"

        def _send(self, status: int, payload: bytes, headers: dict[str, str]) -> None:
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def log_message(self, fmt: str, *args: Any) -> None:  # keep the default apache-style log out of the way
            return

    return Handler


def _first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _note_for(outcome: Any) -> str:
    """One log suffix. A 402 body is an x402 challenge (``error`` is a string); other errors
    carry ``error.code``. Both are shown without guessing."""
    if outcome.status == 200:
        data = outcome.body.get("data") or {}
        quality = (data.get("quality") or {}).get("score")
        return f"uid={data.get('uid')} quality={quality}"
    error = outcome.body.get("error")
    if isinstance(error, dict):
        return str(error.get("code", "error"))
    return str(error or "error")


def make_server(
    config: GatewayConfig,
    gateway: Gateway | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    logger: Callable[[str], None] | None = None,
) -> ThreadingHTTPServer:
    gateway = gateway or Gateway(config)
    handler = make_handler(gateway, logger=logger)
    server = ThreadingHTTPServer((host or config.host, config.port if port is None else port), handler)
    server.daemon_threads = True
    server.gateway = gateway  # type: ignore[attr-defined]
    return server


def serve(config: GatewayConfig | None = None, *, port: int | None = None, quiet: bool = False) -> None:
    config = config or load_config()
    server = make_server(config, port=port, logger=None if quiet else _default_logger)
    host, bound_port = server.server_address[:2]
    print(f"TaoGate {__version__} — mode={config.mode} network={config.network} payTo={config.pay_to}")
    print(f"  dashboard  http://{host}:{bound_port}/dashboard")
    print(f"  catalogue  http://{host}:{bound_port}/v1/meta")
    print(f"  challenge  curl -s http://{host}:{bound_port}/v1/sn{sorted(server.gateway.subnets)[0]}/infer?q=17*23%2B4 -i | head -20")
    print("  Ctrl-C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.shutdown()
        server.server_close()


def _default_logger(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


__all__ = ["make_handler", "make_server", "serve"]
