"""静态交付边缘：按 ``Accept-Encoding`` 协商，并为每个 (资产, 编码) 保留缓存表示。

同一个路径在缓存里可以同时存在普通版（identity）与压缩版（gzip）两份表示，
各自记录“下游实际收到的线上字节摘要”和“解码后字节摘要”，以及源站当前摘要。
这样在回滚/缓存失配场景下可以明确区分：

- 源站已正确（``origin_decoded_sha256`` 等于获准旧版）；
- 缓存仍错误（缓存表示的 ``decoded_sha256`` 还是刚撤下的新版本）。

控制动作：``purge``（删除缓存表示）、``revalidate``（向源站重新核验）、
``set_root``（源站目录切换，模拟发布/回滚）、``set_ttl``。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from email.utils import formatdate, parsedate_to_datetime
import threading
import time
from pathlib import Path
from typing import Any

from app.delivery.codec import digest_bytes, gunzip_bytes, gzip_bytes, extract_version

MEDIA_TYPES: dict[str, str] = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


@dataclass
class OriginRepresentation:
    """源站某编码表示的当前事实。"""

    path: str
    encoding: str
    wire: bytes
    decoded: bytes
    content_encoding: str | None
    media_type: str
    wire_sha256: str
    decoded_sha256: str
    etag: str
    last_modified: float | None
    release_version: str | None
    sidecar: bool
    compressed_on_demand: bool = False


@dataclass
class CacheRepresentation:
    """缓存中一个 (路径, 编码) 表示的运行记录。"""

    path: str
    encoding: str
    wire_sha256: str
    decoded_sha256: str
    etag: str
    last_modified: float | None
    cached_at: float
    expires_at: float
    ttl: int
    hits: int = 0
    state: str = "fresh"  # fresh | stale
    cache_status_last: str = "MISS"
    origin_decoded_sha256: str | None = None
    release_version: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    #: 缓存实际保存的线上字节；命中时必须原样返回，不能回源重读。
    wire: bytes = field(default=b"", repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("wire", None)
        data["age_seconds"] = max(0, int(time.time() - self.cached_at))
        data["expired"] = time.time() >= self.expires_at
        return data


@dataclass
class EdgeResponse:
    status_code: int
    body: bytes
    headers: dict[str, str]
    cache_status: str
    encoding: str
    path: str


class DeliveryEdge:
    """单源站目录 + 双编码缓存表示的交付边缘（线程安全）。"""

    def __init__(self, edge_id: str, root: str | Path, *, ttl: int = 60):
        self.edge_id = edge_id
        self.root = Path(root).resolve()
        self.ttl = max(0, int(ttl))
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str], CacheRepresentation] = {}

    # ------------------------------------------------------------------ 源站
    def set_root(self, root: str | Path) -> dict[str, Any]:
        with self._lock:
            self.root = Path(root).resolve()
            return {"edge_id": self.edge_id, "root": str(self.root), "exists": self.root.is_dir()}

    def set_ttl(self, ttl: int) -> dict[str, Any]:
        with self._lock:
            self.ttl = max(0, int(ttl))
            for rep in self._cache.values():
                rep.ttl = self.ttl
                rep.expires_at = rep.cached_at + self.ttl
            return {"edge_id": self.edge_id, "ttl": self.ttl}

    def _safe_path(self, path: str) -> Path | None:
        relative = Path(path.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        target = (self.root / relative).resolve()
        try:
            target.relative_to(self.root)
        except ValueError:
            return None
        return target

    def origin_representation(self, path: str, encoding: str) -> OriginRepresentation | None:
        """读取源站表示。gzip 优先使用预生成 ``.gz`` 副本，缺失时即时压缩。"""
        target = self._safe_path(path)
        if target is None or not target.is_file():
            return None
        media_type = MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
        plain = target.read_bytes()
        plain_sha = digest_bytes(plain)
        version = extract_version(plain)
        mtime = target.stat().st_mtime

        if encoding == "identity":
            return OriginRepresentation(
                path=path, encoding="identity", wire=plain, decoded=plain,
                content_encoding=None, media_type=media_type,
                wire_sha256=plain_sha, decoded_sha256=plain_sha,
                etag=f'"id-{plain_sha[:24]}"', last_modified=mtime,
                release_version=version, sidecar=False,
            )

        if encoding == "gzip":
            sidecar = Path(str(target) + ".gz")
            if sidecar.is_file():
                wire = sidecar.read_bytes()
                try:
                    decoded = gunzip_bytes(wire)
                except Exception:
                    # 副本损坏时仍把线上字节交出，但摘要/解码状态由验收判定。
                    decoded = b""
                return OriginRepresentation(
                    path=path, encoding="gzip", wire=wire, decoded=decoded,
                    content_encoding="gzip", media_type=media_type,
                    wire_sha256=digest_bytes(wire), decoded_sha256=digest_bytes(decoded) if decoded else "",
                    etag=f'"gz-{digest_bytes(wire)[:24]}"', last_modified=sidecar.stat().st_mtime,
                    release_version=extract_version(decoded) if decoded else version,
                    sidecar=True,
                )
            wire = gzip_bytes(plain)
            return OriginRepresentation(
                path=path, encoding="gzip", wire=wire, decoded=plain,
                content_encoding="gzip", media_type=media_type,
                wire_sha256=digest_bytes(wire), decoded_sha256=plain_sha,
                etag=f'"gzod-{plain_sha[:24]}"', last_modified=mtime,
                release_version=version, sidecar=False, compressed_on_demand=True,
            )

        # 其它编码退化为普通字节
        return OriginRepresentation(
            path=path, encoding=encoding, wire=plain, decoded=plain,
            content_encoding=None, media_type=media_type,
            wire_sha256=plain_sha, decoded_sha256=plain_sha,
            etag=f'"id-{plain_sha[:24]}"', last_modified=mtime,
            release_version=version, sidecar=False,
        )

    @staticmethod
    def negotiate_encoding(accept_encoding: str | None) -> str:
        """按 Accept-Encoding 选择编码；验收客户端显式发 identity / gzip。"""
        header = (accept_encoding or "").lower()
        tokens = [part.strip() for part in header.split(",") if part.strip()]
        # 显式 identity 优先（验收普通版入口就是这么请求的）。
        if tokens == ["identity"] or ("identity" in tokens and "gzip" not in tokens):
            return "identity"
        if "gzip" in tokens:
            return "gzip"
        if "br" in tokens:
            return "br"
        if "deflate" in tokens:
            return "deflate"
        return "identity"

    # ------------------------------------------------------------------ 服务
    def serve(
        self,
        path: str,
        accept_encoding: str | None,
        *,
        bypass_cache: bool = False,
        conditional_etag: str | None = None,
    ) -> EdgeResponse:
        encoding = self.negotiate_encoding(accept_encoding)
        key = (path, encoding)
        with self._lock:
            origin = self.origin_representation(path, encoding)
            if origin is None:
                return EdgeResponse(
                    status_code=404, body=b"not found",
                    headers={"Content-Type": "text/plain; charset=utf-8", "X-Cache": "MISS",
                             "X-Edge-Id": self.edge_id},
                    cache_status="MISS", encoding=encoding, path=path,
                )

            now = time.time()
            rep = self._cache.get(key)
            cache_status = "MISS"

            if bypass_cache:
                # 绕过缓存：直接读源站并以新鲜表示覆盖缓存（路径 B 的“新鲜旧版”探测）。
                cache_status = "BYPASS"
                rep = self._store(key, origin, now, cache_status, action="bypass")
                return self._edge_response(rep, origin, cache_status, conditional_etag)

            if rep is not None and now < rep.expires_at:
                # 新鲜缓存命中：返回缓存里保存的字节（即使源站已切换，也仍是旧缓存表示）。
                rep.hits += 1
                rep.state = "fresh"
                rep.cache_status_last = "HIT"
                cache_status = "HIT"
                rep.history.append({"at": now_iso(), "event": "hit", "version": rep.release_version})
                return self._edge_response(rep, origin, cache_status, conditional_etag)

            if rep is not None:
                # 缓存过期：向源站重新核验（摘要/ETag 未变则续期并继续用缓存字节）。
                if rep.etag == origin.etag or rep.decoded_sha256 == origin.decoded_sha256:
                    rep.cached_at = now
                    rep.expires_at = now + self.ttl
                    rep.state = "fresh"
                    rep.origin_decoded_sha256 = origin.decoded_sha256
                    rep.release_version = origin.release_version
                    rep.cache_status_last = "REVALIDATED"
                    cache_status = "REVALIDATED"
                    rep.history.append({"at": now_iso(), "event": "revalidated-unchanged",
                                        "version": origin.release_version})
                    return self._edge_response(rep, origin, cache_status, conditional_etag)
                # 源站表示已变化：用新源站字节替换失配缓存表示。
                cache_status = "UPDATED"
                rep = self._store(key, origin, now, cache_status, action="stale-replaced")
                return self._edge_response(rep, origin, cache_status, conditional_etag)

            # 无缓存表示：回源并写入缓存。
            rep = self._store(key, origin, now, cache_status, action="miss")
            return self._edge_response(rep, origin, cache_status, conditional_etag)

    def _media_type_for(self, path: str) -> str:
        return MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")

    def _edge_response(
        self,
        rep: CacheRepresentation,
        origin: OriginRepresentation,
        cache_status: str,
        conditional_etag: str | None,
    ) -> EdgeResponse:
        """根据缓存表示构造响应；诊断头同时给出“缓存实际摘要”和“源站当前摘要”。"""
        if conditional_etag and conditional_etag == rep.etag:
            return EdgeResponse(status_code=304, body=b"", headers=self._headers_for(
                rep, origin, cache_status, body_etag=rep.etag),
                cache_status=cache_status, encoding=rep.encoding, path=rep.path)

        headers = self._headers_for(rep, origin, cache_status, body_etag=rep.etag)
        return EdgeResponse(
            status_code=200, body=rep.wire, headers=headers,
            cache_status=cache_status, encoding=rep.encoding, path=rep.path,
        )

    def _headers_for(
        self,
        rep: CacheRepresentation,
        origin: OriginRepresentation,
        cache_status: str,
        *,
        body_etag: str,
    ) -> dict[str, str]:
        media_type = self._media_type_for(rep.path)
        if rep.encoding == "gzip":
            headers = {
                "Content-Type": media_type,
                "Content-Encoding": "gzip",
            }
        else:
            headers = {"Content-Type": media_type}
        headers.update({
            "ETag": body_etag,
            "Last-Modified": formatdate(rep.last_modified, usegmt=True) if rep.last_modified else "",
            "Cache-Control": f"max-age={self.ttl}",
            "Vary": "Accept-Encoding",
            "X-Cache": cache_status,
            "X-Edge-Id": self.edge_id,
            "X-Encoding-Negotiated": rep.encoding,
            # 下游（浏览器/验收）实际收到并解码后的字节摘要——以缓存表示为准。
            "X-Wire-SHA256": rep.wire_sha256,
            "X-Decoded-SHA256": rep.decoded_sha256,
            # 源站此刻的权威摘要：用于区分“源站正确、缓存仍错误”。
            "X-Origin-Decoded-SHA256": origin.decoded_sha256,
            "X-Release-Version": rep.release_version or "",
            "Age": str(max(0, int(time.time() - rep.cached_at))),
        })
        return {k: v for k, v in headers.items() if v != ""}

    def _store(self, key: tuple[str, str], origin: OriginRepresentation, now: float,
               cache_status: str, *, action: str) -> CacheRepresentation:
        rep = CacheRepresentation(
            path=origin.path, encoding=origin.encoding,
            wire_sha256=origin.wire_sha256, decoded_sha256=origin.decoded_sha256,
            etag=origin.etag, last_modified=origin.last_modified,
            cached_at=now, expires_at=now + self.ttl, ttl=self.ttl,
            state="fresh", cache_status_last=cache_status,
            origin_decoded_sha256=origin.decoded_sha256,
            release_version=origin.release_version,
            history=[{"at": now_iso(), "event": action, "version": origin.release_version,
                      "decoded_sha": origin.decoded_sha256[:12]}],
            wire=origin.wire,
        )
        self._cache[key] = rep
        return rep

    # ------------------------------------------------------------------ 控制
    def list_cache(self) -> list[dict[str, Any]]:
        with self._lock:
            return [rep.to_dict() for rep in sorted(self._cache.values(), key=lambda r: (r.path, r.encoding))]

    def purge(self, path: str | None = None, encoding: str | None = None) -> dict[str, Any]:
        with self._lock:
            removed: list[str] = []
            for key in list(self._cache.keys()):
                p, enc = key
                if path is not None and p != path:
                    continue
                if encoding is not None and enc != encoding:
                    continue
                self._cache.pop(key, None)
                removed.append(f"{p}#{enc}")
            return {"edge_id": self.edge_id, "purged": removed, "removed": len(removed)}

    def revalidate(self, path: str | None = None, encoding: str | None = None) -> dict[str, Any]:
        """强制向源站重新核验并刷新匹配的缓存表示。"""
        with self._lock:
            if path is not None:
                encodings = [encoding] if encoding else ["identity", "gzip", "deflate", "br"]
                targets: list[tuple[str, str]] = [(path, enc) for enc in encodings]
            else:
                targets = [
                    key for key in self._cache.keys()
                    if encoding is None or key[1] == encoding
                ]
            refreshed: list[dict[str, Any]] = []
            for key in targets:
                p, enc = key
                origin = self.origin_representation(p, enc)
                if origin is None:
                    continue
                now = time.time()
                rep = self._store(key, origin, now, "REVALIDATED", action="manual-revalidate")
                refreshed.append(rep.to_dict())
            return {"edge_id": self.edge_id, "revalidated": refreshed, "count": len(refreshed)}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


#: 进程内边缘注册表：主应用挂载的 /delivery/edges/{edge_id}/... 共用。
EDGE_REGISTRY: dict[str, DeliveryEdge] = {}
_REGISTRY_LOCK = threading.RLock()


def register_edge(edge_id: str, root: str | Path, *, ttl: int = 60) -> DeliveryEdge:
    with _REGISTRY_LOCK:
        edge = DeliveryEdge(edge_id, root, ttl=ttl)
        EDGE_REGISTRY[edge_id] = edge
        return edge


def get_edge(edge_id: str) -> DeliveryEdge | None:
    with _REGISTRY_LOCK:
        return EDGE_REGISTRY.get(edge_id)
