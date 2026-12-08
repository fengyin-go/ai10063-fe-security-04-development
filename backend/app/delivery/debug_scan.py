"""调试源码特征扫描。

放行红线：浏览器实际收到的任一响应（普通或压缩解压后）都不得包含调试源码。
扫描结果只记录特征码、字节偏移与资产/编码，不保存、不回显命中的正文片段，
满足“错误应指出资产和编码，禁止回显文件正文”。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import re
from pathlib import Path

#: 正文特征：(特征码, 正则)。刻意覆盖常见调试残留与本任务约定的内部标记。
CONTENT_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("source_map_reference", re.compile(rb"sourceMappingURL\s*=", re.IGNORECASE)),
    ("source_map_reference", re.compile(rb"sourcemappingurl", re.IGNORECASE)),
    ("debugger_statement", re.compile(rb"(?<![\w$.])debugger\s*(?:;|$)", re.MULTILINE)),
    ("debug_global_marker", re.compile(rb"__(?:DEBUG|DEBUG_SOURCE|DEBUG_BUILD|DEBUG_ONLY|INTERNAL_DEBUG|DEV_DEBUG)__")),
    ("debug_sentinel", re.compile(rb"S11[-_ ]?DEBUG|DEBUG[-_ ]?SOURCE[-_ ]?MARKER", re.IGNORECASE)),
    ("debug_chinese_marker", re.compile("(?:内部调试|调试源码|调试专用|仅供调试|调试版本|开发调试用)".encode("utf-8"))),
    ("source_map_payload", re.compile(rb'^\s*[\{\[]\s*"version"\s*:\s*3\s*[,}]', re.MULTILINE)),
    ("debug_api", re.compile(rb"(?:console\.(?:debug|trace)|window\.__DEBUG__|globalThis\.__DEBUG)")),
)

#: 路径层面即属于内部调试资料的命名（这类文件根本不应进入公开候选清单）。
DEBUG_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|/)debug(?:/|$)", re.IGNORECASE),
    re.compile(r"\.debug\.(?:js|mjs|css|html?|ts|map)$", re.IGNORECASE),
    re.compile(r"\.js\.map$|\.css\.map$|\.mjs\.map$", re.IGNORECASE),
    re.compile(r"(?:^|/)internal[-_]?debug(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)debug[-_]?materials?(?:/|$)", re.IGNORECASE),
)


@dataclass(frozen=True)
class DebugFinding:
    code: str
    detail: str
    offset: int | None = None
    via_path: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def is_debug_path(path: str) -> bool:
    """资产相对路径是否按命名规则属于内部调试资料。"""
    normalized = path.replace("\\", "/")
    return any(pattern.search(normalized) for pattern in DEBUG_PATH_PATTERNS)


def scan_debug_bytes(data: bytes, path: str = "") -> list[DebugFinding]:
    """扫描一段（通常是解压后的）响应正文，返回调试特征列表（不含正文片段）。"""
    findings: list[DebugFinding] = []
    if path and is_debug_path(path):
        findings.append(DebugFinding(
            code="debug_asset_path",
            detail="资产路径属于内部调试资料命名，不得作为公开静态资源放行",
            via_path=True,
        ))
    seen: set[str] = set()
    for code, pattern in CONTENT_PATTERNS:
        match = pattern.search(data or b"")
        if match and code not in seen:
            seen.add(code)
            findings.append(DebugFinding(
                code=code,
                detail=_human_detail(code),
                offset=match.start(),
            ))
    return findings


def _human_detail(code: str) -> str:
    return {
        "source_map_reference": "响应正文包含 sourceMappingURL 调试源码映射引用",
        "debugger_statement": "响应正文包含 debugger 调试语句",
        "debug_global_marker": "响应正文包含调试全局标记",
        "debug_sentinel": "响应正文包含调试源码哨兵标记",
        "debug_chinese_marker": "响应正文包含内部调试资料标记文字",
        "source_map_payload": "响应正文本身是 Source Map 调试资料",
        "debug_api": "响应正文包含调试专用 API 调用",
        "debug_asset_path": "资产路径属于内部调试资料",
    }.get(code, "响应正文包含调试源码特征")


def scan_debug_file(path: str | Path, asset_path: str = "") -> list[DebugFinding]:
    """扫描磁盘文件（用于候选盘点时核对调试资料对应关系）。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    return scan_debug_bytes(data, asset_path or str(path))
