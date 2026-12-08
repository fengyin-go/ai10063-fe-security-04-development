"""双编码实测验收引擎。

对同一资产分别发起：

- 普通版请求：``Accept-Encoding: identity``，收到的就是原始脚本字节；
- 压缩版请求：``Accept-Encoding: gzip``，收到压缩副本线上字节，按
  ``Content-Encoding`` 解码后再与候选普通版摘要比对。

任一响应出现摘要失配、调试源码、许可清单不符或无法解码，整条验收不通过；
错误只携带资产路径、编码与特征码，绝不包含响应正文。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import json
from typing import Any
from urllib import error, request

from app.delivery.codec import (
    digest_bytes,
    digest_prefix,
    decode_wire,
    encoding_label,
    extract_version,
)
from app.delivery.debug_scan import DebugFinding, scan_debug_bytes
from app.delivery.manifest import AssetExpectation

BROWSER_USER_AGENT = "StaticDeliveryAcceptance/1.0 (+release-approval)"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FetchResult:
    url: str
    accept_encoding: str
    status_code: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    wire: bytes = b""
    error: str | None = None

    @property
    def ok_http(self) -> bool:
        return self.error is None and self.status_code is not None and 200 <= self.status_code < 400


def fetch_response(
    url: str,
    accept_encoding: str,
    *,
    timeout: float = 12.0,
    extra_headers: dict[str, str] | None = None,
) -> FetchResult:
    """发起一次浏览器式 GET（不做任何自动解压，解压由验收逻辑掌控）。"""
    headers = {
        "Accept-Encoding": accept_encoding,
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "*/*",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = request.Request(url, headers=headers, method="GET")
    try:
        with request.urlopen(req, timeout=timeout) as response:  # noqa: S310 - 验收目标由发布席登记
            wire = response.read()
            return FetchResult(
                url=url, accept_encoding=accept_encoding,
                status_code=response.status,
                headers={k.lower(): v for k, v in response.headers.items()},
                wire=wire,
            )
    except error.HTTPError as exc:
        return FetchResult(
            url=url, accept_encoding=accept_encoding,
            status_code=exc.code,
            headers={k.lower(): v for k, v in (exc.headers or {}).items()},
            wire=exc.read() or b"",
        )
    except (error.URLError, OSError, TimeoutError) as exc:
        return FetchResult(url=url, accept_encoding=accept_encoding, error=f"无法连接交付地址：{type(exc).__name__}")


@dataclass
class EntryResult:
    asset: str
    encoding: str
    ok: bool
    status: str
    checked_at: str
    http_status: int | None = None
    content_encoding: str | None = None
    requested_accept: str = ""
    wire_sha256: str | None = None
    decoded_sha256: str | None = None
    expected_sha256: str | None = None
    observed_version: str | None = None
    cache_status: str | None = None
    cache_headers: dict[str, str] = field(default_factory=dict)
    debug_codes: list[str] = field(default_factory=list)
    manifest_status: str | None = None
    license: str | None = None
    reasons: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["encoding_label"] = encoding_label(self.encoding)
        data["decoded_digest"] = digest_prefix(self.decoded_sha256)
        data["wire_digest"] = digest_prefix(self.wire_sha256)
        data["expected_digest"] = digest_prefix(self.expected_sha256)
        return data


@dataclass
class VerificationReport:
    ok: bool
    checked_at: str
    base_url: str
    fingerprint: str | None
    version: str | None
    entries: list[EntryResult]
    errors: list[dict[str, str]]
    summary: dict[str, int]
    require_manifest: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_at": self.checked_at,
            "base_url": self.base_url,
            "fingerprint": self.fingerprint,
            "version": self.version,
            "require_manifest": self.require_manifest,
            "summary": self.summary,
            "entries": [entry.to_dict() for entry in self.entries],
            "errors": self.errors,
        }


@dataclass
class VerifySpec:
    base_url: str
    assets: list[AssetExpectation]
    encodings: tuple[str, ...] = ("identity", "gzip")
    fingerprint: str | None = None
    version: str | None = None
    require_manifest: bool = True
    timeout: float = 12.0
    extra_headers: dict[str, str] | None = None


def join_url(base_url: str, asset_path: str) -> str:
    return base_url.rstrip("/") + "/" + asset_path.lstrip("/")


def verify_entry(
    asset: AssetExpectation,
    encoding: str,
    spec: VerifySpec,
) -> EntryResult:
    """核验单个资产在单个编码入口上的实际响应。"""
    checked_at = now_iso()
    label = encoding_label(encoding)
    accept = "identity" if encoding == "identity" else "gzip"
    url = join_url(spec.base_url, asset.path)
    fetched = fetch_response(url, accept, timeout=spec.timeout, extra_headers=spec.extra_headers)

    result = EntryResult(
        asset=asset.path, encoding=encoding, ok=False, status="pending",
        checked_at=checked_at, requested_accept=accept,
        license=asset.license,
        cache_headers=_cache_diagnostics(fetched.headers),
        cache_status=fetched.headers.get("x-cache"),
        content_encoding=fetched.headers.get("content-encoding"),
        http_status=fetched.status_code,
    )

    def reject(status: str, code: str, message: str) -> None:
        result.status = status
        result.reasons.append({"code": code, "message": message})

    if fetched.error:
        reject("unreachable", "delivery_unreachable",
               f"资产 {asset.path} 的{label}响应无法获取：{fetched.error}")
        return result
    if not fetched.ok_http:
        reject("http_error", f"http_{fetched.status_code}",
               f"资产 {asset.path} 的{label}响应返回 HTTP {fetched.status_code}，不属于本次候选交付")
        return result

    decoded: bytes | None = None
    try:
        decoded, used_encoding = decode_wire(fetched.wire, fetched.headers.get("content-encoding"), requested=encoding)
        result.content_encoding = used_encoding
    except ValueError as exc:
        reject("decode_error", "decode_failed",
               f"资产 {asset.path} 的{label}响应无法按 {encoding} 解码：{exc}")
        return result

    result.wire_sha256 = digest_bytes(fetched.wire)
    result.decoded_sha256 = digest_bytes(decoded)
    result.observed_version = extract_version(decoded)
    expected = asset.expected_decoded_sha(encoding) or None
    result.expected_sha256 = expected

    findings: list[DebugFinding] = scan_debug_bytes(decoded, asset.path)
    result.debug_codes = [f.code for f in findings]
    if findings:
        codes = "、".join(dict.fromkeys(f.code for f in findings))
        reject("debug_source", "debug_source_in_response",
               f"资产 {asset.path} 的{label}响应包含调试源码特征（{codes}），按发布红线拒绝放行")

    if expected:
        if result.decoded_sha256 != expected:
            reject("digest_mismatch", "decoded_digest_mismatch",
                   f"资产 {asset.path} 的{label}解码字节与本次候选不一致"
                   f"（期望 {digest_prefix(expected)}，实际 {digest_prefix(result.decoded_sha256)}），"
                   f"该编码入口拿到的不是本次候选内容")
    elif asset.plain_sha256:
        reject("expectation_missing", "no_candidate_digest",
               f"资产 {asset.path} 的{label}缺少候选摘要预期，无法确认归属")

    # 许可清单核对：以清单声明摘要比对“解码后实际字节”。
    manifest_status = _check_manifest(asset, result.decoded_sha256, spec.require_manifest)
    result.manifest_status = manifest_status
    if manifest_status == "missing":
        reject("manifest_missing", "license_manifest_missing",
               f"资产 {asset.path} 的{label}未在许可清单中登记，不允许作为公开内容放行")
    elif manifest_status == "mismatch":
        reject("manifest_mismatch", "license_manifest_hash_mismatch",
               f"资产 {asset.path} 的{label}解码字节与许可清单声明摘要不一致")
    elif manifest_status == "non_public":
        reject("manifest_non_public", "license_manifest_non_public",
               f"资产 {asset.path} 的{label}在许可清单中标记为非公开内容")

    result.ok = not result.reasons
    if result.ok:
        result.status = "pass"
    return result


def _check_manifest(asset: AssetExpectation, decoded_sha: str, require: bool) -> str | None:
    if asset.manifest_sha256:
        expected = asset.manifest_sha256.strip().lower()
        matched = expected == decoded_sha or decoded_sha.startswith(expected)
        return "match" if matched else "mismatch"
    if asset.license is not None or asset.manifest_public is not None:
        if asset.manifest_public is False:
            return "non_public"
        return "listed"
    return "missing" if require else None


def _cache_diagnostics(headers: dict[str, str]) -> dict[str, str]:
    keys = ("x-cache", "x-wire-sha256", "x-decoded-sha256", "x-origin-decoded-sha256",
            "x-release-version", "age", "etag", "cache-control", "last-modified", "vary")
    return {key: headers[key] for key in keys if key in headers}


def run_verification(spec: VerifySpec) -> VerificationReport:
    """执行完整验收：所有资产 × 所有编码，汇总为一份报告。"""
    entries: list[EntryResult] = []
    for asset in spec.assets:
        for encoding in spec.encodings:
            entries.append(verify_entry(asset, encoding, spec))

    errors: list[dict[str, str]] = []
    for entry in entries:
        if not entry.ok:
            for reason in entry.reasons:
                errors.append({
                    "asset": entry.asset,
                    "encoding": entry.encoding,
                    "encoding_label": encoding_label(entry.encoding),
                    "code": reason["code"],
                    "message": reason["message"],
                })

    summary = {
        "assets": len(spec.assets),
        "encoding_entries": len(entries),
        "passed_entries": sum(1 for e in entries if e.ok),
        "failed_entries": sum(1 for e in entries if not e.ok),
        "debug_entries": sum(1 for e in entries if e.debug_codes),
    }
    return VerificationReport(
        ok=not errors and bool(entries),
        checked_at=now_iso(),
        base_url=spec.base_url,
        fingerprint=spec.fingerprint,
        version=spec.version,
        entries=entries,
        errors=errors,
        summary=summary,
        require_manifest=spec.require_manifest,
    )


def report_to_json(report: VerificationReport) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False)
