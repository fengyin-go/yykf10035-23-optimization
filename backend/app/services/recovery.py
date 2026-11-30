"""同步恢复领域服务。

覆盖场景（L4 发运批、回滚下线、同批重试在途冲突、重启续办）：

1. 发运批按集成配置开立，每笔观测的受理结果（含中断未确认）即时持久化；
2. 同批重试幂等：已完成的观测不重复受理，每条观测只保留一份处理结果；
3. 负责人回滚与接班人同批重试都在途时，以先落盘者为准：
   - 回滚未完成（回滚中）：旧目标仍可补投，第二笔可继续交付；
   - 回滚已完成（已下线）：旧批终止，未完成观测登记为「待续办」并交回后续安排，
     不能误记到替换配置；
4. 凭同步恢复凭证可查回已完成与仍在办理的记录、队列处理位置及上次结果；
5. 回滚完成后该配置不能再开立新批次；替换配置就绪前不能承接新单。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.recovery.store import RecoveryStore
from app.store import store

# 观测受理结果状态
RESULT_DELIVERED = "已交付"        # 旧目标已确认接收
RESULT_PENDING = "待确认"          # 已发出但确认接收前中断
RESULT_RESUME = "待续办"           # 旧批终止，记录交回后续安排
RESULT_SKIPPED = "重复已受理"      # 幂等重试时命中既有结果

# 发运批状态
BATCH_ACTIVE = "办理中"
BATCH_FINISHED = "已办结"
BATCH_TERMINATED = "已终止"

# 回滚阶段
PHASE_ROLLING = "rolling_back"
PHASE_OFFLINE = "offline"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _integration_row(integration_id: int) -> dict[str, Any] | None:
    return store.find("integration", integration_id)


class SyncRecoveryService:
    def __init__(self, recovery_store: RecoveryStore | None = None) -> None:
        self.recovery = recovery_store or RecoveryStore()

    # ============================================================== 发运批开立
    def open_batch(self, integration_id: int, level: str = "L4",
                   observations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """为集成配置开立发运批；回滚完成后禁止再开新批。"""
        integration = _integration_row(integration_id)
        if integration is None:
            return {"ok": False, "reason": f"集成记录 {integration_id} 不存在"}

        lifecycle = self.recovery.get_integration(integration_id)
        phase = lifecycle.get("rollback_phase") if lifecycle else None
        if phase == PHASE_OFFLINE:
            return {
                "ok": False,
                "code": "config_offline",
                "reason": "集成配置已回滚下线，不能再启动该配置的新批次",
                "offline_conclusion": lifecycle.get("offline_conclusion"),
                "replacement_id": lifecycle.get("replacement_id"),
            }
        if phase == PHASE_ROLLING:
            return {
                "ok": False,
                "code": "config_rolling_back",
                "reason": "集成配置回滚中，新批次暂停开立；既有发运批可凭恢复凭证续办",
            }

        with self.recovery.lock:
            seq = self.recovery.next_batch_seq()
            batch_no = f"IB{integration_id}-{seq:04d}"
            batch = {
                "batch_no": batch_no,
                "integration_id": integration_id,
                "integration_name": integration.get("集成对象", ""),
                "level": level,
                "status": BATCH_ACTIVE,
                "recovery_token": batch_no,   # 同步恢复凭证即发运批号
                "opened_at": _now(),
                "updated_at": _now(),
                "cursor": 0,                 # 下一条待处理观测的队列位置
                "observations": [],
            }
            for index, payload in enumerate(observations or []):
                batch["observations"].append(self._new_observation(index, payload))
            self.recovery.put_batch(batch)
        return {"ok": True, "batch": self.recovery.get_batch(batch_no)}

    @staticmethod
    def _new_observation(index: int, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "seq": index + 1,
            "observation_id": payload.get("observation_id"),
            "payload": payload.get("payload", payload),
            "result": RESULT_PENDING,
            "delivered_to": None,
            "integration_id": None,
            "attempts": 0,
            "last_error": None,
            "updated_at": None,
        }

    # ============================================================== 单笔受理（可模拟中断）
    def submit_observation(self, batch_no: str, observation_id: Any,
                           payload: dict[str, Any] | None = None,
                           *, interrupt: bool = False) -> dict[str, Any]:
        """向发运批投递一笔观测。

        interrupt=True 模拟「确认接收前中断」：受理结果登记为待确认并落盘，
        旧目标是否已实际接收由后续重试/回滚冲突裁决。
        """
        with self.recovery.lock:
            batch = self.recovery.get_batch(batch_no)
            if batch is None:
                return {"ok": False, "reason": f"发运批 {batch_no} 不存在或凭证无效"}

            # 已终止批次不再向旧目标受理
            if batch["status"] == BATCH_TERMINATED:
                return {
                    "ok": False, "code": "batch_terminated",
                    "reason": "旧批已随配置下线终止，未完成记录需凭凭证走续办，不再补投旧目标",
                    "batch": self.recovery.get_batch(batch_no),
                }

            existing = next(
                (item for item in batch["observations"]
                 if item["observation_id"] == observation_id),
                None,
            )
            if existing is not None and existing["result"] == RESULT_DELIVERED:
                # 重复提交只返回既有那一份处理结果
                return {"ok": True, "deduplicated": True, "batch": self.recovery.get_batch(batch_no),
                        "observation": existing}

            if existing is None:
                existing = self._new_observation(len(batch["observations"]),
                                                 {"observation_id": observation_id, "payload": payload or {}})

            def mutate(doc: dict[str, Any]) -> None:
                target = next(item for item in doc["observations"]
                              if item["observation_id"] == observation_id)
                target["attempts"] += 1
                target["updated_at"] = _now()
                if interrupt:
                    target["result"] = RESULT_PENDING
                    target["last_error"] = "确认接收前连接中断"
                else:
                    target["result"] = RESULT_DELIVERED
                    target["delivered_to"] = f"集成#{doc['integration_id']}旧目标"
                    target["integration_id"] = doc["integration_id"]
                    target["last_error"] = None
                doc["updated_at"] = _now()
                doc["cursor"] = self._compute_cursor(doc)
                if doc["status"] == BATCH_ACTIVE and doc["cursor"] >= len(doc["observations"]):
                    doc["status"] = BATCH_FINISHED

            updated = self.recovery.update_batch(batch_no, mutate)
            return {"ok": True, "batch": updated}

    # ============================================================== 同批重试（核心冲突裁决）
    def retry_batch(self, batch_no: str) -> dict[str, Any]:
        """接班人对中断批次发起同批恢复请求（幂等）。

        与负责人回滚在途冲突时，以本方法执行时已落盘的回滚阶段为准：
        * 回滚中：旧目标仍开放，补投未完成观测；
        * 已下线：旧批终止，未完成观测登记待续办，绝不写入替换配置。
        """
        with self.recovery.lock:
            batch = self.recovery.get_batch(batch_no)
            if batch is None:
                return {"ok": False, "reason": f"发运批 {batch_no} 不存在或凭证无效"}

            lifecycle = self.recovery.get_integration(batch["integration_id"])
            phase = lifecycle.get("rollback_phase") if lifecycle else None

            if batch["status"] == BATCH_TERMINATED or phase == PHASE_OFFLINE:
                return self._terminate_and_hand_back(batch_no, reason="集成配置已完成回滚下线")

            decisions: list[dict[str, Any]] = []

            def mutate(doc: dict[str, Any]) -> None:
                for item in doc["observations"]:
                    if item["result"] == RESULT_DELIVERED:
                        decisions.append({"seq": item["seq"], "decision": RESULT_SKIPPED,
                                          "result": item["result"]})
                        continue
                    # 回滚中或正常在途：旧目标仍可补投
                    item["attempts"] += 1
                    item["result"] = RESULT_DELIVERED
                    item["delivered_to"] = f"集成#{doc['integration_id']}旧目标"
                    item["integration_id"] = doc["integration_id"]
                    item["last_error"] = None
                    item["updated_at"] = _now()
                    decisions.append({"seq": item["seq"], "decision": "补投旧目标",
                                      "result": item["result"]})
                doc["updated_at"] = _now()
                doc["cursor"] = self._compute_cursor(doc)
                if doc["cursor"] >= len(doc["observations"]):
                    doc["status"] = BATCH_FINISHED

            updated = self.recovery.update_batch(batch_no, mutate)
            return {
                "ok": True,
                "rollback_phase": phase,
                "old_target_available": True,
                "batch": updated,
                "decisions": decisions,
            }

    def _terminate_and_hand_back(self, batch_no: str, *, reason: str) -> dict[str, Any]:
        """旧批终止：保留已完成结果，未完成观测登记待续办并交回后续安排。"""
        hand_back: list[dict[str, Any]] = []

        def mutate(doc: dict[str, Any]) -> None:
            doc["status"] = BATCH_TERMINATED
            doc["updated_at"] = _now()
            for item in doc["observations"]:
                if item["result"] != RESULT_DELIVERED:
                    item["result"] = RESULT_RESUME
                    item["last_error"] = reason
                    item["updated_at"] = _now()
                    hand_back.append({
                        "seq": item["seq"],
                        "observation_id": item["observation_id"],
                        "result": item["result"],
                    })
            doc["cursor"] = self._compute_cursor(doc)

        updated = self.recovery.update_batch(batch_no, mutate)
        return {
            "ok": True,
            "code": "batch_terminated",
            "old_target_available": False,
            "reason": reason,
            "batch": updated,
            "hand_back": hand_back,
        }

    # ============================================================== 凭证找回 / 续办判断
    def recover_by_token(self, recovery_token: str) -> dict[str, Any]:
        """凭同步恢复凭证找回队列处理位置、每笔上次结果与续办/结束判断。"""
        batch = self.recovery.get_batch(recovery_token)
        if batch is None:
            return {"ok": False, "reason": "同步恢复凭证无效：找不到对应发运批"}
        return {"ok": True, "resume": self._resume_view(batch)}

    def resume_sync(self, recovery_token: str) -> dict[str, Any]:
        """数据同步重新进入原批：用凭证判断续办或结束，并与集成页下线结论保持一致。"""
        with self.recovery.lock:
            batch = self.recovery.get_batch(recovery_token)
            if batch is None:
                return {"ok": False, "reason": "同步恢复凭证无效：找不到对应发运批"}

            lifecycle = self.recovery.get_integration(batch["integration_id"])
            phase = lifecycle.get("rollback_phase") if lifecycle else None
            integration = _integration_row(batch["integration_id"])
            page_status = integration.get("status") if integration else None

            if phase == PHASE_OFFLINE or batch["status"] == BATCH_TERMINATED:
                # 旧目标已关闭：只能续办未完成记录，且不得挂到替换配置名下
                view = self._resume_view(batch)
                if view["pending_count"] == 0 and view["hand_back_count"] == 0:
                    view.update({
                        "action": "finish",
                        "message": "原批观测均已交付，续办结束；所属配置已下线，结论保留在原凭证下",
                        "integration_page_status": page_status,
                        "offline_conclusion": (lifecycle or {}).get("offline_conclusion"),
                    })
                else:
                    view.update({
                        "action": "hand_back",
                        "message": "原配置已下线，原批结束；待续办记录交回后续安排，不向替换配置补记结论",
                        "integration_page_status": page_status,
                        "offline_conclusion": (lifecycle or {}).get("offline_conclusion"),
                    })
                return {"ok": True, **view}

            if batch["status"] == BATCH_FINISHED:
                view = self._resume_view(batch)
                view.update({"action": "finish", "message": "原批全部观测均已交付，续办结束"})
                return {"ok": True, **view}

            # 配置仍在线/回滚中：从游标位置续投旧目标
            resumed = self.retry_batch(recovery_token)
            view = self._resume_view(resumed["batch"])
            view.update({
                "action": "resume",
                "message": "原配置仍可交付，已从队列断点续办未完成观测",
                "decisions": resumed.get("decisions", []),
                "integration_page_status": page_status,
            })
            return {"ok": True, **view}

    def _resume_view(self, batch: dict[str, Any]) -> dict[str, Any]:
        delivered = [item for item in batch["observations"] if item["result"] == RESULT_DELIVERED]
        in_flight = [item for item in batch["observations"] if item["result"] == RESULT_PENDING]
        hand_back = [item for item in batch["observations"] if item["result"] == RESULT_RESUME]
        return {
            "recovery_token": batch["recovery_token"],
            "batch_no": batch["batch_no"],
            "integration_id": batch["integration_id"],
            "level": batch["level"],
            "batch_status": batch["status"],
            "cursor": batch["cursor"],
            "total": len(batch["observations"]),
            "delivered_count": len(delivered),
            "pending_count": len(in_flight),
            "hand_back_count": len(hand_back),
            "delivered": delivered,
            "in_flight": in_flight,
            "hand_back": hand_back,
            "observations": batch["observations"],
            "updated_at": batch["updated_at"],
        }

    @staticmethod
    def _compute_cursor(batch: dict[str, Any]) -> int:
        """队列处理位置：第一笔未交付观测的序号（从 0 起）。"""
        for index, item in enumerate(batch["observations"]):
            if item["result"] != RESULT_DELIVERED:
                return index
        return len(batch["observations"])

    # ============================================================== 回滚生命周期
    def begin_rollback(self, integration_id: int, reason: str = "负责人发起回滚下线") -> dict[str, Any]:
        """回滚下线第一阶段：进入回滚中，既有批次仍可向旧目标补投。"""
        integration = _integration_row(integration_id)
        if integration is None:
            return {"ok": False, "reason": f"集成记录 {integration_id} 不存在"}

        lifecycle = self.recovery.upsert_integration(
            integration_id,
            lambda doc: doc.update({
                "rollback_phase": PHASE_ROLLING,
                "rollback_reason": reason,
                "updated_at": _now(),
            }),
        )
        # 同步内存集成表，保证集成页呈现与持久化结论一致
        integration["status"] = "回滚中"
        integration["集成状态"] = "回滚中"
        integration["pending"] = True
        integration["abnormal"] = True
        return {"ok": True, "lifecycle": lifecycle,
                "message": "集成进入回滚中；既有发运批在回滚完成前仍可补投旧目标，新批次暂停开立"}

    def complete_rollback(self, integration_id: int, *,
                          replacement_id: int | None = None,
                          conclusion: str = "回滚下线完成，旧目标停止受理") -> dict[str, Any]:
        """回滚下线第二阶段：配置下线，终止全部在途旧批并登记待续办记录。"""
        integration = _integration_row(integration_id)
        if integration is None:
            return {"ok": False, "reason": f"集成记录 {integration_id} 不存在"}
        if replacement_id is not None:
            replacement = _integration_row(replacement_id)
            if replacement is None:
                return {"ok": False, "reason": f"替换集成 {replacement_id} 不存在"}
            if replacement.get("status") != "已上线":
                return {"ok": False, "code": "replacement_not_ready",
                        "reason": f"替换集成当前状态为「{replacement.get('status')}」，尚未上线，不能承接新单"}

        terminated: list[str] = []
        with self.recovery.lock:
            for batch in self.recovery.list_batches():
                if batch["integration_id"] != integration_id:
                    continue
                if batch["status"] == BATCH_TERMINATED:
                    terminated.append(batch["batch_no"])
                    continue
                if batch["status"] == BATCH_ACTIVE:
                    # 仅仍在办理的旧批需要终止并交回；已办结批次的结论原样保留
                    self._terminate_and_hand_back(
                        batch["batch_no"], reason="所属集成配置完成回滚下线")
                    terminated.append(batch["batch_no"])

            lifecycle = self.recovery.upsert_integration(
                integration_id,
                lambda doc: doc.update({
                    "rollback_phase": PHASE_OFFLINE,
                    "offline_conclusion": conclusion,
                    "replacement_id": replacement_id,
                    "updated_at": _now(),
                }),
            )

        integration["status"] = "已下线"
        integration["集成状态"] = "已下线"
        integration["pending"] = False
        integration["abnormal"] = True
        integration["备注说明"] = conclusion
        return {"ok": True, "lifecycle": lifecycle, "terminated_batches": terminated,
                "message": "集成已下线；在途旧批均已终止，未完成观测登记待续办"}

    def replacement_status(self, replacement_id: int) -> dict[str, Any]:
        """替换配置何时能接新单：必须已上线，且不能承接原配置旧批的处理结论。"""
        replacement = _integration_row(replacement_id)
        if replacement is None:
            return {"ok": False, "ready": False, "reason": f"替换集成 {replacement_id} 不存在"}
        ready = replacement.get("status") == "已上线"
        return {
            "ok": True,
            "ready": ready,
            "integration_id": replacement_id,
            "status": replacement.get("status"),
            "can_accept_new_orders": ready,
            "note": "替换配置仅承接新批次；原配置旧批结论保留在原凭证下，不并入替换配置",
        }

    def list_recovery_batches(self, integration_id: int | None = None) -> dict[str, Any]:
        batches = self.recovery.list_batches()
        if integration_id is not None:
            batches = [b for b in batches if b["integration_id"] == integration_id]
        batches.sort(key=lambda item: item["opened_at"])
        return {"ok": True, "items": batches, "total": len(batches)}

    # ============================================================== 重启恢复
    def restore_on_startup(self) -> dict[str, Any]:
        """进程启动时把持久化的回滚结论覆盖回内存集成表，保持页面与恢复判断一致。"""
        restored: list[dict[str, Any]] = []
        for key, lifecycle in self.recovery.all_integrations().items():
            integration = store.find("integration", int(key))
            if integration is None:
                continue
            phase = lifecycle.get("rollback_phase")
            if phase == PHASE_OFFLINE:
                integration["status"] = "已下线"
                integration["集成状态"] = "已下线"
                integration["pending"] = False
                integration["abnormal"] = True
                if lifecycle.get("offline_conclusion"):
                    integration["备注说明"] = lifecycle["offline_conclusion"]
                restored.append({"integration_id": int(key), "status": "已下线"})
            elif phase == PHASE_ROLLING:
                integration["status"] = "回滚中"
                integration["集成状态"] = "回滚中"
                integration["pending"] = True
                integration["abnormal"] = True
                restored.append({"integration_id": int(key), "status": "回滚中"})
        return {"restored": restored}
