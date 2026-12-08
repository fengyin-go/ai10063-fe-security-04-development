"""静态交付验收 HTTP 接口。

业务接口统一挂在 ``/api/release-accept`` 下，沿用本仓库
``{ok, message, ...}`` 的动作结果约定：验收/放行失败时 HTTP 仍为 200、
响应体 ``ok=false`` 并携带按资产+编码组织的错误；资源不存在返回 404。

交付边缘的内容与控制路由挂在 ``/delivery/edges/{edge_id}/...``，
验收引擎通过真实 HTTP 请求访问，等价于浏览器经协商拿到响应。
"""
from __future__ import annotations

from typing import Any
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.delivery.edge import EDGE_REGISTRY, get_edge, register_edge
from app.delivery.workflow import WorkflowError, workflow

router = APIRouter(prefix="/api/release-accept", tags=["静态交付验收"])
edge_router = APIRouter(tags=["静态交付边缘"])


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------
@router.get("/overview")
def acceptance_overview() -> dict[str, Any]:
    return {"ok": True, **workflow.overview()}


# ---------------------------------------------------------------------------
# 候选与验收
# ---------------------------------------------------------------------------
@router.post("/candidates")
def create_candidate(payload: dict[str, Any]) -> dict[str, Any]:
    candidate = workflow.register_candidate(payload)
    return {"ok": True, "message": f"候选 {candidate['cid']} 已登记", "candidate": candidate}


@router.get("/candidates")
def list_candidates() -> dict[str, Any]:
    return {"ok": True, "items": workflow.list_candidates()}


@router.get("/candidates/{cid}")
def get_candidate(cid: str) -> dict[str, Any]:
    candidate = workflow.get_candidate(cid)
    if candidate is None:
        raise WorkflowError(f"候选 {cid} 不存在")
    return {"ok": True, "candidate": candidate}


