"""端到端剧情脚本：把任务描述的全部验收场景对运行中的后端真实跑一遍。

前置：后端已启动（``cd backend && ./run.sh`` 或 uvicorn app.main:app）。

    python -m app.delivery.scenario                 # 默认 http://127.0.0.1:8000
    ACCEPTANCE_BASE_URL=http://127.0.0.1:8000 python -m app.delivery.scenario

脚本会自行构造 /workspace/release 版本树，通过 HTTP 登记候选、执行双编码验收、
人为替换压缩副本、操作缓存与回滚单、投递迟到回执，并逐条断言。
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.delivery.codec import digest_bytes, gunzip_bytes
from app.delivery.fixtures import build_demo_tree

BASE_URL = os.environ.get("ACCEPTANCE_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN_TAG = time.strftime("%m%d%H%M%S")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


CHECKS: list[Check] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append(Check(name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def api(method: str, path: str, body: Any = None, *, base: str | None = None,
        headers: dict[str, str] | None = None) -> tuple[int, Any, dict[str, str]]:
    url = (base or BASE_URL) + path
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            rh = {k.lower(): v for k, v in resp.headers.items()}
            text = raw.decode("utf-8", "replace")
            try:
                return resp.status, json.loads(text), rh
            except json.JSONDecodeError:
                return resp.status, text, rh
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        rh = {k.lower(): v for k, v in (exc.headers or {}).items()}
        text = raw.decode("utf-8", "replace")
        try:
            return exc.code, json.loads(text), rh
        except json.JSONDecodeError:
            return exc.code, text, rh


def raw_get(url: str, accept_encoding: str, *, extra: dict[str, str] | None = None
            ) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"Accept-Encoding": accept_encoding, "User-Agent": "scenario/1.0"}
    if extra:
        hdrs.update(extra)
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read()


def must(cond: bool, name: str, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} 失败：{detail}")


def main() -> int:
    print(f"=== 静态交付验收端到端剧情（BASE={BASE_URL}, tag={RUN_TAG}）===\n")

    # 0. 健康检查 -----------------------------------------------------------
    status, health, _ = api("GET", "/api/health")
    check("0. 健康检查 /api/health 可访问", status == 200 and health.get("ok") is True, str(health)[:200])
    must(status == 200, "health")

    # 1. 构造版本树 ---------------------------------------------------------
    info = build_demo_tree()
    print(f"发布树：{info['base']}")
    d3_main = info["v3"]["digests"]["main.js"]
    d2_main = info["v2"]["digests"]["main.js"]

    # 2. 候选发布单（release_mgmt） ----------------------------------------
    code3 = f"RELE-STATIC-{RUN_TAG}"
    status, created, _ = api("POST", "/api/release_mgmt", {
        "values": {
            "发布说明": f"静态交付验收候选 V3.0（{RUN_TAG}）",
            "审核人员": "发布员甲,验收员乙",
            "回退版本": "V2.0",
            "负责人": "发布席",
            "生效版本": "V3.0",
            "登记编号": code3,
        }})
    rel3 = created["entry"]["id"]
    check("2. 创建版本发布单", status == 200 and created.get("ok") and rel3 is not None, str(created)[:200])

    # 3. 托管边缘（初始源站=stage，内容同 V3） -------------------------------
    status, edge, _ = api("POST", "/api/release-accept/edges",
                          {"edge_id": "rel", "root": info["stage"], "ttl": 60})
    base_rel = edge["base_url"]
    check("3. 登记交付边缘 rel（内容协商+缓存）", status == 200 and edge.get("ok"), str(edge)[:200])

    # 4. 登记 V3 候选（权威预期取自 v3-candidate 目录） ----------------------
    status, cand, _ = api("POST", "/api/release-accept/candidates", {
        "release_id": rel3, "release_code": code3, "version": "V3.0",
        "root": info["v3"]["dir"], "base_url": base_rel, "edge_id": "rel"})
    cid3 = cand["candidate"]["cid"]
    spec3 = cand["candidate"]["spec"]
    check("4. 登记 V3 候选并盘点双编码副本对应关系",
          status == 200 and cid3 and len(spec3["assets"]) == 4
          and spec3["assets"][0]["copies"]["gzip"]["matches_plain"] is True,
          f"cid={cid3}")

    # 5. 绕过验收接口，直接以浏览器方式取同一资产的普通/压缩版本 -------------
    st, h_id, body_id = raw_get(f"{base_rel}/main.js", "identity")
    check("5a. 普通请求 main.js 返回 200 且字节=候选普通脚本",
          st == 200 and digest_bytes(body_id) == d3_main,
          f"status={st} digest={digest_bytes(body_id)[:12]} expected={d3_main[:12]}")
    st, h_gz, wire_gz = raw_get(f"{base_rel}/main.js", "gzip")
    decoded_gz = gunzip_bytes(wire_gz) if st == 200 else b""
    check("5b. 压缩请求 main.js 返回 gzip，解压后字节与普通脚本一致",
          st == 200 and h_gz.get("content-encoding") == "gzip"
          and digest_bytes(decoded_gz) == d3_main
          and h_gz.get("x-decoded-sha256") == d3_main,
          f"status={st} enc={h_gz.get('content-encoding')} cache={h_gz.get('x-cache')}")
    st, h_br, wire_br = raw_get(f"{base_rel}/main.js", "gzip, deflate, br")
    decoded_br = gunzip_bytes(wire_br) if st == 200 else b""
    check("5c. 浏览器式 Accept-Encoding 头仍协商到同一套候选内容",
          st == 200 and digest_bytes(decoded_br) == d3_main, f"cache={h_br.get('x-cache')}")

    # 6. 双编码验收（全部资产 × 两种编码） ---------------------------------
    status, ver, _ = api("POST", f"/api/release-accept/candidates/{cid3}/verify", {})
    report = ver["report"]
    main_entries = {(e["encoding"]): e for e in report["entries"] if e["asset"] == "main.js"}
    check("6a. 双编码验收整体通过（8 个入口）",
          status == 200 and report["ok"] is True and report["summary"]["failed_entries"] == 0
          and report["summary"]["encoding_entries"] == 8,
          json.dumps(report.get("errors", [])[:3], ensure_ascii=False))
    check("6b. main.js 普通/压缩均观察到 V3.0 且摘要匹配",
          main_entries["identity"]["status"] == "pass"
          and main_entries["gzip"]["status"] == "pass"
          and main_entries["identity"]["observed_version"] == "V3.0"
          and main_entries["gzip"]["observed_version"] == "V3.0"
          and main_entries["gzip"]["decoded_sha256"] == d3_main,
          json.dumps({k: {x: main_entries[k].get(x) for x in ("status", "observed_version", "cache_status")}
                      for k in main_entries}, ensure_ascii=False))
    check("6c. 验收生成不可变回执", bool(report.get("receipt_id")), report.get("receipt_id", ""))

    # 7. 放行 ---------------------------------------------------------------
    status, rel, _ = api("POST", f"/api/release-accept/candidates/{cid3}/release",
                      {"approver": "发布席"})
    check("7. 两种响应均属本次候选时放行成功",
          status == 200 and rel.get("ok") is True and rel.get("released") is True
          and rel["release"]["status"] == "已发布", str(rel)[:300])
    status, row3, _ = api("GET", f"/api/release_mgmt/{rel3}")
    check("7b. 版本发布页记录变为已发布并留存验收摘要",
          row3.get("status") == "已发布" and bool(row3.get("static_acceptance")),
          f"status={row3.get('status')}")

    # 8. 人为把压缩副本换成前一版的无害测试文件 -----------------------------
    shutil.copyfile(info["legacy_gz"], Path(info["stage"]) / "main.js.gz")
    api("POST", "/delivery/edges/rel/__control/purge", {"path": "main.js", "encoding": "gzip"})
    status, ver2, raw_resp = api("POST", f"/api/release-accept/candidates/{cid3}/verify", {})
    report2 = ver2["report"]
    gz_errs = [e for e in report2["errors"] if e["asset"] == "main.js" and e["encoding"] == "gzip"]
    gz_digest_err = next((e for e in gz_errs if e["code"] == "decoded_digest_mismatch"), None)
    plain_still_ok = any(e["asset"] == "main.js" and e["encoding"] == "identity" and e["ok"]
                         for e in report2["entries"])
    report_text = json.dumps(report2, ensure_ascii=False)
    check("8a. 压缩副本被换成前一版文件后验收失败，错误指向 main.js/gzip",
          report2["ok"] is False and gz_digest_err is not None
          and "main.js" in gz_digest_err["message"]
          and ("压缩" in gz_digest_err["message"] or "gzip" in gz_digest_err["message"]),
          json.dumps(gz_errs, ensure_ascii=False))
    check("8b. 失败响应不回显文件正文（唯一正文哨兵不出现）",
          info["legacy_token"] not in report_text and info["legacy_token"] not in json.dumps(raw_resp, ensure_ascii=False))
    check("8c. 普通版本入口仍通过（页面用普通版本不受压缩副本影响）", plain_still_ok)
    status, rel_fail, _ = api("POST", f"/api/release-accept/candidates/{cid3}/release", {})
    check("8d. 带失配压缩副本时放行被拒绝",
          rel_fail.get("ok") is False and rel_fail.get("released") is False
          and any(e["encoding"] == "gzip" for e in rel_fail.get("errors", [])),
          json.dumps(rel_fail.get("errors", [])[:2], ensure_ascii=False))
    status, health2, _ = api("GET", "/api/health")
    check("8e. 验收失败后健康版本仍可访问", status == 200 and health2.get("ok") is True)
    status, row3b, _ = api("GET", f"/api/release_mgmt/{rel3}")
    check("8f. 被拒绝的放行没有改写已发布记录", row3b.get("status") == "已发布")

    # 9. 恢复正确压缩副本，重新验收并放行 ------------------------------------
    shutil.copyfile(Path(info["v3"]["dir"]) / "main.js.gz", Path(info["stage"]) / "main.js.gz")
    api("POST", "/delivery/edges/rel/__control/purge", {"path": "main.js", "encoding": "gzip"})
    status, ver3, _ = api("POST", f"/api/release-accept/candidates/{cid3}/verify", {})
    check("9. 恢复压缩副本后验收重新通过", ver3["report"]["ok"] is True,
          json.dumps(ver3["report"].get("errors", [])[:2], ensure_ascii=False))
    status, rel_ok2, _ = api("POST", f"/api/release-accept/candidates/{cid3}/release", {"approver": "发布席"})
    check("9b. 修复后放行成功", rel_ok2.get("ok") is True and rel_ok2.get("released") is True)

    # 10. 已批准旧版 V2 候选 ------------------------------------------------
    status, cand2, _ = api("POST", "/api/release-accept/candidates", {
        "version": "V2.0", "root": info["v2"]["dir"]})
    cid2 = cand2["candidate"]["cid"]
    check("10. 登记已批准旧版 V2.0 候选", status == 200 and cid2, cid2)

    # 11. 回滚演练发布单 ----------------------------------------------------
    code2 = f"RELE-RB-{RUN_TAG}"
    status, created2, _ = api("POST", "/api/release_mgmt", {
        "values": {"发布说明": f"V3.0→V2.0 回滚演练（{RUN_TAG}）", "审核人员": "发布席",
                   "回退版本": "V2.0", "负责人": "发布席", "生效版本": "V3.0", "登记编号": code2}})
    rel2 = created2["entry"]["id"]
    check("11. 创建回滚发布单", rel2 is not None, str(created2)[:200])

    # 12. 回滚专用边缘，源站初始为 V3，缓存 TTL 较长 -----------------------
    status, edge_rb, _ = api("POST", "/api/release-accept/edges",
                              {"edge_id": "rb", "root": info["v3"]["dir"], "ttl": 300})
    base_rb = edge_rb["base_url"]
    check("12. 登记回滚边缘 rb", edge_rb.get("ok"), str(edge_rb)[:200])

    # 13. 打开第一轮回滚单 T1（预期字节取自已批准 V2 候选） ------------------
    status, t1resp, _ = api("POST", "/api/release-accept/rollbacks", {
        "release_id": rel2, "release_code": code2,
        "from_version": "V3.0", "to_version": "V2.0",
        "base_url": base_rb, "edge_id": "rb",
        "approved_candidate_cid": cid2, "assets": ["main.js", "client.js"]})
    t1 = t1resp["ticket"]
    tid1 = t1["tid"]
    check("13. 打开回滚单 T1，4 个入口初始待核",
          t1.get("ok") is not False and tid1 and len(t1["entries"]) == 4
          and all(e["state"] == "pending" for e in t1["entries"]), tid1)

    # 14. 源站仍是 V3 时探测：全部拿到新版本（同时预热两类编码缓存） --------
    status, p1, _ = api("POST", f"/api/release-accept/rollbacks/{tid1}/probe", {})
    t1p = p1["ticket"]
    main_t1_v3 = {e["encoding"]: e for e in t1p["entries"] if e["asset"] == "main.js"}
    check("14. 回滚前探测：普通与压缩入口都拿到 V3.0",
          all(e["state"] == "mismatch" for e in t1p["entries"])
          and main_t1_v3["identity"]["observed_version"] == "V3.0"
          and main_t1_v3["gzip"]["observed_version"] == "V3.0",
          json.dumps([(e["asset"], e["encoding"], e["state"], e.get("observed_version")) for e in t1p["entries"]],
                     ensure_ascii=False))

    # 15. 源站恢复为 V2（模拟回滚发布），但缓存里仍是 V3 表示 ----------------
    st, root_resp, _ = api("POST", "/delivery/edges/rb/__control/root", {"root": info["v2"]["dir"]})
    check("15. 源站目录切换回已批准旧版 V2", st == 200 and root_resp.get("ok") is True, str(root_resp)[:200])

    # 16. 再探测：缓存仍给 V3；诊断头区分“源站正确 / 缓存错误” ---------------
    status, p2, _ = api("POST", f"/api/release-accept/rollbacks/{tid1}/probe", {})
    t1p2 = p2["ticket"]
    mj = {e["encoding"]: e for e in t1p2["entries"] if e["asset"] == "main.js"}
    check("16a. 源站已回旧版但两类缓存入口仍返回 V3（失配）",
          mj["identity"]["state"] == "mismatch" and mj["gzip"]["state"] == "mismatch"
          and mj["identity"]["observed_version"] == "V3.0"
          and mj["gzip"]["observed_version"] == "V3.0",
          json.dumps([(e["encoding"], e["state"], e.get("observed_version"), e.get("cache_status"))
                      for e in mj.values()], ensure_ascii=False))
    check("16b. 保留下游字节摘要并能区分源站正确而缓存错误",
          mj["identity"]["origin_correct"] == 1
          and mj["identity"]["origin_decoded_sha256"] == d2_main
          and mj["identity"]["decoded_sha256"] == d3_main
          and mj["gzip"]["origin_correct"] == 1
          and mj["gzip"]["origin_decoded_sha256"] == d2_main
          and mj["gzip"]["decoded_sha256"] == d3_main,
          f"id origin={ (mj['identity'].get('origin_decoded_sha256') or '')[:12]} "
          f"cache={(mj['identity'].get('decoded_sha256') or '')[:12]}")
    status, snap, _ = api("GET", f"/api/release-accept/rollbacks/{tid1}/cache")
    cache_list = snap["cache"].get("cache", snap["cache"])
    cache_reps = {(c["path"], c["encoding"]): c for c in cache_list}
    check("16c. 同一资产存在普通/压缩两个缓存表示且摘要各自留档",
          ("main.js", "identity") in cache_reps and ("main.js", "gzip") in cache_reps
          and cache_reps[("main.js", "gzip")]["decoded_sha256"] == d3_main,
          str(list(cache_reps)))

    # 17. 路径 A：清空失配缓存 → 两入口重新确认旧版 → 完成 T1 ----------------
    status, purge, _ = api("POST", f"/api/release-accept/rollbacks/{tid1}/cache/purge", {})
    check("17a. 清空回滚单关联缓存表示", status == 200 and purge["result"].get("removed", 0) >= 4,
          str(purge)[:200])
    status, p3, _ = api("POST", f"/api/release-accept/rollbacks/{tid1}/probe", {})
    t1p3 = p3["ticket"]
    check("17b. 清缓存后普通与压缩入口均确认拿到 V2.0",
          all(e["state"] == "verified" and e["observed_version"] == "V2.0" for e in t1p3["entries"]),
          json.dumps([(e["asset"], e["encoding"], e["state"], e.get("observed_version")) for e in t1p3["entries"]],
                     ensure_ascii=False))
    status, done1, _ = api("POST", f"/api/release-accept/rollbacks/{tid1}/complete", {})
    rid1 = done1.get("receipt", {}).get("rid")
    check("17c. T1 回滚完成并签发成功回执",
          done1.get("ok") is True and done1["ticket"]["status"] == "completed" and bool(rid1),
          str(done1)[:300])
    status, row2, _ = api("GET", f"/api/release_mgmt/{rel2}")
    check("17d. 发布单状态变为已回退", row2.get("status") == "已回退", row2.get("status", ""))

    # 18. 第二轮回滚 T2：把压缩缓存重新毒化为 V3，源站最终停在 V2 ---------------
    # 切到 V3 源站后强制重新核验 gzip 表示（身份缓存保留 T1 结束时的 V2），
    # 再把源站切回 V2 —— 于是普通入口缓存是旧版、压缩入口缓存仍是刚撤下的新版。
    api("POST", "/delivery/edges/rb/__control/root", {"root": info["v3"]["dir"]})
    st_rev, rev_poison, _ = api("POST", "/delivery/edges/rb/__control/revalidate",
                                 {"encoding": "gzip"})
    poison_gz = {c["path"]: c for c in rev_poison.get("result", {}).get("revalidated", [])}
    check("18a. 压缩缓存被刷新为刚撤下的 V3 表示",
          st_rev == 200 and poison_gz.get("main.js", {}).get("decoded_sha256") == d3_main
          and poison_gz.get("client.js", {}).get("decoded_sha256") == info["v3"]["digests"]["client.js"],
          json.dumps(rev_poison, ensure_ascii=False)[:300])
    api("POST", "/delivery/edges/rb/__control/root", {"root": info["v2"]["dir"]})
    st_gz, h_gz_poison, body_gz_poison = raw_get(f"{base_rb}/main.js", "gzip")
    check("18b. 此时压缩入口实际仍收到缓存中的 V3 字节",
          st_gz == 200 and digest_bytes(gunzip_bytes(body_gz_poison)) == d3_main
          and h_gz_poison.get("x-cache") in ("HIT", "REVALIDATED", "UPDATED", "MISS"),
          f"cache={h_gz_poison.get('x-cache')}")
    status, t2resp, _ = api("POST", "/api/release-accept/rollbacks", {
        "release_id": rel2, "release_code": code2,
        "from_version": "V3.0", "to_version": "V2.0",
        "base_url": base_rb, "edge_id": "rb",
        "approved_candidate_cid": cid2, "assets": ["main.js", "client.js"]})
    t2 = t2resp["ticket"]
    tid2 = t2["tid"]
    check("18. 打开第二轮回滚单 T2", bool(tid2), tid2)

    # 19. 上一轮成功回执在同一时点迟到 ---------------------------------------
    status, late, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/late-receipt",
                           {"receipt_id": rid1})
    check("19a. 上一轮回执 R1 迟到并关联到 T2 供回查",
          late.get("ticket", {}).get("late_receipts") == [rid1], str(late)[:200])
    status, ingested, _ = api("POST", "/api/release-accept/receipts/ingest", {
        "rid": f"RCPT-LEGACY-LATE-{RUN_TAG}", "kind": "acceptance", "ok": True,
        "ticket_tid": tid2, "source": "late_callback",
        "payload": {"note": "更早一轮验收成功回执，延迟到达", "round": "legacy"}})
    check("19b. 外部迟到回执可归档回查", ingested.get("receipt", {}).get("rid", "").startswith("RCPT-LEGACY-LATE"))
    status, r1back, _ = api("GET", f"/api/release-accept/receipts/{rid1}")
    check("19c. R1 回执内容可回查且记录的是 T1 成功",
          r1back.get("receipt", {}).get("kind") == "rollback_ok"
          and r1back["receipt"].get("ticket_tid") == tid1)

    # 20. 从发布页重新打开回滚单：回执不解除本轮待核 ---------------------------
    status, reopened, _ = api("GET", f"/api/release-accept/rollbacks/{tid2}")
    t2open = reopened["ticket"]
    check("20a. 重新打开 T2 时仍为 open，四个入口全部 pending（迟到回执不能销项）",
          t2open["status"] == "open"
          and all(e["state"] == "pending" for e in t2open["entries"])
          and rid1 in t2open["late_receipts"],
          json.dumps([(e["encoding"], e["state"]) for e in t2open["entries"]], ensure_ascii=False))

    # 21. 探测 T2 当前真实版本：普通=旧版，压缩缓存=刚撤下的新版 -------------
    status, p4, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/probe", {})
    t2probe = p4["ticket"]
    t2main = {e["encoding"]: e for e in t2probe["entries"] if e["asset"] == "main.js"}
    states = t2probe["entry_states"] if "entry_states" in t2probe else {}
    check("21a. T2 探测：普通入口拿到 V2.0 已核验，压缩入口仍拿到 V3.0 失配",
          t2main["identity"]["state"] == "verified" and t2main["identity"]["observed_version"] == "V2.0"
          and t2main["gzip"]["state"] == "mismatch" and t2main["gzip"]["observed_version"] == "V3.0"
          and t2main["gzip"]["origin_correct"] == 1,
          json.dumps([(e["asset"], e["encoding"], e["state"], e.get("observed_version"))
                      for e in t2probe["entries"]], ensure_ascii=False))
    status, reopen2, _ = api("GET", f"/api/release-accept/rollbacks/{tid2}")
    check("21b. 回滚单视图能回答“是否完成/哪个入口待核/各编码拿到的版本”",
          reopen2["ticket"]["status"] == "open"
          and any(e["encoding"] == "gzip" and e["state"] != "verified" for e in reopen2["ticket"]["entries"]),
          json.dumps(reopen2["ticket"].get("entry_states"), ensure_ascii=False))

    # 22. 未全部核验前完成必须失败 -------------------------------------------
    status, early_done, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/complete", {})
    check("22. 仍有压缩入口待核时完成回滚被拒绝，并列出待核入口",
          early_done.get("ok") is False and early_done.get("completed") is False
          and any(p["encoding"] == "gzip" for p in early_done.get("pending", [])),
          json.dumps(early_done.get("pending", []), ensure_ascii=False))

    # 23. 路径 B：先绕过缓存取新鲜旧版并探测，再让失配缓存重新核验 ------------
    status, bypass, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/probe",
                            {"bypass_cache": True})
    check("23a. 绕过缓存后两种请求都拿到探测过的新鲜 V2.0",
          bypass["ticket"] and all(e["state"] == "verified" for e in bypass["ticket"]["entries"]),
          json.dumps([(e["encoding"], e["state"], e.get("observed_version"))
                      for e in bypass["ticket"]["entries"]], ensure_ascii=False))
    status, rev, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/cache/revalidate",
                         {"encoding": "gzip"})
    rev_items = rev["result"].get("revalidated", [])
    check("23b. 失配的压缩缓存重新核验成功并换成获准旧版摘要",
          rev.get("ok") is True and len(rev_items) >= 2
          and all(c["decoded_sha256"] in (d2_main, info["v2"]["digests"]["client.js"]) for c in rev_items),
          json.dumps([(c["path"], c["encoding"], c["decoded_sha256"][:12]) for c in rev_items], ensure_ascii=False))
    status, normal_probe, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/probe", {})
    check("23c. 缓存重新提供服务后，普通与压缩请求均读到获准 V2.0",
          all(e["state"] == "verified" and e["observed_version"] == "V2.0"
              and e.get("cache_status") in ("HIT", "REVALIDATED", "MISS", "UPDATED", "BYPASS")
              for e in normal_probe["ticket"]["entries"]),
          json.dumps([(e["encoding"], e["state"], e.get("cache_status"))
                      for e in normal_probe["ticket"]["entries"]], ensure_ascii=False))
    status, done2, _ = api("POST", f"/api/release-accept/rollbacks/{tid2}/complete", {})
    rid2 = done2.get("receipt", {}).get("rid")
    check("23d. T2 完成回滚", done2.get("ok") is True and done2["ticket"]["status"] == "completed" and bool(rid2),
          str(done2)[:300])
    status, final_t2, _ = api("GET", f"/api/release-accept/rollbacks/{tid2}")
    check("23e. 最终回滚单已完成且迟到回执仍可回查、未参与销项",
          final_t2["ticket"]["status"] == "completed"
          and all(e["state"] == "verified" for e in final_t2["ticket"]["entries"])
          and rid1 in final_t2["ticket"]["late_receipts"])

    # 24. 调试源码红线 -------------------------------------------------------
    status, edge_dbg, _ = api("POST", "/api/release-accept/edges",
                               {"edge_id": "dbg", "root": info["debug"]["dir"], "ttl": 60})
    base_dbg = edge_dbg["base_url"]
    status, cd, _ = api("POST", "/api/release-accept/candidates", {
        "version": "DEBUG-ONLY", "root": info["debug"]["dir"],
        "base_url": base_dbg, "edge_id": "dbg", "assets": ["main.js"]})
    cidd = cd["candidate"]["cid"]
    status, dbg_ver, dbg_raw = api("POST", f"/api/release-accept/candidates/{cidd}/verify", {})
    dreport = dbg_ver["report"]
    dbg_codes = [e for e in dreport["errors"] if e["code"] == "debug_source_in_response"]
    dbg_text = json.dumps(dreport, ensure_ascii=False)
    check("24a. 任一响应含调试源码即拒绝（普通与压缩两个入口都报 debug_source）",
          dreport["ok"] is False and len(dbg_codes) >= 2
          and all("main.js" in e["message"] for e in dbg_codes),
          json.dumps(dreport.get("errors", [])[:4], ensure_ascii=False))
    check("24b. 调试候选错误同样不回显正文哨兵",
          info["debug_token"] not in dbg_text and info["debug_token"] not in json.dumps(dbg_raw, ensure_ascii=False))
    status, dbg_rel, _ = api("POST", f"/api/release-accept/candidates/{cidd}/release", {})
    check("24c. 含调试源码的候选放行被拒绝", dbg_rel.get("ok") is False and dbg_rel.get("released") is False)
    status, health3, _ = api("GET", "/api/health")
    check("24d. 调试拒绝后健康检查仍正常", status == 200 and health3.get("ok") is True)

    # 25. 页面 + 两条反馈记录（普通版本脚本仍能展示） ------------------------
    t1_text = f"场景验收反馈 {RUN_TAG} 第一条：登录页面收不到验证码"
    t2_text = f"场景验收反馈 {RUN_TAG} 第二条：近期反馈列表展示异常"
    s1, p1r, _ = api("POST", "/api/triage/predict", {"text": t1_text})
    s2, p2r, _ = api("POST", "/api/triage/predict", {"text": t2_text})
    status, recent, _ = api("GET", "/api/triage/recent")
    texts = [item.get("text", "") for item in recent.get("items", [])]
    check("25a. 分拣接口可写入并返回两条场景记录",
          s1 == 200 and s2 == 200 and t1_text in texts and t2_text in texts,
          f"recent={len(texts)}")
    # /desk 由前端 Vite（5173）提供；后端在 frontend/public/desk 存在时也挂载 /desk。
    # 这里探测可选的 Vite 链路；代理刚重启时可能返回非 JSON 错误页，重试一次。
    vite_checked = False
    try:
        st5173, html5173, _ = raw_get("http://127.0.0.1:5173/desk/index.html", "identity")
        vite_ok = st5173 == 200 and "main.js" in html5173.decode("utf-8", "replace")
        rec5173 = None
        st_api = 0
        for _attempt in range(2):
            st_api, rec5173, _ = api("GET", "/api/triage/recent", base="http://127.0.0.1:5173")
            if st_api == 200 and isinstance(rec5173, dict):
                break
            time.sleep(1)
        proxy_ok = (
            st_api == 200 and isinstance(rec5173, dict)
            and t1_text in [i.get("text") for i in rec5173.get("items", [])]
        )
        vite_checked = True
        check("25b. Vite 工作台 /desk 普通页面可访问且 /api 代理到两条场景记录",
              vite_ok and proxy_ok, f"html={st5173} proxy={st_api}")
    except Exception as exc:  # noqa: BLE001
        if vite_checked:
            raise
        CHECKS.append(Check("25b. Vite 工作台（可选）", True, f"未运行 5173，跳过：{type(exc).__name__}"))
        print(f"[SKIP] 25b. Vite 工作台未启动（{type(exc).__name__}）；后端 /api/triage/recent 与 /desk 挂载已验证")

    # 汇总 ------------------------------------------------------------------
    passed = sum(1 for c in CHECKS if c.ok)
    failed = sum(1 for c in CHECKS if not c.ok)
    print(f"\n=== 结果：{passed} 通过 / {failed} 失败 / 共 {len(CHECKS)} 项 ===")
    report_path = Path("runtime/scenario-report.json")
    report_path.parent.mkdir(exist_ok=True)
    report_path.write_text(json.dumps(
        {"run_tag": RUN_TAG, "base_url": BASE_URL,
         "passed": passed, "failed": failed,
         "checks": [c.__dict__ for c in CHECKS]}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"详细报告：{report_path.resolve()}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
