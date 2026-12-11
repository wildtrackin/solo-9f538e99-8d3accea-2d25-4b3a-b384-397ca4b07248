"""采收台 Web 服务：纯标准库 http.server + 原生前端静态文件。

启动：python -m chroma_station.server （或 docker compose up）
环境变量：PORT（默认 8000）、HOST（默认 0.0.0.0）、CHROMA_DATA_DIR（状态目录）。
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from . import engine
from .station import Station
from .reference import run_reference_checks

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
MAX_BODY = 2 * 1024 * 1024

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class HarvestHandler(BaseHTTPRequestHandler):
    server_version = "ChromaHarvest/1.0"
    station: Station = None  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- 基础响应 -----------------------------------------------------------
    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, rel: str) -> None:
        # 防路径穿越：只允许 web 目录内的常规文件
        rel = rel.lstrip("/")
        if rel in ("", "index.html"):
            rel = "index.html"
        full = os.path.normpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.normpath(WEB_DIR) + os.sep) or not os.path.isfile(full):
            self._send_json({"error": "not found", "path": rel}, 404)
            return
        ext = os.path.splitext(full)[1].lower()
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            self._send_json({"error": "read failed"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        if ext in (".html", ".js", ".css"):
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ParameterError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParameterError(f"请求不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ParameterError("请求体必须是 JSON 对象")
        return data

    @staticmethod
    def _params_from(data: Dict[str, Any]) -> tuple:
        """兼容 P/Y/u 与常见别名（purity/target/feed/uA,uB）。"""
        P = data.get("P", data.get("purity", 0.92))
        Y = data.get("Y", data.get("target", data.get("Y_amount", 0.4)))
        u = data.get("u", data.get("feed"))
        if u is None:
            if "uA" in data or "u_a" in data:
                u = [data.get("uA", data.get("u_a", 2.5)),
                     data.get("uB", data.get("u_b", 0.3))]
            else:
                u = [2.5, 0.3]
        return P, Y, u

    # ---- 路由 ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/healthz":
                self._send_json({"ok": True, "service": "chroma-harvest-station",
                                 "schema": "chroma-harvest/1"})
            elif path == "/api/state":
                full = self._query_bool("full")
                self._send_json(self.station.public_state(full_column=full))
            elif path == "/api/oracles":
                self._send_json({"oracles": engine.REFERENCE_ORACLES,
                                 "tolerances": {"A": engine.AMOUNT_TOL,
                                                "window": engine.WINDOW_TOL}})
            elif path == "/api/reference-checks":
                self._send_json(run_reference_checks())
            elif path.startswith("/api/"):
                self._send_json({"error": "unknown api path", "path": path}, 404)
            else:
                self._send_static(path)
        except Exception as exc:  # pragma: no cover - 防御性
            self._handle_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            data = self._read_json()
            if path == "/api/reset":
                self._send_json({"ok": True, "state": self.station.reset()})
            elif path == "/api/clear-tank":
                self._send_json({"ok": True, "state": self.station.clear_tank()})
            elif path == "/api/wash":
                self._send_json({"ok": True, **self.station.wash()})
            elif path in ("/api/plan", "/api/solve", "/api/optimize"):
                P, Y, u = self._params_from(data)
                self._send_json({"ok": True, "plan": self.station.plan(P, Y, u)})
            elif path in ("/api/commit", "/api/collect"):
                P, Y, u = self._params_from(data)
                token = data.get("token")
                self._send_json(self.station.commit(P, Y, u, token=token))
            elif path == "/api/reference-checks":
                self._send_json(run_reference_checks())
            else:
                self._send_json({"error": "unknown api path", "path": path}, 404)
        except engine.ParameterError as exc:
            self._send_json({"ok": False, "error": str(exc), "type": "parameter"}, 400)
        except Exception as exc:  # pragma: no cover
            self._handle_error(exc)

    def _query_bool(self, key: str) -> bool:
        query = urlparse(self.path).query
        for kv in query.split("&"):
            if kv in (f"{key}=1", f"{key}=true", f"{key}=yes"):
                return True
        return False

    def _handle_error(self, exc: Exception) -> None:
        traceback.print_exc()
        if isinstance(exc, engine.ParameterError):
            self._send_json({"ok": False, "error": str(exc), "type": "parameter"}, 400)
        else:
            self._send_json({"ok": False, "error": f"服务器内部错误：{exc}"}, 500)


def build_server(station: Optional[Station] = None,
                  host: Optional[str] = None,
                  port: Optional[int] = None) -> ThreadingHTTPServer:
    station = station or Station()
    host = host or os.environ.get("HOST", "0.0.0.0")
    port = port or int(os.environ.get("PORT", "8000"))

    handler = type("BoundHarvestHandler", (HarvestHandler,), {"station": station})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def main() -> int:
    port = int(os.environ.get("PORT", "8000"))
    httpd = build_server()
    sys.stderr.write(f"色谱采收台已启动：http://0.0.0.0:{port} （数据目录 {httpd.RequestHandlerClass.station.data_dir}）\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n收到中断，退出。\n")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