@router.post("/candidates/{cid}/verify")
def verify_candidate(cid: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    report = workflow.verify_candidate(cid, payload or {})
    return {"ok": report["ok"], "message": "双编码验收通过" if report["ok"] else "双编码验收未通过",
            "report": report}


@router.post("/verify")
def verify_ad_hoc(payload: dict[str, Any]) -> dict[str, Any]:
    report = workflow.verify_payload(payload)
    return {"ok": report["ok"], "message": "双编码验收通过" if report["ok"] else "双编码验收未通过",
            "report": report}


@router.post("/candidates/{cid}/release")
def release_candidate(cid: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return workflow.release_candidate(cid, payload or {})


# ---------------------------------------------------------------------------
# 验收回执（含迟到回执回查）
# ---------------------------------------------------------------------------
@router.get("/receipts")
def list_receipts(release_id: int | None = None, ticket_tid: str | None = None,
                  kind: str | None = None) -> dict[str, Any]:
    return {"ok": True, "items": workflow.list_receipts(
        release_id=release_id, ticket_tid=ticket_tid, kind=kind)}


@router.get("/receipts/{rid}")
def get_receipt(rid: str) -> dict[str, Any]:
    receipt = workflow.get_receipt(rid)
    if receipt is None:
        raise WorkflowError(f"回执 {rid} 不存在")
    return {"ok": True, "receipt": receipt}


@router.post("/receipts/ingest")
def ingest_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    receipt = workflow.ingest_receipt(payload)
    return {"ok": True, "message": f"回执 {receipt['rid']} 已归档（仅供回查）", "receipt": receipt}


# ---------------------------------------------------------------------------
# 回滚单
# ---------------------------------------------------------------------------
@router.post("/rollbacks")
def create_rollback(payload: dict[str, Any]) -> dict[str, Any]:
    ticket = workflow.create_ticket(payload)
    return {"ok": True, "message": f"回滚单 {ticket['tid']} 已打开", "ticket": ticket}


@router.get("/rollbacks")
def list_rollbacks() -> dict[str, Any]:
    return {"ok": True, "items": workflow.list_tickets()}


@router.get("/rollbacks/{tid}")
def get_rollback(tid: str) -> dict[str, Any]:
    ticket = workflow.get_ticket(tid)
    if ticket is None:
        raise WorkflowError(f"回滚单 {tid} 不存在")
    return {"ok": True, "ticket": ticket}


@router.post("/rollbacks/{tid}/probe")
def probe_rollback(tid: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    ticket = workflow.probe_ticket(
        tid, asset=payload.get("asset"), encoding=payload.get("encoding"),
        bypass_cache=bool(payload.get("bypass_cache", False)))
    verified = sum(1 for e in ticket["entries"] if e["state"] == "verified")
    return {"ok": True, "message": f"已探测 {len(ticket['entries'])} 个入口，{verified} 个确认获准版本",
            "ticket": ticket}


@router.get("/rollbacks/{tid}/cache")
def rollback_cache_snapshot(tid: str) -> dict[str, Any]:
    return {"ok": True, "cache": workflow.cache_snapshot(tid)}


@router.post("/rollbacks/{tid}/cache/{action}")
def rollback_cache_action(tid: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": True, "result": workflow.cache_control(tid, action, payload or {})}


@router.post("/rollbacks/{tid}/late-receipt")
def rollback_late_receipt(tid: str, payload: dict[str, Any]) -> dict[str, Any]:
    return workflow.attach_late_receipt(tid, payload)


@router.post("/rollbacks/{tid}/complete")
def complete_rollback(tid: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return workflow.complete_ticket(tid, reprobe=bool((payload or {}).get("reprobe", False)))


# ---------------------------------------------------------------------------
# 受管交付边缘
# ---------------------------------------------------------------------------
@router.post("/edges")
def provision_edge(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    root = payload.get("root")
    if not root:
        raise WorkflowError("provision_edge 需要 root（发布目录）")
    edge_id = payload.get("edge_id") or f"edge-{len(EDGE_REGISTRY) + 1:02d}"
    edge = register_edge(edge_id, root, ttl=int(payload.get("ttl", 60)))
    base_path = f"/delivery/edges/{edge.edge_id}"
    base_url = str(request.base_url).rstrip("/") + base_path
    return {"ok": True, "edge_id": edge.edge_id, "root": str(edge.root), "ttl": edge.ttl,
            "base_url": base_url, "base_path": base_path}


@router.get("/edges")
def list_edges() -> dict[str, Any]:
    return {"ok": True, "items": [
        {"edge_id": e.edge_id, "root": str(e.root), "ttl": e.ttl, "cache_entries": len(e.list_cache())}
        for e in EDGE_REGISTRY.values()]}


@router.get("/edges/{edge_id}/cache")
def edge_cache(edge_id: str) -> dict[str, Any]:
    edge = get_edge(edge_id)
    if edge is None:
        raise WorkflowError(f"交付边缘 {edge_id} 未登记")
    return {"ok": True, "edge_id": edge_id, "cache": edge.list_cache()}


# ---------------------------------------------------------------------------
# 边缘内容与控制路由（挂载在主应用 /delivery 下）
# ---------------------------------------------------------------------------
@edge_router.get("/delivery/edges/{edge_id}/__control/cache")
def edge_control_cache(edge_id: str) -> JSONResponse:
    edge = get_edge(edge_id)
    if edge is None:
        return JSONResponse(status_code=404, content={"ok": False, "message": f"边缘 {edge_id} 不存在"})
    return JSONResponse({"ok": True, "edge_id": edge_id, "cache": edge.list_cache()})


@edge_router.post("/delivery/edges/{edge_id}/__control/{action}")
async def edge_control_action(edge_id: str, action: str, request: Request) -> JSONResponse:
    edge = get_edge(edge_id)
    if edge is None:
        return JSONResponse(status_code=404, content={"ok": False, "message": f"边缘 {edge_id} 不存在"})
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if action == "purge":
        result = edge.purge(payload.get("path") or payload.get("asset"), payload.get("encoding"))
    elif action == "revalidate":
        result = edge.revalidate(payload.get("path") or payload.get("asset"), payload.get("encoding"))
    elif action == "root":
        root = payload.get("root")
        if not root or not Path(root).is_dir():
            return JSONResponse(status_code=400, content={"ok": False, "message": "root 必须是存在的目录"})
        result = {"ok": True, **edge.set_root(root)}
    elif action == "ttl":
        result = {"ok": True, **edge.set_ttl(int(payload.get("ttl", 60)))}
    else:
        return JSONResponse(status_code=404, content={"ok": False, "message": f"未知控制动作：{action}"})
    return JSONResponse({"ok": True, "result": result})


@edge_router.get("/delivery/edges/{edge_id}/{path:path}")
def edge_content(edge_id: str, path: str, request: Request) -> Response:
    edge = get_edge(edge_id)
    if edge is None:
        return JSONResponse(status_code=404, content={"ok": False, "message": f"边缘 {edge_id} 不存在"})
    accept = request.headers.get("accept-encoding")
    bypass = request.headers.get("cache-control", "").lower() == "no-cache" or \
        request.headers.get("pragma", "").lower() == "no-cache"
    response = edge.serve(path, accept, bypass_cache=bypass)
    return Response(
        content=response.body,
        status_code=response.status_code,
        headers=response.headers,
        media_type=response.headers.get("Content-Type"),
    )
