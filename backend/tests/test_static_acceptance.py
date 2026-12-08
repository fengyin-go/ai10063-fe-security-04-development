"""静态交付验收测试：双编码比对、调试红线、缓存失配、回滚单状态机与 HTTP 闸门。

这些测试只依赖标准库 + FastAPI/httpx（TestClient），并在本机随机端口启动
真实的内容协商边缘线程，验收引擎通过真实 HTTP 取字节，而非直接调用内部函数。
"""
from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path

import pytest

from app.delivery.codec import digest_bytes, gzip_bytes
from app.delivery.edge_server import build_server
from app.delivery.fixtures import build_demo_tree
from app.delivery.manifest import inventory_root
from app.delivery.workflow import AcceptanceWorkflow


@pytest.fixture
def edge_start():
    servers = []

    def start(root: str | Path, ttl: int = 300):
        server = build_server(str(root), host="127.0.0.1", port=0, ttl=ttl)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_fixture_tree_has_plain_gz_manifest_and_debug_materials(tmp_path):
    info = build_demo_tree(tmp_path / "release")
    spec = inventory_root(info["v3"]["dir"], version="V3.0")
    assert set(spec.asset_paths) == {"index.html", "desk.css", "main.js", "client.js"}
    main = next(a for a in spec.assets if a.path == "main.js")
    assert main.observed_version == "V3.0"
    assert main.copies["gzip"].exists
    assert main.copies["gzip"].matches_plain is True
    assert spec.manifest is not None and len(spec.manifest.assets) == 4
    assert any(m["path"] == "internal-debug/main.debug.js" for m in spec.debug_materials)


def test_good_candidate_passes_and_stale_gz_swap_blocks_release(tmp_path, edge_start):
    info = build_demo_tree(tmp_path / "rel")
    server, base = edge_start(info["stage"])
    wf = AcceptanceWorkflow(tmp_path / "wf1.sqlite3")
    cand = wf.register_candidate({
        "version": "V3.0", "root": info["v3"]["dir"], "base_url": base,
    })
    report = wf.verify_candidate(cand["cid"])
    assert report["ok"] is True
    assert report["summary"]["failed_entries"] == 0

    # 人为把压缩副本换成前一版的无害测试文件。
    shutil.copyfile(info["legacy_gz"], Path(info["stage"]) / "main.js.gz")
    server.edge.purge("main.js", "gzip")

    bad = wf.verify_candidate(cand["cid"])
    assert bad["ok"] is False
    mismatch = next(
        e for e in bad["errors"]
        if e["asset"] == "main.js" and e["encoding"] == "gzip"
        and e["code"] == "decoded_digest_mismatch"
    )
    assert "main.js" in mismatch["message"]
    assert "压缩" in mismatch["message"]
    # 禁止回显文件正文：唯一正文哨兵不得出现在报告里。
    assert info["legacy_token"] not in json.dumps(bad, ensure_ascii=False)

    blocked = wf.release_candidate(cand["cid"])
    assert blocked["ok"] is False and blocked["released"] is False

    # 恢复正确副本后重新通过。
    shutil.copyfile(Path(info["v3"]["dir"]) / "main.js.gz", Path(info["stage"]) / "main.js.gz")
    server.edge.purge("main.js", "gzip")
    assert wf.verify_candidate(cand["cid"])["ok"] is True


def test_debug_source_inside_compressed_response_is_rejected(tmp_path, edge_start):
    root = tmp_path / "dbg-only"
    root.mkdir()
    clean = b"// @release-version: V9.0\nexport const ok = 1;\n"
    (root / "app.js").write_bytes(clean)
    secret_debug = (
        b'const SECRET_DEBUG_TOKEN_xyz = 1;\n'
        b'//# sourceMappingURL=app.js.map\n'
        b'function f(){ debugger; }\n'
    )
    (root / "app.js.gz").write_bytes(gzip_bytes(secret_debug))
    (root / "license-manifest.json").write_text(json.dumps({
        "version": "V9.0",
        "assets": [{"path": "app.js", "sha256": digest_bytes(clean), "license": "MIT", "public": True}],
    }), encoding="utf-8")

    _server, base = edge_start(root)
    wf = AcceptanceWorkflow(tmp_path / "wf2.sqlite3")
    cand = wf.register_candidate({
        "version": "V9.0", "root": str(root), "base_url": base, "assets": ["app.js"],
    })
    report = wf.verify_candidate(cand["cid"])
    gzip_entry = next(e for e in report["entries"] if e["encoding"] == "gzip")
    assert gzip_entry["ok"] is False
    assert "debug_source_in_response" in [r["code"] for r in gzip_entry["reasons"]]
    assert any(
        e["code"] == "debug_source_in_response" and e["encoding"] == "gzip"
        for e in report["errors"]
    )
    assert "SECRET_DEBUG_TOKEN_xyz" not in json.dumps(report, ensure_ascii=False)
    assert wf.release_candidate(cand["cid"])["ok"] is False


