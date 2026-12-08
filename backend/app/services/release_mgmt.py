"""版本发布服务：发布流水线审批、回退策略、发布清单追踪。

管理审查系统的版本发布流程，支持多角色审批和版本回退。
新增“静态交付验收”闸门：登记过静态候选的发布单，执行「确认发布」时必须
拿到普通版与压缩版双编码均属于本次候选、且无调试源码的新鲜实测报告，
否则拒绝流转（错误会指出资产与编码，不回显文件正文）。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReleaseMgmtService(BaseModuleService):
    MODULE = "release_mgmt"
    ENTITY = "版本发布"
    OPERATION_TERM = "确认发布"
    ACTION_HOLD = None
    LIST_FIELDS = ["发布说明", "审核人员", "回退版本", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["发布说明", "审核人员", "回退版本"]
    STATUS_ORDER = ["草稿", "审核中", "已发布", "已回退", "已撤回"]
    ACTION_RULES = {"确认发布": "已发布", "提交审核": "审核中", "撤回记录": "已撤回",
                     "回退发布": "已回退"}
    NEGATIVE_ACTIONS = ["撤回记录", "回退发布"]

    def create_release(self, description: str, reviewers: list[str],
                       rollback_version: str, author: str) -> dict[str, Any]:
        """创建发布流程并进入审核状态。"""
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1}
            entry.update({
                "发布说明": description,
                "审核人员": ",".join(reviewers),
                "回退版本": rollback_version,
                "登记编号": f"RELE-{entry['id']:04d}",
                "负责人": author, "生效版本": f"V{entry['id']}",
                "附注": f"审核人：{len(reviewers)}人",
            })
            entry["status"] = "审核中"
            entry["pending"] = True
            entry["abnormal"] = False
            entry["approvers"] = reviewers
            entry["approvals"] = {}
            entry["current_version"] = rollback_version
            rows.append(entry)
            return entry

    def approve_release(self, release_id: int, approver: str,
                        decision: str = "approved") -> dict[str, Any]:
        """审批人投票通过或拒绝发布。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, release_id)
            if entry is None:
                return {"ok": False, "message": f"发布 {release_id} 不存在"}
            entry["approvals"][approver] = decision
            total_approvers = len(entry["approvers"])
            approved = sum(1 for v in entry["approvals"].values() if v == "approved")
            rejected = sum(1 for v in entry["approvals"].values() if v == "rejected")
            if approved >= total_approvers:
                entry["status"] = "已发布"
                entry["pending"] = False
            elif rejected > 0:
                entry["status"] = "已撤回"
                entry["pending"] = False
                entry["abnormal"] = True
            return {"ok": True, "approvals": entry["approvals"],
                    "status": entry["status"]}

    def get_release_status(self, release_id: int) -> dict[str, Any]:
        """查询发布流程的当前审核状态。"""
        entry = store.find(self.MODULE, release_id)
        if entry is None:
            return {"ok": False, "message": f"发布 {release_id} 不存在"}
        return {
            "status": entry["status"],
            "approvals": entry["approvals"],
            "approvers": entry["approvers"],
            "description": entry["发布说明"],
        }

    # ------------------------------------------------------------------
    # 静态交付验收闸门
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """动作分派前先过静态交付验收闸门（仅对登记过静态候选的发布单生效）。"""
        if action == "确认发布":
            try:
                from app.delivery.workflow import workflow

                allowed, message, _report = workflow.gate_release_action(int(entry_id))
            except Exception as exc:  # 验收基础设施异常时不放行，给出可读错误
                return None, f"静态交付验收不可用，已阻止确认发布：{type(exc).__name__}"
            if not allowed:
                return None, message
        return super().run_action(entry_id, action)

    def mark_static_released(
        self, release_id: int, acceptance_summary: dict[str, Any], approver: str | None = None
    ) -> dict[str, Any] | None:
        """静态双编码验收通过后，把发布单流转到「已发布」并留存验收摘要。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, release_id)
            if entry is None:
                return None
            entry["status"] = "已发布"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["static_acceptance"] = acceptance_summary
            if approver:
                entry["static_acceptance_approver"] = approver
            entry["附注"] = f"{entry.get('附注', '')}｜静态交付双编码验收通过".strip("｜")
            return dict(entry)

    def mark_rolled_back(
        self, release_id: int, ticket_id: str, rollback_summary: dict[str, Any]
    ) -> dict[str, Any] | None:
        """回滚单所有编码入口确认读到获准旧版后，把发布单流转到「已回退」。"""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, release_id)
            if entry is None:
                return None
            entry["status"] = "已回退"
            entry["pending"] = False
            entry["static_rollback_ticket"] = ticket_id
            entry["static_rollback"] = rollback_summary
            entry["abnormal"] = True
            entry["附注"] = f"{entry.get('附注', '')}｜回滚单 {ticket_id} 双入口核验完成".strip("｜")
            return dict(entry)