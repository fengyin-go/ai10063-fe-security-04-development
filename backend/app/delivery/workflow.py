"""静态交付验收工作流：候选登记、验收回执、回滚单与双入口待核状态。

持久化在独立 SQLite（``ACCEPTANCE_DB``，默认 ``runtime/acceptance.sqlite3``），
与业务模块仓库 ``workbench.sqlite3`` 分开。

关键不变量：

- 放行只认“本次候选当前的双编码实测报告”；
- 回执（含迟到的上一轮成功回执）是不可变记录，只供回查，
  永远不会把回滚单里 ``pending`` 的入口改成 ``verified``；
- 回滚单每个 (资产, 编码) 入口的状态只能由一次真实探测（probe）推进。
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
from urllib import error, request

from app.delivery.codec import digest_bytes
from app.delivery.edge import get_edge
from app.delivery.manifest import AssetExpectation, CandidateSpec, inventory_root
from app.delivery.verifier import VerifySpec, run_verification


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class WorkflowError(Exception):
    """资源不存在等可预期错误（路由层映射为 404）。"""


class AcceptanceWorkflow:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path or os.environ.get("ACCEPTANCE_DB", "runtime/acceptance.sqlite3"))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with closing(self._connect()) as db, db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # ------------------------------------------------------------- 编号工具
    def _next_code(self, table: str, column: str, prefix: str) -> str:
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT MAX(id) AS m FROM {table}").fetchone()
            next_id = (row["m"] or 0) + 1
        return f"{prefix}-{next_id:04d}"

    # ------------------------------------------------------------- 候选登记
    def register_candidate(self, data: dict[str, Any]) -> dict[str, Any]:
        spec = build_candidate_spec(data)
        cid = data.get("cid") or self._next_code("candidates", "cid", "CAND")
        created_at = now_iso()
        with self._lock, closing(self._connect()) as db, db:
            db.execute(
                """INSERT OR REPLACE INTO candidates
                   (cid, release_id, release_code, version, root, base_url, edge_id,
                    spec_json, fingerprint, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid, data.get("release_id"), data.get("release_code"), spec.version,
                    spec.root, data.get("base_url"), data.get("edge_id"),
                    json.dumps(spec.to_dict(), ensure_ascii=False), spec.fingerprint, created_at,
                ),
            )
            self._add_event(db, candidate_cid=cid, kind="candidate_registered",
                            message=f"登记候选 {cid}（版本 {spec.version or '未标注'}，资产 {len(spec.asset_paths)} 个）",
                            payload={"fingerprint": spec.fingerprint})
        return self.get_candidate(cid)  # type: ignore[return-value]

    def get_candidate(self, cid: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM candidates WHERE cid=?", (cid,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["spec"] = json.loads(result.pop("spec_json"))
            return result

    def list_candidates(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT cid, release_id, release_code, version, root, base_url, edge_id, fingerprint, created_at FROM candidates ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def _latest_candidate_for_release(self, release_id: int | None, release_code: str | None) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            if release_id is not None:
                row = db.execute("SELECT cid FROM candidates WHERE release_id=? ORDER BY id DESC LIMIT 1", (release_id,)).fetchone()
                if row:
                    return self.get_candidate(row["cid"])
            if release_code:
                row = db.execute("SELECT cid FROM candidates WHERE release_code=? ORDER BY id DESC LIMIT 1", (release_code,)).fetchone()
                if row:
                    return self.get_candidate(row["cid"])
        return None

    # ------------------------------------------------------------- 验收执行
    def verify_candidate(self, cid: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        candidate = self.get_candidate(cid)
        if candidate is None:
            raise WorkflowError(f"候选 {cid} 不存在")
        overrides = overrides or {}
        spec = spec_from_stored(candidate["spec"])
        base_url = overrides.get("base_url") or candidate.get("base_url")
        if not base_url:
            raise WorkflowError("缺少交付地址 base_url：登记候选或验收请求中必须提供")
        encodings = tuple(overrides.get("encodings") or ("identity", "gzip"))
        verify_spec = VerifySpec(
            base_url=base_url.rstrip("/"), assets=spec.assets, encodings=encodings,
            fingerprint=spec.fingerprint, version=spec.version,
            require_manifest=bool(overrides.get("require_manifest", True)),
            timeout=float(overrides.get("timeout", 12)),
            extra_headers=overrides.get("extra_headers"),
        )
        report = run_verification(verify_spec).to_dict()
        receipt = self._store_receipt(
            kind="acceptance", ok=report["ok"], payload=report,
            candidate_cid=cid, round=overrides.get("round"),
            release_id=candidate.get("release_id"),
        )
        report["receipt_id"] = receipt["rid"]
        self._add_event_simple(candidate_cid=cid, kind="acceptance_run",
                               message=f"执行双编码验收：{'通过' if report['ok'] else '拒绝'}（回执 {receipt['rid']}）",
                               payload={"ok": report["ok"], "errors": report["errors"][:10], "receipt": receipt["rid"]})
        return report

    def verify_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        """无状态/临时验收：直接给发布目录或资产预期 + base_url 即可实测。"""
        spec = build_candidate_spec(data)
        base_url = data.get("base_url")
        if not base_url:
            raise WorkflowError("缺少交付地址 base_url")
        encodings = tuple(data.get("encodings") or ("identity", "gzip"))
        verify_spec = VerifySpec(
            base_url=base_url.rstrip("/"), assets=spec.assets, encodings=encodings,
            fingerprint=spec.fingerprint, version=spec.version,
            require_manifest=bool(data.get("require_manifest", True)),
            timeout=float(data.get("timeout", 12)),
            extra_headers=data.get("extra_headers"),
        )
        report = run_verification(verify_spec).to_dict()
        receipt = self._store_receipt(
            kind="acceptance", ok=report["ok"], payload=report,
            candidate_cid=data.get("cid"), round=data.get("round"),
            release_id=data.get("release_id"),
        )
        report["receipt_id"] = receipt["rid"]
        return report

    # ------------------------------------------------------------- 放行
    def release_candidate(self, cid: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """放行前强制做一次新鲜双编码实测；通过才流转发布记录。"""
        data = data or {}
        candidate = self.get_candidate(cid)
        if candidate is None:
            raise WorkflowError(f"候选 {cid} 不存在")
        report = self.verify_candidate(cid, data)
        if not report["ok"]:
            return {
                "ok": False,
                "released": False,
                "message": "静态交付验收未通过，已拒绝本次放行；请按资产与编码修复后重新验收",
                "candidate_cid": cid,
                "report": report,
                "errors": report["errors"],
            }

        release_row = self._find_release_row(
            data.get("release_id") or candidate.get("release_id"),
            data.get("release_code") or candidate.get("release_code"),
        )
        summary = {
            "candidate_cid": cid,
            "receipt_id": report.get("receipt_id"),
            "fingerprint": report.get("fingerprint"),
            "checked_at": report.get("checked_at"),
            "approver": data.get("approver") or "发布席",
            "entries": [
                {"asset": e["asset"], "encoding": e["encoding"], "state": e["status"],
                 "observed_version": e.get("observed_version"),
                 "decoded_digest": e.get("decoded_digest"),
                 "cache_status": e.get("cache_status")}
                for e in report["entries"]
            ],
        }
        updated = None
        if release_row is not None:
            from app.services import service_for

            release_service = service_for("release_mgmt")
            updated = release_service.mark_static_released(release_row["id"], summary, data.get("approver"))
        receipt = self._store_receipt(
            kind="release", ok=True,
            payload={"candidate_cid": cid, "release": updated, "acceptance": summary, "report": report},
            candidate_cid=cid, release_id=(updated or release_row or {}).get("id") if (updated or release_row) else None,
        )
        self._add_event_simple(candidate_cid=cid, kind="release_approved",
                               message=f"候选 {cid} 双编码验收通过，发布已放行（回执 {receipt['rid']}）",
                               payload={"receipt": receipt["rid"], "release_id": (updated or {}).get("id")})
        return {
            "ok": True,
            "released": True,
            "message": "普通版与压缩版均确认属于本次候选且无调试源码，发布已放行",
            "candidate_cid": cid,
            "receipt": receipt,
            "receipt_id": receipt["rid"],
            "release": updated,
            "report": report,
        }

    def gate_release_action(self, release_id: int) -> tuple[bool, str, dict[str, Any] | None]:
        """供 release_mgmt 的「确认发布」行动作调用：有候选则必须新鲜验收通过。

        返回 (是否允许继续旧流转, 拒绝消息, 报告)。没有登记静态候选时返回 (True, "", None)，
        保留模块原有发布流程。
        """
        candidate = self._latest_candidate_for_release(release_id, None)
        if candidate is None:
            return True, "", None
        report = self.verify_candidate(candidate["cid"], {})
        if report["ok"]:
            return True, "", report
        first = report["errors"][0] if report["errors"] else {"message": "静态交付验收未通过"}
        messages = [f"{e['asset']}/{e['encoding_label']}：{e['message']}" for e in report["errors"][:4]]
        return False, "静态交付验收未通过，不能确认发布：" + "；".join(messages), report

    # ------------------------------------------------------------- 回执
    def _store_receipt(self, *, kind: str, ok: bool, payload: dict[str, Any],
                        rid: str | None = None, round: str | None = None,
                        release_id: int | None = None, ticket_tid: str | None = None,
                        candidate_cid: str | None = None, source: str = "workflow",
                        delivered_at: str | None = None) -> dict[str, Any]:
        receipt_id = rid or self._next_code("receipts", "rid", "RCPT")
        created_at = now_iso()
        with self._lock, closing(self._connect()) as db, db:
            db.execute(
                """INSERT OR IGNORE INTO receipts
                   (rid, kind, round, release_id, ticket_tid, candidate_cid, ok,
                    payload_json, source, created_at, delivered_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (receipt_id, kind, round, release_id, ticket_tid, candidate_cid,
                 1 if ok else 0, json.dumps(payload, ensure_ascii=False), source,
                 created_at, delivered_at),
            )
        return self.get_receipt(receipt_id)  # type: ignore[return-value]

    def ingest_receipt(self, data: dict[str, Any]) -> dict[str, Any]:
        """登记一张回执（可用于迟到的上一轮成功回执回查）。"""
        payload = data.get("payload") or data.get("receipt") or {}
        rid = data.get("rid") or payload.get("receipt_id") or self._next_code("receipts", "rid", "RCPT")
        receipt = self._store_receipt(
            kind=data.get("kind") or payload.get("kind") or "late_external",
            ok=bool(data.get("ok", payload.get("ok", True))),
            payload=payload if isinstance(payload, dict) else {"raw": str(payload)},
            rid=rid, round=data.get("round") or payload.get("round"),
            release_id=data.get("release_id"), ticket_tid=data.get("ticket_tid"),
            candidate_cid=data.get("candidate_cid"),
            source=data.get("source") or "late_callback",
            delivered_at=data.get("arrived_at") or now_iso(),
        )
        self._add_event_simple(tid=data.get("ticket_tid"), candidate_cid=data.get("candidate_cid"),
                               kind="receipt_arrived",
                               message=f"回执 {rid} 到达并归档，仅供回查，不改变任何待核入口",
                               payload={"rid": rid, "source": receipt.get("source")})
        return receipt  # type: ignore[return-value]

    def list_receipts(self, *, release_id: int | None = None, ticket_tid: str | None = None,
                      kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT rid, kind, round, release_id, ticket_tid, candidate_cid, ok, source, created_at, delivered_at FROM receipts WHERE 1=1"
        args: list[Any] = []
        if release_id is not None:
            sql += " AND release_id=?"; args.append(release_id)
        if ticket_tid:
            sql += " AND ticket_tid=?"; args.append(ticket_tid)
        if kind:
            sql += " AND kind=?"; args.append(kind)
        sql += " ORDER BY id DESC"
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def get_receipt(self, rid: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM receipts WHERE rid=?", (rid,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["payload"] = json.loads(result.pop("payload_json"))
            result["ok"] = bool(result["ok"])
            return result

    # ------------------------------------------------------------- 回滚单
    def create_ticket(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = data.get("tid") or self._next_code("tickets", "tid", "TICK")
        expected = self._resolve_expected(data)
        encodings = tuple(data.get("encodings") or ("identity", "gzip"))
        assets = data.get("assets") or list(expected.keys())
        if not assets:
            raise WorkflowError("回滚单必须指定至少一个资产（assets 或已批准旧版候选）")
        created_at = now_iso()
        with self._lock, closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO tickets
                   (tid, release_id, release_code, candidate_cid, from_version, to_version,
                    base_url, edge_id, expected_json, status, created_at, updated_at, late_receipts_json)
                   VALUES (?,?,?,?,?,?,?,?,?,'open',?,?, '[]')""",
                (tid, data.get("release_id"), data.get("release_code"),
                 data.get("candidate_cid") or data.get("approved_candidate_cid"),
                 data.get("from_version"), data.get("to_version"),
                 (data.get("base_url") or "").rstrip("/") or None, data.get("edge_id"),
                 json.dumps(expected, ensure_ascii=False), created_at, created_at),
            )
            for asset in assets:
                for encoding in encodings:
                    digest = expected.get(asset, {}).get(encoding) or expected.get(asset, {}).get("identity")
                    db.execute(
                        """INSERT OR IGNORE INTO ticket_entries
                           (tid, asset, encoding, state, expected_sha256)
                           VALUES (?,?,?,'pending',?)""",
                        (tid, asset, encoding, digest),
                    )
            self._add_event(db, tid=tid, kind="ticket_opened",
                            message=f"打开回滚单 {tid}：{data.get('from_version')} → {data.get('to_version')}，"
                                    f"待核入口 {len(assets) * len(encodings)} 个",
                            payload={"expected": expected})
        return self.get_ticket(tid)  # type: ignore[return-value]

    def _resolve_expected(self, data: dict[str, Any]) -> dict[str, dict[str, str]]:
        raw_expected = data.get("expected") or {}
        expected: dict[str, dict[str, str]] = {}
        for asset, value in raw_expected.items():
            if isinstance(value, str):
                expected[asset] = {"identity": value, "gzip": value}
            elif isinstance(value, dict):
                expected[asset] = {k: v for k, v in value.items() if v}
        candidate_cid = data.get("approved_candidate_cid") or data.get("candidate_cid")
        candidate = self.get_candidate(candidate_cid) if candidate_cid else None
        if candidate is None and data.get("to_version"):
            candidate = self._latest_candidate_for_version(data["to_version"])
        if candidate is not None:
            spec = spec_from_stored(candidate["spec"])
            for asset in spec.assets:
                expected.setdefault(asset.path, {
                    "identity": asset.plain_sha256,
                    "gzip": asset.plain_sha256,
                })
        return expected

    def _latest_candidate_for_version(self, version: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT cid FROM candidates WHERE version=? ORDER BY id DESC LIMIT 1", (version,)).fetchone()
            return self.get_candidate(row["cid"]) if row else None

    def get_ticket(self, tid: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM tickets WHERE tid=?", (tid,)).fetchone()
            if row is None:
                return None
            ticket = dict(row)
            ticket["expected"] = json.loads(ticket.pop("expected_json"))
            ticket["late_receipts"] = json.loads(ticket.pop("late_receipts_json") or "[]")
            entries = [dict(r) for r in db.execute(
                "SELECT * FROM ticket_entries WHERE tid=? ORDER BY asset, encoding", (tid,)).fetchall()]
            for entry in entries:
                entry["detail"] = json.loads(entry.pop("detail_json") or "null")
            ticket["entries"] = entries
            ticket["events"] = [dict(r) for r in db.execute(
                "SELECT kind, message, created_at FROM events WHERE tid=? ORDER BY id", (tid,)).fetchall()]
            return ticket

    def list_tickets(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT tid, release_id, release_code, candidate_cid, from_version, to_version, status, created_at, updated_at, completed_at FROM tickets ORDER BY id DESC").fetchall()
            result = []
            for row in rows:
                item = dict(row)
                counts = db.execute(
                    "SELECT state, COUNT(*) AS n FROM ticket_entries WHERE tid=? GROUP BY state", (row["tid"],)).fetchall()
                item["entry_states"] = {r["state"]: r["n"] for r in counts}
                result.append(item)
            return result

    def probe_ticket(self, tid: str, *, asset: str | None = None, encoding: str | None = None,
                      bypass_cache: bool = False) -> dict[str, Any]:
        ticket = self.get_ticket(tid)
        if ticket is None:
            raise WorkflowError(f"回滚单 {tid} 不存在")
        if not ticket.get("base_url"):
            raise WorkflowError(f"回滚单 {tid} 缺少交付地址 base_url")
        entries = [e for e in ticket["entries"]
                   if (asset is None or e["asset"] == asset)
                   and (encoding is None or e["encoding"] == encoding)]
        if not entries:
            raise WorkflowError("没有匹配的待核入口（资产/编码）")

        headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"} if bypass_cache else None
        checked = []
        with self._lock, closing(self._connect()) as db, db:
            for entry in entries:
                expected_digest = entry.get("expected_sha256") or \
                    ticket["expected"].get(entry["asset"], {}).get(entry["encoding"])
                adapter = AssetExpectation(
                    path=entry["asset"], plain_sha256=expected_digest or "", plain_size=0,
                    observed_version=None, license=None, manifest_sha256=None,
                    manifest_public=None, manifest_match=None, debug_findings=[],
                    debug_path=False, copies={},
                )
                from app.delivery.verifier import verify_entry

                spec = VerifySpec(base_url=ticket["base_url"], assets=[adapter],
                                  encodings=(entry["encoding"],), require_manifest=False,
                                  extra_headers=headers)
                result = verify_entry(adapter, entry["encoding"], spec)
                origin_digest = result.cache_headers.get("x-origin-decoded-sha256")
                origin_correct = None
                if origin_digest and expected_digest:
                    origin_correct = 1 if origin_digest == expected_digest else 0
                state = "verified" if result.ok else (
                    "error" if result.status in ("debug_source", "decode_error", "unreachable", "http_error")
                    else "mismatch")
                db.execute(
                    """UPDATE ticket_entries SET state=?, observed_version=?, decoded_sha256=?,
                       wire_sha256=?, expected_sha256=?, cache_status=?, origin_decoded_sha256=?,
                       origin_correct=?, http_status=?, detail_json=?, checked_at=?
                       WHERE tid=? AND asset=? AND encoding=?""",
                    (state, result.observed_version, result.decoded_sha256, result.wire_sha256,
                     expected_digest, result.cache_status, origin_digest, origin_correct,
                     result.http_status, json.dumps(result.to_dict(), ensure_ascii=False),
                     result.checked_at, tid, entry["asset"], entry["encoding"]),
                )
                checked.append(result.to_dict())
            db.execute("UPDATE tickets SET updated_at=? WHERE tid=?", (now_iso(), tid))
            self._add_event(db, tid=tid, kind="probe",
                            message=f"探测 {len(checked)} 个入口（绕过缓存={bypass_cache}）："
                                    + "、".join(f"{e['asset']}/{e['encoding_label']}={e['status']}" for e in checked),
                            payload={"checked": [{k: e[k] for k in ("asset", "encoding", "status", "observed_version", "cache_status")} for e in checked]})
        return self.get_ticket(tid)  # type: ignore[return-value]

    def cache_control(self, tid: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """对回滚单关联的受管边缘执行缓存控制；非受管地址走 HTTP 控制接口。"""
        payload = payload or {}
        ticket = self.get_ticket(tid)
        if ticket is None:
            raise WorkflowError(f"回滚单 {tid} 不存在")
        edge_id = ticket.get("edge_id") or payload.get("edge_id")
        edge = get_edge(edge_id) if edge_id else None
        if edge is not None:
            if action == "purge":
                return edge.purge(payload.get("asset") or payload.get("path"), payload.get("encoding"))
            if action == "revalidate":
                return edge.revalidate(payload.get("asset") or payload.get("path"), payload.get("encoding"))
            if action == "list":
                return {"edge_id": edge_id, "cache": edge.list_cache()}
            if action == "root":
                return edge.set_root(payload["root"])
            if action == "ttl":
                return edge.set_ttl(int(payload.get("ttl", 60)))
            raise WorkflowError(f"未知缓存控制动作：{action}")
        control_url = payload.get("control_url") or ticket.get("control_url")
        if control_url:
            return _http_control(control_url, action, payload)
        return {"ok": False, "managed": False,
                "message": "回滚单未关联本系统托管边缘；请在交付侧自行 purge/revalidate 后重新探测"}

    def cache_snapshot(self, tid: str) -> dict[str, Any]:
        return self.cache_control(tid, "list", {})

    def attach_late_receipt(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        ticket = self.get_ticket(tid)
        if ticket is None:
            raise WorkflowError(f"回滚单 {tid} 不存在")
        if data.get("receipt"):
            receipt = self.ingest_receipt({**data, "ticket_tid": tid})
            rid = receipt["rid"]
        else:
            rid = data.get("receipt_id")
            receipt = self.get_receipt(rid) if rid else None
            if receipt is None:
                raise WorkflowError(f"回执 {rid} 不存在，无法关联到回滚单")
        late = list(ticket["late_receipts"])
        if rid not in late:
            late.append(rid)
        with closing(self._connect()) as db, db:
            db.execute("UPDATE tickets SET late_receipts_json=?, updated_at=? WHERE tid=?",
                       (json.dumps(late, ensure_ascii=False), now_iso(), tid))
            self._add_event(db, tid=tid, kind="late_receipt_linked",
                            message=f"上一轮回执 {rid} 迟到并归档回查；本轮待核状态保持不变",
                            payload={"receipt": rid})
        return {"ticket": self.get_ticket(tid), "receipt": receipt}

    def complete_ticket(self, tid: str, *, reprobe: bool = False) -> dict[str, Any]:
        if reprobe:
            self.probe_ticket(tid)
        ticket = self.get_ticket(tid)
        if ticket is None:
            raise WorkflowError(f"回滚单 {tid} 不存在")
        pending = [e for e in ticket["entries"] if e["state"] != "verified"]
        if pending:
            return {
                "ok": False,
                "completed": False,
                "message": "回滚单尚有入口未确认拿到获准旧版，不能完成回滚",
                "ticket": ticket,
                "pending": [{"asset": e["asset"], "encoding": e["encoding"], "state": e["state"],
                             "observed_version": e.get("observed_version")} for e in pending],
            }
        completed_at = now_iso()
        summary = {
            "tid": tid, "to_version": ticket["to_version"], "completed_at": completed_at,
            "entries": [{"asset": e["asset"], "encoding": e["encoding"],
                         "observed_version": e.get("observed_version"),
                         "decoded_digest": (e.get("decoded_sha256") or "")[:12],
                         "cache_status": e.get("cache_status")} for e in ticket["entries"]],
        }
        with self._lock, closing(self._connect()) as db, db:
            db.execute("UPDATE tickets SET status='completed', completed_at=?, updated_at=? WHERE tid=?",
                       (completed_at, completed_at, tid))
            self._add_event(db, tid=tid, kind="ticket_completed",
                            message=f"回滚单 {tid} 完成：普通与压缩入口均确认拿到 {ticket['to_version']}",
                            payload=summary)
        receipt = self._store_receipt(
            kind="rollback_ok", ok=True, payload=summary, rid=f"RCPT-{tid}-OK",
            ticket_tid=tid, release_id=ticket.get("release_id"),
        )
        release_row = self._find_release_row(ticket.get("release_id"), ticket.get("release_code"))
        updated = None
        if release_row is not None:
            from app.services import service_for

            release_service = service_for("release_mgmt")
            updated = release_service.mark_rolled_back(release_row["id"], tid, summary)
        return {"ok": True, "completed": True, "message": f"回滚完成：两个编码入口均已确认读到获准版本 {ticket['to_version']}",
                "ticket": self.get_ticket(tid), "receipt": receipt, "release": updated}

    # ------------------------------------------------------------- 概览
    def overview(self) -> dict[str, Any]:
        with closing(self._connect()) as db:
            candidates = db.execute("SELECT COUNT(*) AS n FROM candidates").fetchone()["n"]
            tickets = db.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]
            open_tickets = db.execute("SELECT COUNT(*) AS n FROM tickets WHERE status='open'").fetchone()["n"]
            receipts = db.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"]
            pending_entries = db.execute("SELECT COUNT(*) AS n FROM ticket_entries WHERE state!='verified'").fetchone()["n"]
        return {"candidates": candidates, "tickets": tickets, "open_tickets": open_tickets,
                "receipts": receipts, "pending_entries": pending_entries}

    # ------------------------------------------------------------- 内部工具
    def _find_release_row(self, release_id: int | None, release_code: str | None) -> dict[str, Any] | None:
        from app.store import store

        rows = store.rows("release_mgmt")
        if release_id is not None:
            row = next((r for r in rows if int(r.get("id", 0)) == int(release_id)), None)
            if row:
                return row
        if release_code:
            return next((r for r in rows if r.get("登记编号") == release_code), None)
        return None

    def _add_event(self, db: sqlite3.Connection, *, tid: str | None = None,
                   candidate_cid: str | None = None, kind: str, message: str,
                   payload: dict[str, Any] | None = None) -> None:
        db.execute(
            "INSERT INTO events (tid, candidate_cid, kind, message, payload_json, created_at) VALUES (?,?,?,?,?,?)",
            (tid, candidate_cid, kind, message,
             json.dumps(payload or {}, ensure_ascii=False), now_iso()),
        )

    def _add_event_simple(self, *, tid: str | None = None, candidate_cid: str | None = None,
                          kind: str, message: str, payload: dict[str, Any] | None = None) -> None:
        with closing(self._connect()) as db, db:
            self._add_event(db, tid=tid, candidate_cid=candidate_cid, kind=kind,
                            message=message, payload=payload)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cid TEXT UNIQUE NOT NULL,
    release_id INTEGER,
    release_code TEXT,
    version TEXT,
    root TEXT,
    base_url TEXT,
    edge_id TEXT,
    spec_json TEXT NOT NULL,
    fingerprint TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rid TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    round TEXT,
    release_id INTEGER,
    ticket_tid TEXT,
    candidate_cid TEXT,
    ok INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'workflow',
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tid TEXT UNIQUE NOT NULL,
    release_id INTEGER,
    release_code TEXT,
    candidate_cid TEXT,
    from_version TEXT,
    to_version TEXT,
    base_url TEXT,
    edge_id TEXT,
    control_url TEXT,
    expected_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    late_receipts_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS ticket_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tid TEXT NOT NULL,
    asset TEXT NOT NULL,
    encoding TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    observed_version TEXT,
    decoded_sha256 TEXT,
    wire_sha256 TEXT,
    expected_sha256 TEXT,
    cache_status TEXT,
    origin_decoded_sha256 TEXT,
    origin_correct INTEGER,
    http_status INTEGER,
    detail_json TEXT,
    checked_at TEXT,
    UNIQUE(tid, asset, encoding)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tid TEXT,
    candidate_cid TEXT,
    kind TEXT NOT NULL,
    message TEXT,
    payload_json TEXT,
    created_at TEXT NOT NULL
);
"""


def build_candidate_spec(data: dict[str, Any]) -> CandidateSpec:
    """从登记/临时验收请求构造候选预期：支持发布目录盘点或内联资产摘要。"""
    root = data.get("root")
    inline_assets = data.get("asset_expectations") or data.get("files")
    if root:
        return inventory_root(
            root,
            version=data.get("version"),
            assets=data.get("assets") if all(isinstance(a, str) for a in data.get("assets") or []) else None,
            manifest=data.get("manifest"),
        )
    if inline_assets:
        expectations: list[AssetExpectation] = []
        for item in inline_assets:
            if isinstance(item, str):
                expectations.append(AssetExpectation(
                    path=item, plain_sha256="", plain_size=0, observed_version=data.get("version"),
                    license=None, manifest_sha256=None, manifest_public=None, manifest_match=None,
                    debug_findings=[], debug_path=False, copies={}))
            else:
                expectations.append(AssetExpectation(
                    path=item["path"], plain_sha256=item.get("sha256") or item.get("plain_sha256") or "",
                    plain_size=int(item.get("size") or 0),
                    observed_version=item.get("version") or data.get("version"),
                    license=item.get("license"), manifest_sha256=item.get("manifest_sha256"),
                    manifest_public=item.get("public"), manifest_match=None,
                    debug_findings=item.get("debug_findings") or [],
                    debug_path=bool(item.get("debug_path")), copies={}))
        from app.delivery.manifest import CandidateSpec as _Spec

        fingerprint = digest_bytes(json.dumps(
            [{"path": a.path, "plain": a.plain_sha256} for a in expectations],
            sort_keys=True).encode())
        return _Spec(version=data.get("version"), root=None, assets=expectations, manifest=None,
                     debug_materials=[], fingerprint=fingerprint,
                     asset_paths=[a.path for a in expectations])
    raise WorkflowError("候选登记需要 root（发布目录）或 asset_expectations（内联摘要）")


def spec_from_stored(spec_dict: dict[str, Any]) -> CandidateSpec:
    """把持久化的 spec dict 还原为 CandidateSpec（AssetExpectation 重建）。"""
    assets = []
    for item in spec_dict.get("assets", []):
        copies = {}
        for enc, copy in (item.get("copies") or {}).items():
            from app.delivery.manifest import CompressedCopy

            copies[enc] = CompressedCopy(**{k: v for k, v in copy.items() if k in CompressedCopy.__dataclass_fields__})
        assets.append(AssetExpectation(
            path=item["path"], plain_sha256=item.get("plain_sha256", ""),
            plain_size=item.get("plain_size", 0), observed_version=item.get("observed_version"),
            license=item.get("license"), manifest_sha256=item.get("manifest_sha256"),
            manifest_public=item.get("manifest_public"), manifest_match=item.get("manifest_match"),
            debug_findings=item.get("debug_findings") or [], debug_path=bool(item.get("debug_path")),
            copies=copies))
    from app.delivery.manifest import LicenseManifest

    manifest = None
    if spec_dict.get("manifest"):
        m = spec_dict["manifest"]
        manifest = LicenseManifest(
            path=m.get("path"), version=m.get("version"), default_license=m.get("default_license"),
            assets=m.get("assets") or {}, debug_materials=m.get("debug_materials") or [], raw={})
    return CandidateSpec(
        version=spec_dict.get("version"), root=spec_dict.get("root"), assets=assets,
        manifest=manifest, debug_materials=spec_dict.get("debug_materials") or [],
        fingerprint=spec_dict.get("fingerprint") or "", asset_paths=spec_dict.get("asset_paths") or [a.path for a in assets])


def _http_control(control_url: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = control_url.rstrip("/") + "/" + action
    body = json.dumps(payload or {}).encode()
    req = request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (error.URLError, OSError) as exc:
        return {"ok": False, "managed": False, "message": f"边缘控制接口不可达：{type(exc).__name__}"}


workflow = AcceptanceWorkflow()
