"""本地演示发布目录构造器。

生成一套可复现“静态交付验收”全部剧情的发布树：

```
<base>/
  v2-approved/          已批准的旧版 V2.0（普通资产 + 正确 .gz 副本 + 许可清单 + 内部调试资料）
  v3-candidate/         本次候选 V3.0（同上，正文带版本标记）
  stage/                交付边缘当前源站（初始=V3，剧情中可切换/被替换副本）
  old-harmless/         前一版的无害测试文件及其 .gz（用于人为替换压缩副本）
  debug-candidate/      含调试源码的候选（用于红线拒绝验证）
```

素材取自仓库 ``frontend/public/desk`` 静态工作台（页面调用 /api/triage/recent
展示反馈记录），保证“正常脚本、压缩副本、内部调试资料”是同一套真实文件的对应关系。
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

from app.delivery.codec import digest_bytes, digest_file, gzip_bytes

DESK_ASSETS = ("index.html", "desk.css", "main.js", "client.js")

#: 内部调试资料内容（故意包含多种调试源码特征，且带唯一正文哨兵，便于断言不回显）。
DEBUG_MAIN_JS = """\
// 内部调试资料 / internal debug build —— 严禁随公开静态资源发布
// @release-version: DEBUG-ONLY
// # sourceMappingURL=main.js.map
const __DEBUG__ = true;
const DEBUG_SOURCE_MARKER_S11 = "DEBUG_SECRET_BODY_TOKEN_@@TOKEN@@";
function debugProbe() {
  debugger;
  console.debug("internal debug payload @@TOKEN@@");
  return __DEBUG__;
}
export { debugProbe };
"""

DEBUG_MAP_JSON = json.dumps({
    "version": 3,
    "sources": ["../src/main.ts", "debug.ts"],
    "names": ["debugProbe"],
    "mappings": "AAAA",
    "file": "main.js.map",
}, ensure_ascii=False, indent=2)

LEGACY_TEST_JS = """\
// 前一版保留的无害测试文件（V2-TEST），仅用于压缩副本失配演练
// @release-version: V2-TEST
export const legacyHarmlessTest = () => "legacy harmless test ok";
export const LEGACY_HARMLESS_TEST_BODY_TOKEN_@@TOKEN@@ = true;
"""


def _fill(template: str, token: str) -> str:
    return template.replace("@@TOKEN@@", token)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def desk_source_dir() -> Path:
    return repo_root() / "frontend" / "public" / "desk"


def _versioned_asset(name: str, data: bytes, version: str) -> bytes:
    """给每种文本资产加入可被验收提取的版本标记（仅写入发布树副本，不动源素材）。"""
    marker = version.encode("utf-8")
    if name.endswith(".js") or name.endswith(".mjs"):
        banner = f"// @release-version: {version}\n// 静态交付候选版本标记（验收据此核对入口实际版本）\n".encode("utf-8")
        return banner + data
    if name.endswith(".css"):
        banner = f"/* @release-version: {version} 静态交付候选版本标记 */\n".encode("utf-8")
        return banner + data
    if name.endswith(".html") or name.endswith(".htm"):
        comment = f'\n<!-- @release-version: {version} -->\n'.encode("utf-8")
        if b"<head>" in data:
            return data.replace(b"<head>", b"<head>" + comment, 1)
        return comment + data
    return data


def _write_gz_sidecars(directory: Path, assets: tuple[str, ...]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for name in assets:
        target = directory / name
        data = target.read_bytes()
        (directory / (name + ".gz")).write_bytes(gzip_bytes(data))
        digests[name] = digest_bytes(data)
    return digests


def _write_manifest(directory: Path, version: str, digests: dict[str, str],
                    debug_paths: list[str]) -> None:
    manifest = {
        "version": version,
        "license": "Apache-2.0",
        "generated_by": "app.delivery.fixtures",
        "assets": [
            {"path": name, "sha256": digests[name], "license": "Apache-2.0", "public": True}
            for name in digests
        ],
        "debug_materials": debug_paths,
        "note": "仅 assets 中列出的文件允许公开；internal-debug 下为内部调试资料，不得进入浏览器响应。",
    }
    (directory / "license-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_debug_materials(directory: Path, token: str) -> list[str]:
    debug_dir = directory / "internal-debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    (debug_dir / "main.debug.js").write_text(_fill(DEBUG_MAIN_JS, token), encoding="utf-8")
    (debug_dir / "main.js.map").write_text(DEBUG_MAP_JSON, encoding="utf-8")
    return ["internal-debug/main.debug.js", "internal-debug/main.js.map"]


def build_version_tree(target: Path, version: str, *, desk_dir: Path, token: str) -> dict[str, Any]:
    """构建一个完整版本目录（普通资产 + 正确 gz + 许可清单 + 调试资料）。"""
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    digests: dict[str, str] = {}
    for name in DESK_ASSETS:
        src = desk_dir / name
        data = _versioned_asset(name, src.read_bytes(), version)
        (target / name).write_bytes(data)
        digests[name] = digest_bytes(data)
    _write_gz_sidecars(target, DESK_ASSETS)
    debug_paths = _write_debug_materials(target, token)
    _write_manifest(target, version, digests, debug_paths)
    return {"dir": str(target), "version": version, "digests": digests, "debug": debug_paths}


def build_demo_tree(base: str | Path | None = None, *, token: str = "s11fixture"
                    ) -> dict[str, Any]:
    """构建整套剧情发布树，返回各关键路径与摘要。"""
    base_path = Path(base or os_environ_release_root()).resolve()
    base_path.mkdir(parents=True, exist_ok=True)
    desk_dir = desk_source_dir()
    if not desk_dir.is_dir():
        raise FileNotFoundError(f"未找到静态工作台素材目录：{desk_dir}")

    v2 = build_version_tree(base_path / "v2-approved", "V2.0", desk_dir=desk_dir, token=token + "-v2")
    v3 = build_version_tree(base_path / "v3-candidate", "V3.0", desk_dir=desk_dir, token=token + "-v3")
    dbg = build_version_tree(base_path / "debug-candidate", "DEBUG-ONLY", desk_dir=desk_dir, token=token)

    # debug-candidate 的 main.js 换成含调试源码的正文（压缩副本同步重算，
    # 保证“解压后的压缩响应”同样携带调试源码）。
    debug_main = _fill(DEBUG_MAIN_JS, token + "-plain").encode("utf-8")
    (base_path / "debug-candidate" / "main.js").write_bytes(debug_main)
    (base_path / "debug-candidate" / "main.js.gz").write_bytes(gzip_bytes(debug_main))
    # 清单里 main.js 摘要仍登记干净版本会额外触发清单不符；这里把清单同步为调试版摘要，
    # 使该候选专门验证“调试源码红线”而非摘要/清单问题。
    manifest_path = base_path / "debug-candidate" / "license-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in manifest["assets"]:
        if item["path"] == "main.js":
            item["sha256"] = digest_bytes(debug_main)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # stage：交付边缘初始源站，内容与 V3 候选一致。
    stage = base_path / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(base_path / "v3-candidate", stage)

    # old-harmless：前一版保留的无害测试文件 + 其压缩副本（人为替换 main.js.gz 用）。
    old_dir = base_path / "old-harmless"
    old_dir.mkdir(parents=True, exist_ok=True)
    legacy = _fill(LEGACY_TEST_JS, token + "-legacy").encode("utf-8")
    (old_dir / "legacy-main.test.js").write_bytes(legacy)
    (old_dir / "legacy-main.test.js.gz").write_bytes(gzip_bytes(legacy))

    return {
        "base": str(base_path),
        "v2": v2,
        "v3": v3,
        "debug": dbg,
        "stage": str(stage),
        "legacy_gz": str(old_dir / "legacy-main.test.js.gz"),
        "legacy_plain": str(old_dir / "legacy-main.test.js"),
        "legacy_token": f"LEGACY_HARMLESS_TEST_BODY_TOKEN_{token}-legacy",
        "debug_token": f"DEBUG_SECRET_BODY_TOKEN_{token}-plain",
    }


def os_environ_release_root() -> str:
    import os

    return os.environ.get("RELEASE_ROOT", str(repo_root() / "release"))


def main() -> None:
    parser = argparse.ArgumentParser(description="构建静态交付验收本地演示发布树")
    parser.add_argument("--base", default=None, help="发布树根目录（默认 /workspace/release 或 $RELEASE_ROOT）")
    args = parser.parse_args()
    info = build_demo_tree(args.base)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
