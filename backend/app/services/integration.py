"""系统集成领域服务：集成验证、健康检查、回滚下线与数据同步联动。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.recovery.store import RecoveryStore
from app.services.base import BaseModuleService
from app.services.recovery import PHASE_OFFLINE, PHASE_ROLLING, SyncRecoveryService
from app.store import store


class IntegrationService(BaseModuleService):
    MODULE = "integration"
    ENTITY = "集成记录"
    OPERATION_TERM = "确认上线"
    LIST_FIELDS = ["集成对象", "对接协议", "数据格式", "同步策略", "对接日期", "负责人", "集成状态", "备注说明"]
    REQUIRED_FIELDS = ["集成对象", "对接协议", "数据格式"]
    STATUS_ORDER = ["草稿", "调试中", "已上线", "回滚中", "已下线"]
    ACTION_RULES = {
        "确认上线": "已上线",
        "回滚下线": "回滚中",
        "完成回滚": "已下线",
        "标记停用": "已下线",
    }
    NEGATIVE_ACTIONS = ["回滚下线", "完成回滚", "标记停用"]

    def __init__(self, recovery_store: RecoveryStore | None = None) -> None:
        self.recovery = SyncRecoveryService(recovery_store or RecoveryStore())

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """回滚相关动作需要同步驱动持久化的回滚生命周期，其余动作走通用骨架。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "回滚下线":
            return self._begin_rollback(entry)
        if action in ("完成回滚", "标记停用"):
            return self._complete_rollback(entry)
        return super().run_action(entry_id, action)

    def _begin_rollback(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        lifecycle = self.recovery.recovery.get_integration(int(entry["id"]))
        if lifecycle and lifecycle.get("rollback_phase") == PHASE_OFFLINE:
            return None, "集成已完成回滚下线，不能重复回滚；如需启用请登记替换配置"
        result = self.recovery.begin_rollback(int(entry["id"]))
        if not result["ok"]:
            return None, result["reason"]
        return self.get_entry(int(entry["id"])), "集成已进入回滚中，既有发运批仍可补投旧目标，新批次已暂停开立"

    def _complete_rollback(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        lifecycle = self.recovery.recovery.get_integration(int(entry["id"]))
        if lifecycle and lifecycle.get("rollback_phase") == PHASE_OFFLINE:
            return None, "集成已处于下线状态，回滚结论已持久化"
        result = self.recovery.complete_rollback(int(entry["id"]))
        if not result["ok"]:
            return None, result["reason"]
        terminated = "、".join(result["terminated_batches"]) or "无在途批次"
        return self.get_entry(int(entry["id"])), f"回滚下线完成，在途旧批已终止（{terminated}），未完成观测登记待续办"

    def check_integration_health(self, integration_id: int) -> dict[str, Any]:
        """检查集成连接的健康状态。"""
        integration = self.get_entry(integration_id)
        if integration is None:
            return {"integration_id": integration_id, "healthy": False, "reason": "集成记录不存在"}
        if integration.get("status") == "已下线":
            return {"integration_id": integration_id, "healthy": False, "reason": "已下线"}
        if integration.get("status") == "回滚中":
            return {"integration_id": integration_id, "healthy": False, "reason": "回滚中，仅保障既有批次补投"}
        # 使用协议和数据格式判断健康度
        protocol = integration.get("对接协议", "")
        sync_strategy = integration.get("同步策略", "")
        issues = []
        if not protocol:
            issues.append("未配置对接协议")
        if not sync_strategy:
            issues.append("未配置同步策略")
        healthy = len(issues) == 0 and integration.get("status") == "已上线"
        return {
            "integration_id": integration_id,
            "healthy": healthy,
            "status": integration.get("status", ""),
            "issues": issues,
        }

    def get_debugging_integrations(self) -> list[dict[str, Any]]:
        """获取所有处于调试中的集成记录。"""
        return [
            r for r in store.rows(self.MODULE)
            if r.get("status") == "调试中"
        ]

    def trigger_sync_for_integration(self, integration_id: int) -> dict[str, Any]:
        """对指定集成执行一次数据同步；回滚中/已下线的配置不得再启动新同步。"""
        integration = self.get_entry(integration_id)
        if integration is None:
            return {"success": False, "reason": "集成记录不存在"}
        lifecycle = self.recovery.recovery.get_integration(integration_id)
        phase = lifecycle.get("rollback_phase") if lifecycle else None
        if phase == PHASE_OFFLINE or integration.get("status") == "已下线":
            return {"success": False, "reason": "集成已回滚下线，不能再启动该配置的新批次"}
        if phase == PHASE_ROLLING or integration.get("status") == "回滚中":
            return {"success": False, "reason": "集成回滚中，仅允许既有发运批凭恢复凭证续办，不开立新同步"}
        if integration.get("status") != "已上线":
            return {"success": False, "reason": "集成未上线"}
        # 记录一条同步日志
        sync_rows = store.rows("data_sync")
        next_id = max((int(r.get("id", 0)) for r in sync_rows), default=0) + 1
        sync_entry = {
            "id": next_id,
            "同步来源": integration.get("集成对象", ""),
            "同步对象": f"集成#{integration_id}",
            "同步频率": integration.get("同步策略", "实时"),
            "最近同步": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "同步结果": "成功",
            "数据量级": "1",
            "同步状态": "已完成",
            "备注说明": f"集成联动;integration#{integration_id}",
            "status": "已完成",
            "pending": False,
            "abnormal": False,
        }
        sync_rows.append(sync_entry)
        return {"success": True, "integration_id": integration_id, "sync_entry_id": next_id}
