"""可独立运行的静态交付边缘（源站 + 双编码缓存），仅用 Python 标准库。

用法：

    python -m app.delivery.edge_server --root /workspace/release/v3-candidate \
        --host 127.0.0.1 --port 8090 --ttl 30

内容请求：``GET /main.js`` 配合 ``Accept-Encoding: identity|gzip``。
控制接口（仅本机/验收脚本使用）：

- ``GET  /__control/cache``            查看两个编码的缓存表示与摘要
- ``POST /__control/purge``             {"path": "main.js", "encoding": "gzip"}
- ``POST /__control/revalidate``        强制重新核验
- ``POST /__control/root``              {"root": "/path/to/old-version"} 模拟源站回滚
- ``POST /__control/ttl``              {"ttl": 0}
- ``GET  /healthz``
"""
from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from app.delivery.edge import DeliveryEdge


class EdgeHandler(BaseHTTPRequestHandler):
    edge: DeliveryEdge | None = None

    def log_message(self, fmt: str, *args: object) -> None:  # 安静一点
        return

    def _send_json(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        assert self.edge is not None
        parsed = urlparse(self.path)
        path = parsed.path.lstrip("/")
        if path == "healthz":
            self._send_json(200, {"ok": True, "edge_id": self.edge.edge_id, "root": str(self.edge.root)})
            return
        if path == "__control/cache":
            self._send_json(200, {"edge_id": self.edge.edge_id, "cache": self.edge.list_cache()})
            return
        accept = self.headers.get("Accept-Encoding")
        bypass = self.headers.get("Cache-Control", "").lower() == "no-cache" or \
            self.headers.get("Pragma", "").lower() == "no-cache"
        response = self.edge.serve(path, accept, bypass_cache=bypass)
        self.send_response(response.status_code)
        for key, value in response.headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(response.body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.body)

    def do_POST(self) -> None:  # noqa: N802
        assert self.edge is not None
        parsed = urlparse(self.path)
        action = parsed.path.strip("/").split("/")[-1]
        payload = self._read_json()
        if action == "purge":
            self._send_json(200, self.edge.purge(payload.get("path"), payload.get("encoding")))
        elif action == "revalidate":
            self._send_json(200, self.edge.revalidate(payload.get("path"), payload.get("encoding")))
        elif action == "root":
            root = payload.get("root")
            if not root or not Path(root).is_dir():
                self._send_json(400, {"ok": False, "message": "root 必须是存在的目录"})
                return
            self._send_json(200, {"ok": True, **self.edge.set_root(root)})
        elif action == "ttl":
            self._send_json(200, {"ok": True, **self.edge.set_ttl(int(payload.get("ttl", 60)))})
        else:
            self._send_json(404, {"ok": False, "message": f"未知控制动作：{action}"})


def build_server(root: str, host: str = "127.0.0.1", port: int = 8090,
                 ttl: int = 60, edge_id: str = "standalone") -> ThreadingHTTPServer:
    edge = DeliveryEdge(edge_id, root, ttl=ttl)
    handler = type("BoundEdgeHandler", (EdgeHandler,), {"edge": edge})
    server = ThreadingHTTPServer((host, port), handler)
    server.edge = edge  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="静态交付边缘（内容协商 + 双编码缓存）")
    parser.add_argument("--root", required=True, help="发布目录（含普通资产与 .gz 副本）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--ttl", type=int, default=60, help="缓存秒数，0 表示不过期但仍缓存")
    parser.add_argument("--edge-id", default="standalone")
    args = parser.parse_args()

    server = build_server(args.root, args.host, args.port, args.ttl, args.edge_id)
    print(f"delivery edge on http://{args.host}:{args.port} root={args.root} ttl={args.ttl}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