def test_rollback_cache_conflict_late_receipt_does_not_clear_pending(tmp_path, edge_start):
    info = build_demo_tree(tmp_path / "rb")
    d2 = info["v2"]["digests"]["main.js"]
    d3 = info["v3"]["digests"]["main.js"]
    server, base = edge_start(info["v3"]["dir"], ttl=300)
    wf = AcceptanceWorkflow(tmp_path / "wf3.sqlite3")
    old_cand = wf.register_candidate({"version": "V2.0", "root": info["v2"]["dir"]})

    ticket = wf.create_ticket({
        "from_version": "V3.0", "to_version": "V2.0",
        "base_url": base, "approved_candidate_cid": old_cand["cid"], "assets": ["main.js"],
    })
    tid1 = ticket["tid"]

    # 源站仍是新版时探测：失配并预热缓存。
    probed = wf.probe_ticket(tid1)
    gz = next(e for e in probed["entries"] if e["encoding"] == "gzip")
    assert gz["state"] == "mismatch" and gz["observed_version"] == "V3.0"

    # 源站恢复旧版，缓存仍给新版：摘要必须能区分二者。
    server.edge.set_root(info["v2"]["dir"])
    again = wf.probe_ticket(tid1)
    gz = next(e for e in again["entries"] if e["encoding"] == "gzip")
    assert gz["state"] == "mismatch"
    assert gz["origin_correct"] == 1
    assert gz["origin_decoded_sha256"] == d2
    assert gz["decoded_sha256"] == d3

    # 清空缓存 → 两入口确认旧版 → 完成第一轮回滚并签发回执。
    server.edge.purge()
    verified = wf.probe_ticket(tid1)
    assert all(e["state"] == "verified" and e["observed_version"] == "V2.0"
               for e in verified["entries"])
    done1 = wf.complete_ticket(tid1)
    assert done1["ok"] is True and done1["ticket"]["status"] == "completed"
    rid1 = done1["receipt"]["rid"]

    # 第二轮：压缩缓存被重新毒化为 V3，源站停在 V2。
    server.edge.set_root(info["v3"]["dir"])
    server.edge.revalidate(encoding="gzip")
    server.edge.set_root(info["v2"]["dir"])
    ticket2 = wf.create_ticket({
        "from_version": "V3.0", "to_version": "V2.0",
        "base_url": base, "approved_candidate_cid": old_cand["cid"], "assets": ["main.js"],
    })
    tid2 = ticket2["tid"]

    # 上一轮成功回执迟到：可回查、可关联，但不能销项。
    late = wf.attach_late_receipt(tid2, {"receipt_id": rid1})
    assert late["ticket"]["late_receipts"] == [rid1]
    reopened = wf.get_ticket(tid2)
    assert reopened["status"] == "open"
    assert all(e["state"] == "pending" for e in reopened["entries"])

    current = wf.probe_ticket(tid2)
    by_enc = {e["encoding"]: e for e in current["entries"]}
    assert by_enc["identity"]["state"] == "verified"
    assert by_enc["identity"]["observed_version"] == "V2.0"
    assert by_enc["gzip"]["state"] == "mismatch"
    assert by_enc["gzip"]["observed_version"] == "V3.0"

    early = wf.complete_ticket(tid2)
    assert early["ok"] is False
    assert any(p["encoding"] == "gzip" for p in early["pending"])

    # 路径 B：绕过缓存取新鲜旧版 → 失配缓存重新核验 → 正常探测 → 完成。
    wf.probe_ticket(tid2, bypass_cache=True)
    server.edge.revalidate(encoding="gzip")
    wf.probe_ticket(tid2)
    done2 = wf.complete_ticket(tid2)
    assert done2["ok"] is True
    final = wf.get_ticket(tid2)
    assert final["status"] == "completed"
    assert all(e["state"] == "verified" for e in final["entries"])
    assert rid1 in final["late_receipts"]
    assert wf.get_receipt(rid1)["kind"] == "rollback_ok"


def test_http_api_and_release_action_gate(tmp_path, edge_start):
    httpx = pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from app.main import app

    info = build_demo_tree(tmp_path / "api")
    _server, base = edge_start(info["stage"])
    client = TestClient(app)

    health = client.get("/api/health")
    assert health.status_code == 200 and health.json()["ok"] is True

    created = client.post("/api/release_mgmt", json={"values": {
        "发布说明": "pytest 静态验收闸门", "审核人员": "验收员",
        "回退版本": "V2.0", "登记编号": "RELE-PY-GATE-1",
    }})
    rel_id = created.json()["entry"]["id"]

    provisioned = client.post("/api/release-accept/edges", json={
        "edge_id": "pyrel", "root": str(info["stage"]), "ttl": 60,
    }).json()
    assert provisioned["base_url"].endswith("/delivery/edges/pyrel")
    content = client.get("/delivery/edges/pyrel/main.js", headers={"Accept-Encoding": "identity"})
    assert content.status_code == 200
    assert content.headers["x-cache"] == "MISS"

    candidate = client.post("/api/release-accept/candidates", json={
        "release_id": rel_id, "version": "V3.0",
        "root": str(info["v3"]["dir"]), "base_url": base,
    }).json()["candidate"]
    cid = candidate["cid"]

    # 常规「确认发布」动作在双编码实测通过时放行。
    action_ok = client.post(f"/api/release_mgmt/{rel_id}/actions", json={"action": "确认发布"})
    assert action_ok.status_code == 200 and action_ok.json()["ok"] is True, action_ok.text

    # 替换压缩副本后，同一动作必须被静态验收闸门拒绝，错误指出资产与编码。
    shutil.copyfile(info["legacy_gz"], Path(info["stage"]) / "main.js.gz")
    _server.edge.purge("main.js", "gzip")
    action_bad = client.post(f"/api/release_mgmt/{rel_id}/actions", json={"action": "确认发布"})
    body = action_bad.json()
    assert body["ok"] is False
    assert "main.js" in body["message"] and "gzip" in body["message"]
    assert "LEGACY_HARMLESS_TEST_BODY_TOKEN" not in body["message"]

    # 验收失败期间健康检查依然可用。
    assert client.get("/api/health").json()["ok"] is True

    # 专门的放行接口在失败时返回 ok=false（房屋约定），不抛 5xx。
    release = client.post(f"/api/release-accept/candidates/{cid}/release", json={})
    assert release.status_code == 200 and release.json()["ok"] is False
    httpx  # 保持导入引用
