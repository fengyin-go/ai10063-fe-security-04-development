"""字节摘要、压缩编解码与版本标记提取。

验收只相信“下游实际收到并解码后的字节”，因此所有比对都以 sha256 摘要表达，
错误信息里只出现资产路径、编码与摘要前缀，不回显文件正文。
"""
from __future__ import annotations

import gzip
import hashlib
import re
import zlib
from pathlib import Path
from typing import Any

#: 验收覆盖的两种编码：普通版（identity）与压缩版（gzip 副本）。
ENCODINGS: tuple[str, ...] = ("identity", "gzip")

ENCODING_LABELS: dict[str, str] = {
    "identity": "普通",
    "gzip": "压缩(gzip)",
    "deflate": "压缩(deflate)",
    "br": "压缩(brotli)",
}

#: 从脚本/样式正文里提取发布版本标记，用于回答“这个入口实际拿到的是哪一版”。
_VERSION_PATTERNS: tuple[re.Pattern[bytes], ...] = (
    re.compile(rb"@?release[-_ ]?version\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9._\-]{0,31})", re.I),
    re.compile(rb"RELEASE_VERSION\s*[:=]\s*[\"']([A-Za-z0-9][A-Za-z0-9._\-]{0,31})[\"']"),
    re.compile(rb"[\"']version[\"']\s*:\s*[\"']([A-Za-z0-9][A-Za-z0-9._\-]{0,31})[\"']"),
)


def digest_bytes(data: bytes) -> str:
    """返回字节的 sha256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def digest_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def digest_prefix(digest: str | None, length: int = 12) -> str:
    return (digest or "")[:length]


def gzip_bytes(data: bytes, *, mtime: int = 0, compresslevel: int = 9) -> bytes:
    """确定性 gzip 压缩（固定 mtime），保证同一内容的压缩副本摘要稳定。"""
    return gzip.compress(data, compresslevel=compresslevel, mtime=mtime)


def gunzip_bytes(data: bytes) -> bytes:
    """解压 gzip 字节；对裸 zlib/deflate 也做兼容尝试。"""
    try:
        return gzip.decompress(data)
    except (OSError, gzip.BadGzipFile):
        try:
            return zlib.decompress(data)
        except zlib.error:
            return zlib.decompress(data, -zlib.MAX_WBITS)


def decode_wire(data: bytes, content_encoding: str | None, requested: str = "") -> tuple[bytes, str | None]:
    """按响应头（或请求编码）解码线上字节，返回 (解码后字节, 实际使用的编码)。"""
    enc = (content_encoding or "").lower()
    if "gzip" in enc or (not enc and requested == "gzip" and data[:2] == b"\x1f\x8b"):
        return gunzip_bytes(data), "gzip"
    if "deflate" in enc:
        try:
            return zlib.decompress(data), "deflate"
        except zlib.error:
            return zlib.decompress(data, -zlib.MAX_WBITS), "deflate"
    if "br" in enc:
        try:
            import brotli  # type: ignore

            return brotli.decompress(data), "br"
        except Exception as exc:  # pragma: no cover - 环境未装 brotli 时给出明确错误
            raise ValueError("响应使用 brotli 编码但运行环境缺少 brotli 解码器") from exc
    return data, enc or "identity"


def encoding_label(encoding: str) -> str:
    """把机器编码名转成发布席可读的中文标签。"""
    return ENCODING_LABELS.get(encoding, encoding)


def extract_version(data: bytes) -> str | None:
    """从解码后的资产正文提取版本号；找不到返回 None。"""
    for pattern in _VERSION_PATTERNS:
        match = pattern.search(data[:200_000])
        if match:
            return match.group(1).decode("ascii", "ignore")
    return None


def short_observation(row: dict[str, Any]) -> dict[str, Any]:
    """把观测记录裁剪成前端/回执友好的结构（摘要只留前缀）。"""
    return {
        "asset": row.get("asset"),
        "encoding": row.get("encoding"),
        "encoding_label": encoding_label(str(row.get("encoding", "identity"))),
        "state": row.get("state") or row.get("status"),
        "observed_version": row.get("observed_version"),
        "decoded_sha256": row.get("decoded_sha256"),
        "decoded_digest": digest_prefix(row.get("decoded_sha256") if isinstance(row.get("decoded_sha256"), str) else None),
        "wire_sha256": row.get("wire_sha256"),
        "wire_digest": digest_prefix(row.get("wire_sha256") if isinstance(row.get("wire_sha256"), str) else None),
        "cache_status": row.get("cache_status"),
        "http_status": row.get("http_status"),
    }
