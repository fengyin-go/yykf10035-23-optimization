"""同步恢复持久化仓库。

设计目标（对应回滚下线与同步恢复需求）：

* 每一笔观测受理结果都立即落盘，进程重启后仍可凭同步恢复凭证找回队列位置与上次结果；
* 写入采用临时文件 + 原子替换，避免中断时产生半截文件；
* 所有变更经同一把锁串行化，回滚与同批重试在途冲突时由顺序决定唯一结论；
* 集成配置的回滚结论一并持久化，重启后覆盖内存示例数据，保证集成页结论与恢复判断一致。

真实项目里这里会换成数据库事务；当前实现只依赖标准库，克隆即可运行。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


def default_data_dir() -> Path:
    """恢复数据目录，可用环境变量 INTEGRATION_RECOVERY_DIR 指向独立目录（便于测试重启）。"""
    return Path(os.environ.get("INTEGRATION_RECOVERY_DIR", Path(__file__).resolve().parent / "data"))


class RecoveryStore:
    """线程安全的 JSON 文档仓库，整份文档一次原子落盘。"""

    def __init__(self, data_dir: str | os.PathLike[str] | None = None) -> None:
        self._dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self._path = self._dir / "recovery.json"
        self._lock = threading.RLock()
        self._doc: dict[str, Any] = {
            "batches": {},          # batch_no -> 发运批文档
            "integrations": {},     # integration_id -> 回滚生命周期文档
            "seq": {"batch": 0},
        }
        self._load()

    # ------------------------------------------------------------------ 基础读写
    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (json.JSONDecodeError, OSError):
            # 落盘采用原子替换，正常不会损坏；损坏时退化为空仓库，避免阻断启动。
            return
        if isinstance(doc, dict):
            self._doc["batches"] = doc.get("batches", {}) or {}
            self._doc["integrations"] = doc.get("integrations", {}) or {}
            seq = doc.get("seq", {}) or {}
            self._doc["seq"] = {"batch": int(seq.get("batch", 0))}

    def _flush(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(self._doc, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def snapshot(self) -> dict[str, Any]:
        """供启动恢复等只读场景使用的深拷贝。"""
        with self._lock:
            return json.loads(json.dumps(self._doc, ensure_ascii=False))

    # ------------------------------------------------------------------ 发运批
    def next_batch_seq(self) -> int:
        with self._lock:
            self._doc["seq"]["batch"] += 1
            self._flush()
            return int(self._doc["seq"]["batch"])

    def get_batch(self, batch_no: str) -> dict[str, Any] | None:
        with self._lock:
            batch = self._doc["batches"].get(batch_no)
            return json.loads(json.dumps(batch, ensure_ascii=False)) if batch else None

    def list_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                json.loads(json.dumps(batch, ensure_ascii=False))
                for batch in self._doc["batches"].values()
            ]

    def put_batch(self, batch: dict[str, Any]) -> None:
        with self._lock:
            self._doc["batches"][batch["batch_no"]] = batch
            self._flush()

    def update_batch(self, batch_no: str, mutator) -> dict[str, Any] | None:
        """在锁内对发运批文档做一次就地变更并落盘，返回变更后的副本。"""
        with self._lock:
            batch = self._doc["batches"].get(batch_no)
            if batch is None:
                return None
            mutator(batch)
            self._flush()
            return json.loads(json.dumps(batch, ensure_ascii=False))

    # ------------------------------------------------------------------ 集成回滚生命周期
    def get_integration(self, integration_id: int) -> dict[str, Any] | None:
        with self._lock:
            doc = self._doc["integrations"].get(str(integration_id))
            return json.loads(json.dumps(doc, ensure_ascii=False)) if doc else None

    def all_integrations(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._doc["integrations"], ensure_ascii=False))

    def upsert_integration(self, integration_id: int, mutator) -> dict[str, Any]:
        """在锁内读取/创建集成生命周期文档，变更后落盘。"""
        with self._lock:
            key = str(integration_id)
            doc = self._doc["integrations"].setdefault(key, {
                "integration_id": integration_id,
                "rollback_phase": None,        # None | rolling_back | offline
                "rollback_reason": None,
                "offline_conclusion": None,
                "replacement_id": None,
                "updated_at": None,
            })
            mutator(doc)
            self._flush()
            return json.loads(json.dumps(doc, ensure_ascii=False))
