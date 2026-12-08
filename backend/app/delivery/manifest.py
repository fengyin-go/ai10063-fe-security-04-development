"""发布目录盘点与许可清单（license manifest）解析。

发布目录里同时存在三类材料，验收必须说清它们的对应关系：

1. 正常脚本/样式/页面（普通版，候选内容的唯一权威字节）；
2. 预生成的压缩副本（``<资产>.gz`` / ``<资产>.br``，解压后必须与普通版一致）；
3. 内部调试资料（``debug/``、``*.map``、``*.debug.js`` 等，只能留在内网，
   不得出现在浏览器实际收到的任一响应里）。

许可清单声明哪些资产允许公开、对应哪个摘要与许可证。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import json
from pathlib import Path
from typing import Any

from app.delivery.codec import digest_bytes, digest_file, extract_version, gunzip_bytes
from app.delivery.debug_scan import is_debug_path, scan_debug_bytes

#: 许可清单的常见文件名（按优先级探测）。
MANIFEST_NAMES: tuple[str, ...] = (
    "license-manifest.json",
    "license_manifest.json",
    "licenses.json",
    "LICENSES.json",
    "manifest.json",
    "许可清单.json",
)

#: 纳入盘点的公开文本资产扩展名。
ASSET_SUFFIXES: tuple[str, ...] = (
    ".js", ".mjs", ".cjs", ".css", ".html", ".htm", ".json", ".svg",
)

#: 压缩副本后缀。
COMPRESSED_SUFFIXES: dict[str, str] = {".gz": "gzip", ".br": "br", ".deflate": "deflate"}

#: 盘点时跳过的目录名。
SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache"}


@dataclass
class LicenseManifest:
    """许可清单的规范化视图。"""

    path: str | None
    version: str | None
    default_license: str | None
    assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    debug_materials: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def entry_for(self, asset_path: str) -> dict[str, Any] | None:
        """按相对路径查找清单条目，兼容 ``./`` 前缀与反斜杠。"""
        candidates = {asset_path.replace("\\", "/"), "./" + asset_path.replace("\\", "/")}
        for key, entry in self.assets.items():
            if key.replace("\\", "/") in candidates or "./" + key.replace("\\", "/") in candidates:
                return entry
        return None

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "version": self.version, "default_license": self.default_license,
                "assets": self.assets, "debug_materials": self.debug_materials}


def load_license_manifest(root: str | Path, *, explicit: str | dict[str, Any] | None = None) -> LicenseManifest | None:
    """从显式内容或发布目录中加载许可清单；找不到返回 None。"""
    if explicit is not None:
        raw = explicit if isinstance(explicit, dict) else json.loads(Path(explicit).read_text(encoding="utf-8"))
        return _normalize_manifest(raw, path=str(explicit) if isinstance(explicit, str) else None)
    root_path = Path(root)
    for name in MANIFEST_NAMES:
        candidate = root_path / name
        if candidate.is_file():
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            manifest = _normalize_manifest(raw, path=str(candidate))
            if manifest is not None:
                return manifest
    return None


def _normalize_manifest(raw: dict[str, Any], *, path: str | None) -> LicenseManifest:
    assets_raw = raw.get("assets") or raw.get("files") or raw.get("licenses") or {}
    assets: dict[str, dict[str, Any]] = {}
    if isinstance(assets_raw, dict):
        for key, value in assets_raw.items():
            if isinstance(value, dict):
                assets[key] = value
            else:
                assets[key] = {"sha256": str(value)}
    elif isinstance(assets_raw, list):
        for item in assets_raw:
            if isinstance(item, dict) and item.get("path"):
                assets[str(item["path"])] = item
    debug_materials = raw.get("debug_materials") or raw.get("debug") or []
    if isinstance(debug_materials, str):
        debug_materials = [debug_materials]
    return LicenseManifest(
        path=path,
        version=raw.get("version") or raw.get("release_version"),
        default_license=raw.get("license") or raw.get("default_license"),
        assets=assets,
        debug_materials=[str(item) for item in debug_materials],
        raw=raw,
    )


@dataclass
class CompressedCopy:
    encoding: str
    sidecar: str
    exists: bool
    wire_sha256: str | None = None
    decoded_sha256: str | None = None
    decode_error: str | None = None
    matches_plain: bool | None = None
    size: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AssetExpectation:
    """候选中单个资产的权威预期与本地副本对应关系。"""

    path: str
    plain_sha256: str
    plain_size: int
    observed_version: str | None
    license: str | None
    manifest_sha256: str | None
    manifest_public: bool | None
    manifest_match: bool | None
    debug_findings: list[dict[str, Any]]
    debug_path: bool
    copies: dict[str, CompressedCopy]

    def expected_decoded_sha(self, encoding: str) -> str:
        """验收某编码响应时应有的解码摘要：两种编码都必须等于候选普通版字节。"""
        return self.plain_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "plain_sha256": self.plain_sha256,
            "plain_size": self.plain_size,
            "observed_version": self.observed_version,
            "license": self.license,
            "manifest_sha256": self.manifest_sha256,
            "manifest_public": self.manifest_public,
            "manifest_match": self.manifest_match,
            "debug_findings": self.debug_findings,
            "debug_path": self.debug_path,
            "copies": {enc: copy.to_dict() for enc, copy in self.copies.items()},
        }


@dataclass
class CandidateSpec:
    """一次候选发布的完整静态交付预期。"""

    version: str | None
    root: str | None
    assets: list[AssetExpectation]
    manifest: LicenseManifest | None
    debug_materials: list[dict[str, Any]]
    fingerprint: str
    asset_paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "root": self.root,
            "fingerprint": self.fingerprint,
            "asset_paths": self.asset_paths,
            "manifest": self.manifest.to_dict() if self.manifest else None,
            "debug_materials": self.debug_materials,
            "assets": [asset.to_dict() for asset in self.assets],
        }


def _iter_asset_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        rel_parts = candidate.relative_to(root).parts
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel_parts[:-1]):
            continue
        name = candidate.name
        if name in MANIFEST_NAMES:
            continue
        rel_posix = str(candidate.relative_to(root)).replace("\\", "/")
        # 内部调试资料（debug/、internal-debug/、*.debug.js、*.map）不是公开资产。
        if is_debug_path(rel_posix) or name.endswith(".map"):
            continue
        if any(name.endswith(suffix) for suffix in COMPRESSED_SUFFIXES):
            continue
        if candidate.suffix.lower() in ASSET_SUFFIXES:
            files.append(candidate)
    return sorted(files, key=lambda p: str(p.relative_to(root)))


def inventory_root(
    root: str | Path,
    *,
    version: str | None = None,
    assets: list[str] | None = None,
    manifest: str | dict[str, Any] | None = None,
) -> CandidateSpec:
    """盘点发布目录，生成候选预期（含压缩副本对应关系与调试资料清单）。"""
    root_path = Path(root).resolve()
    license_manifest = load_license_manifest(root_path, explicit=manifest)

    if assets:
        asset_paths = [_normalize_relative(item) for item in assets]
        asset_files = [root_path / path for path in asset_paths]
    else:
        asset_files = _iter_asset_files(root_path)
        asset_paths = [str(path.relative_to(root_path)).replace("\\", "/") for path in asset_files]

    expectations: list[AssetExpectation] = []
    for path, file_path in zip(asset_paths, asset_files):
        if not file_path.is_file():
            # 显式指定但磁盘不存在：仍生成预期，验收时会以请求失败体现。
            expectations.append(_missing_asset(path, license_manifest))
            continue
        plain = file_path.read_bytes()
        plain_sha = digest_bytes(plain)
        detected_version = extract_version(plain) or version
        findings = [f.to_dict() for f in scan_debug_bytes(plain, path)]
        manifest_entry = license_manifest.entry_for(path) if license_manifest else None
        manifest_sha = manifest_entry.get("sha256") if manifest_entry else None
        manifest_public = manifest_entry.get("public", True) if manifest_entry else None
        manifest_match = (
            _digest_matches(manifest_sha, plain_sha)
            if manifest_sha else None
        )
        copies: dict[str, CompressedCopy] = {}
        for suffix, encoding in COMPRESSED_SUFFIXES.items():
            sidecar_path = Path(str(file_path) + suffix)
            copies[encoding] = _inspect_copy(sidecar_path, encoding, plain_sha)
        expectations.append(AssetExpectation(
            path=path,
            plain_sha256=plain_sha,
            plain_size=len(plain),
            observed_version=detected_version,
            license=(manifest_entry or {}).get("license") if manifest_entry else (
                license_manifest.default_license if license_manifest else None),
            manifest_sha256=manifest_sha,
            manifest_public=manifest_public,
            manifest_match=manifest_match,
            debug_findings=findings,
            debug_path=is_debug_path(path),
            copies=copies,
        ))

    debug_materials = _collect_debug_materials(root_path, license_manifest)
    fingerprint = _fingerprint(version, asset_paths, expectations, license_manifest, debug_materials)
    return CandidateSpec(
        version=version or (license_manifest.version if license_manifest else None),
        root=str(root_path),
        assets=expectations,
        manifest=license_manifest,
        debug_materials=debug_materials,
        fingerprint=fingerprint,
        asset_paths=asset_paths,
    )


def _inspect_copy(sidecar_path: Path, encoding: str, plain_sha: str) -> CompressedCopy:
    if not sidecar_path.is_file():
        return CompressedCopy(encoding=encoding, sidecar=str(sidecar_path), exists=False)
    wire = sidecar_path.read_bytes()
    wire_sha = digest_bytes(wire)
    try:
        if encoding == "gzip":
            decoded = gunzip_bytes(wire)
        elif encoding == "deflate":
            import zlib
            try:
                decoded = zlib.decompress(wire)
            except zlib.error:
                decoded = zlib.decompress(wire, -zlib.MAX_WBITS)
        else:
            import brotli  # type: ignore
            decoded = brotli.decompress(wire)
        decoded_sha = digest_bytes(decoded)
        return CompressedCopy(
            encoding=encoding, sidecar=str(sidecar_path), exists=True,
            wire_sha256=wire_sha, decoded_sha256=decoded_sha,
            matches_plain=(decoded_sha == plain_sha), size=len(wire),
        )
    except Exception as exc:  # 副本损坏或编码不可解
        return CompressedCopy(
            encoding=encoding, sidecar=str(sidecar_path), exists=True,
            wire_sha256=wire_sha, decode_error=f"{type(exc).__name__}: 压缩副本无法解码",
            matches_plain=False, size=len(wire),
        )


def _collect_debug_materials(root: Path, manifest: LicenseManifest | None) -> list[dict[str, Any]]:
    materials: list[dict[str, Any]] = []
    declared = set(manifest.debug_materials if manifest else [])
    for rel in sorted(declared):
        path = root / _normalize_relative(rel)
        materials.append({
            "path": _normalize_relative(rel), "declared": True,
            "exists": path.is_file(),
            "sha256": digest_file(path) if path.is_file() else None,
            "findings": [f.to_dict() for f in scan_debug_file_safe(path, rel)],
        })
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        rel = str(candidate.relative_to(root)).replace("\\", "/")
        if rel in declared:
            continue
        if is_debug_path(rel) or candidate.name.endswith(".map"):
            materials.append({
                "path": rel, "declared": False, "exists": True,
                "sha256": digest_file(candidate),
                "findings": [f.to_dict() for f in scan_debug_file_safe(candidate, rel)],
            })
    # 去重并保持顺序
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in materials:
        if item["path"] in seen:
            continue
        seen.add(item["path"])
        unique.append(item)
    return unique


def scan_debug_file_safe(path: Path, asset_path: str):
    from app.delivery.debug_scan import scan_debug_file

    return scan_debug_file(path, asset_path)


def _missing_asset(path: str, manifest: LicenseManifest | None) -> AssetExpectation:
    entry = manifest.entry_for(path) if manifest else None
    return AssetExpectation(
        path=path, plain_sha256="", plain_size=0, observed_version=None,
        license=(entry or {}).get("license") if entry else None,
        manifest_sha256=(entry or {}).get("sha256"), manifest_public=(entry or {}).get("public", True),
        manifest_match=None, debug_findings=[], debug_path=is_debug_path(path), copies={},
    )


def _normalize_relative(path: str) -> str:
    text = str(path).replace("\\", "/").lstrip("/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _digest_matches(expected: str | None, actual: str) -> bool | None:
    if not expected:
        return None
    expected = expected.strip().lower()
    if len(expected) == 64:
        return expected == actual
    # 允许清单只写摘要前缀
    return actual.startswith(expected)


def _fingerprint(
    version: str | None,
    asset_paths: list[str],
    assets: list[AssetExpectation],
    manifest: LicenseManifest | None,
    debug_materials: list[dict[str, Any]],
) -> str:
    payload = {
        "version": version,
        "assets": [
            {
                "path": a.path,
                "plain": a.plain_sha256,
                "gzip_decoded": a.copies.get("gzip").decoded_sha256 if "gzip" in a.copies else None,
                "br_decoded": a.copies.get("br").decoded_sha256 if "br" in a.copies else None,
            }
            for a in assets
        ],
        "manifest": digest_bytes(json.dumps(manifest.raw if manifest else {}, sort_keys=True, ensure_ascii=False).encode()),
        "debug_materials": sorted(item["path"] for item in debug_materials),
    }
    return digest_bytes(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode())
