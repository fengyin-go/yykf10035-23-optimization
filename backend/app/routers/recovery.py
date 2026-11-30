"""同步恢复接口：发运批受理、同批重试、凭证找回、续办判断与回滚协同。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services import RECOVERY_SERVICE

router = APIRouter(prefix="/api/recovery", tags=["同步失败恢复"])


class BatchPayload(BaseModel):
    integration_id: int
    level: str = "L4"
    observations: list[dict[str, Any]] = Field(default_factory=list)


class ObservationPayload(BaseModel):
    observation_id: Any
    payload: dict[str, Any] = Field(default_factory=dict)
    interrupt: bool = False


class RollbackPayload(BaseModel):
    reason: str = "负责人发起回滚下线"


class CompleteRollbackPayload(BaseModel):
    replacement_id: int | None = None
    conclusion: str = "回滚下线完成，旧目标停止受理"


@router.post("/batches")
def open_batch(payload: BatchPayload) -> dict[str, Any]:
    """开立发运批；回滚完成后的配置会被拒绝（不能再启动新批次）。"""
    return RECOVERY_SERVICE.open_batch(
        payload.integration_id, level=payload.level, observations=payload.observations)


@router.get("/batches")
def list_batches(integration_id: int | None = None) -> dict[str, Any]:
    """查回全部持久化发运批（含已终止），供集成页核对实际下线结论。"""
    return RECOVERY_SERVICE.list_recovery_batches(integration_id)


@router.get("/batches/by-token/{recovery_token}")
def get_batch(recovery_token: str) -> dict[str, Any]:
    """凭同步恢复凭证找回队列处理位置与每笔观测的上次处理结果。"""
    return RECOVERY_SERVICE.recover_by_token(recovery_token)


@router.post("/batches/by-token/{recovery_token}/observations")
def submit_observation(recovery_token: str, payload: ObservationPayload) -> dict[str, Any]:
    """单笔受理；interrupt=true 模拟确认接收前中断，结果仍即时持久化。"""
    return RECOVERY_SERVICE.submit_observation(
        recovery_token, payload.observation_id, payload.payload, interrupt=payload.interrupt)


@router.post("/batches/by-token/{recovery_token}/retry")
def retry_batch(recovery_token: str) -> dict[str, Any]:
    """同批恢复重试（幂等）：与回滚在途冲突时按已落盘阶段裁决补投或终止交回。"""
    return RECOVERY_SERVICE.retry_batch(recovery_token)


@router.post("/batches/by-token/{recovery_token}/resume")
def resume_sync(recovery_token: str) -> dict[str, Any]:
    """数据同步重新进入原批：用凭证判断续办或结束，并对齐集成页下线结论。"""
    return RECOVERY_SERVICE.resume_sync(recovery_token)


@router.post("/integrations/{integration_id}/rollback")
def begin_rollback(integration_id: int, payload: RollbackPayload) -> dict[str, Any]:
    """负责人发起回滚下线（第一阶段：回滚中，旧批仍可补投）。"""
    return RECOVERY_SERVICE.begin_rollback(integration_id, payload.reason)


@router.post("/integrations/{integration_id}/rollback/complete")
def complete_rollback(integration_id: int, payload: CompleteRollbackPayload) -> dict[str, Any]:
    """完成回滚（第二阶段：已下线），终止在途旧批并登记待续办记录。"""
    return RECOVERY_SERVICE.complete_rollback(
        integration_id, replacement_id=payload.replacement_id, conclusion=payload.conclusion)


@router.get("/integrations/{integration_id}/lifecycle")
def rollback_lifecycle(integration_id: int) -> dict[str, Any]:
    """回查配置的持久化回滚结论与替换配置登记情况。"""
    lifecycle = RECOVERY_SERVICE.recovery.get_integration(integration_id)
    if lifecycle is None:
        return {"ok": True, "integration_id": integration_id, "rollback_phase": None}
    return {"ok": True, **lifecycle}


@router.get("/integrations/{replacement_id}/replacement-status")
def replacement_status(replacement_id: int) -> dict[str, Any]:
    """替换配置何时能接新单：仅已上线状态可承接，且不并入原配置旧批结论。"""
    return RECOVERY_SERVICE.replacement_status(replacement_id)
