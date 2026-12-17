"""HTTP 接入：两个北向接口 + 状态查询。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .model import PayloadError
from .service import OcuService

MAX_BODY_BYTES = 8 * 1024 * 1024


class OcuHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], service: OcuService) -> None:
        super().__init__(address, OcuRequestHandler)
        self.service = service


class OcuRequestHandler(BaseHTTPRequestHandler):
    server_version = "OcuDemo/0.1"
    protocol_version = "HTTP/1.1"

    @property
    def service(self) -> OcuService:
        return self.server.service  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        # 访问日志不打印，审计日志由 service 统一产出
        return

    # ------------------------------------------------------------------ 读
    def _read_json(self) -> object:
        length = self.headers.get("Content-Length")
        if length is None:
            raise PayloadError("缺少 Content-Length")
        try:
            size = int(length)
        except ValueError as exc:
            raise PayloadError("Content-Length 不合法") from exc
        if size <= 0:
            raise PayloadError("请求体为空")
        if size > MAX_BODY_BYTES:
            raise PayloadError("请求体过大")
        raw = self.rfile.read(size)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PayloadError("请求体不是合法 JSON") from exc

    def _send(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_summary(self, summary: dict) -> None:
        """成功 200；任何快照/交叉操作失败用 502 报告失败（body 带明细）。"""
        status = 200 if summary.get("ok", True) else 502
        self._send(status, summary)

    # ------------------------------------------------------------------ 路由
    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._send(200, {"ok": True})
            return
        if path == "/api/v1/state":
            self._send(200, self.service.snapshot())
            return
        self._send(404, {"error": f"未知路径 {path}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        try:
            if path == "/api/v1/topology":
                self._send_summary(self.service.handle_topology(self._read_json()))
                return
            if path == "/api/v1/relations":
                self._send_summary(self.service.handle_relations(self._read_json()))
                return
            self._send(404, {"error": f"未知路径 {path}"})
        except PayloadError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - 演示服务，统一暴露为 500
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})


def make_server(host: str, port: int, service: OcuService) -> OcuHTTPServer:
    return OcuHTTPServer((host, port), service)
