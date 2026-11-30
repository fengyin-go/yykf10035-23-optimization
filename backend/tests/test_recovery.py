"""同步失败恢复领域逻辑与回滚生命周期的回归测试（标准库 unittest，无额外依赖）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.recovery.store import RecoveryStore
from app.seed import SEED_ROWS
from app.services.integration import IntegrationService
from app.services.recovery import (
    BATCH_TERMINATED,
    RESULT_DELIVERED,
    RESULT_PENDING,
    RESULT_RESUME,
    SyncRecoveryService,
)
from app.store import store


def reset_seed_store() -> None:
    """把内存仓库重置为示例数据，隔离各用例。"""
    store._tables = {  # noqa: SLF001 - 测试需要直接重置仓库
        name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
    }


class RecoveryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        reset_seed_store()
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.recovery_store = RecoveryStore(self.dir)
        self.svc = SyncRecoveryService(self.recovery_store)
        self.integration_svc = IntegrationService(self.recovery_store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def open_two_observation_batch(self, integration_id: int = 1) -> str:
        result = self.svc.open_batch(
            integration_id, level="L4",
            observations=[{"observation_id": "OBS-1"}, {"observation_id": "OBS-2"}],
        )
        self.assertTrue(result["ok"], result)
        token = result["batch"]["batch_no"]
        self.svc.submit_observation(token, "OBS-1")
        self.svc.submit_observation(token, "OBS-2", interrupt=True)
        return token


class PersistenceAndIdempotencyTests(RecoveryTestBase):
    def test_each_observation_result_persisted_immediately(self) -> None:
        token = self.open_two_observation_batch()
        # 用一个新的仓库实例读取同一份磁盘文件，模拟每次受理后立即落盘
        reloaded = RecoveryStore(self.dir).get_batch(token)
        results = [item["result"] for item in reloaded["observations"]]
        self.assertEqual(results, [RESULT_DELIVERED, RESULT_PENDING])
        self.assertEqual(reloaded["cursor"], 1)  # 队列处理位置停在第二笔

    def test_duplicate_submit_keeps_single_result(self) -> None:
        token = self.open_two_observation_batch()
        again = self.svc.submit_observation(token, "OBS-1")
        self.assertTrue(again.get("deduplicated"))
        batch = self.svc.recovery.get_batch(token)
        obs1 = [o for o in batch["observations"] if o["observation_id"] == "OBS-1"]
        self.assertEqual(len(obs1), 1)
        self.assertEqual(obs1[0]["attempts"], 1)

    def test_invalid_token_rejected(self) -> None:
        self.assertFalse(self.svc.recover_by_token("NO-SUCH")["ok"])
        self.assertFalse(self.svc.retry_batch("NO-SUCH")["ok"])


class RollbackRetryRaceTests(RecoveryTestBase):
    def test_retry_during_rolling_back_delivers_to_old_target(self) -> None:
        token = self.open_two_observation_batch()
        self.svc.begin_rollback(1)
        retry = self.svc.retry_batch(token)
        self.assertTrue(retry["old_target_available"])
        results = {o["observation_id"]: o["result"] for o in retry["batch"]["observations"]}
        self.assertEqual(results, {"OBS-1": RESULT_DELIVERED, "OBS-2": RESULT_DELIVERED})
        self.assertEqual(retry["batch"]["status"], "已办结")
        # 重复重试不再受理，每条观测仍只有一份结果
        again = self.svc.retry_batch(token)
        self.assertTrue(all(d["decision"] == "重复已受理" for d in again["decisions"]))
        attempts = {o["observation_id"]: o["attempts"] for o in again["batch"]["observations"]}
        self.assertEqual(attempts, {"OBS-1": 1, "OBS-2": 2})

    def test_rollback_completes_first_terminates_and_hands_back(self) -> None:
        token = self.open_two_observation_batch()
        self.svc.begin_rollback(1)
        done = self.svc.complete_rollback(1)
        self.assertEqual(done["lifecycle"]["rollback_phase"], "offline")
        self.assertIn(token, done["terminated_batches"])
        # 重试此时才到达：旧目标不可补投
        retry = self.svc.retry_batch(token)
        self.assertFalse(retry["old_target_available"])
        self.assertEqual(retry["code"], "batch_terminated")
        results = {o["observation_id"]: o["result"] for o in retry["batch"]["observations"]}
        self.assertEqual(results, {"OBS-1": RESULT_DELIVERED, "OBS-2": RESULT_RESUME})
        self.assertEqual(retry["batch"]["status"], BATCH_TERMINATED)
        # 第二笔仍可凭凭证找到仍需交付的原记录
        hand_back = [o["observation_id"] for o in retry["hand_back"]]
        self.assertEqual(hand_back, ["OBS-2"])
        # 已终止批次拒绝继续向旧目标补投
        self.assertEqual(
            self.svc.submit_observation(token, "OBS-2")["code"], "batch_terminated")

    def test_finished_batch_not_retroactively_terminated(self) -> None:
        token = self.open_two_observation_batch()
        self.svc.begin_rollback(1)
        self.svc.retry_batch(token)  # 回滚中已补投完毕
        done = self.svc.complete_rollback(1)
        self.assertEqual(done["terminated_batches"], [])
        view = self.svc.recover_by_token(token)["resume"]
        self.assertEqual(view["batch_status"], "已办结")
        self.assertEqual(self.svc.resume_sync(token)["action"], "finish")


class RollbackLifecycleTests(RecoveryTestBase):
    def test_no_new_batch_or_sync_after_rollback_starts_or_completes(self) -> None:
        self.svc.open_batch(2)
        self.svc.begin_rollback(2)
        blocked = self.svc.open_batch(2)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "config_rolling_back")
        self.assertFalse(
            self.integration_svc.trigger_sync_for_integration(2)["success"])
        self.svc.complete_rollback(2)
        offline = self.svc.open_batch(2)
        self.assertEqual(offline["code"], "config_offline")

    def test_integration_action_path_drives_lifecycle(self) -> None:
        entry, message = self.integration_svc.run_action(1, "回滚下线")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "回滚中")
        entry, _ = self.integration_svc.run_action(1, "完成回滚")
        self.assertEqual(entry["status"], "已下线")
        # 重复回滚被拒绝，结论只有一份
        again, msg = self.integration_svc.run_action(1, "回滚下线")
        self.assertIsNone(again)
        self.assertIn("不能重复回滚", msg)

    def test_replacement_must_be_online_and_keeps_old_conclusions_separate(self) -> None:
        self.svc.open_batch(1, observations=[{"observation_id": "X-1"}])
        # 替换配置#2 仍在调试中，不能登记承接
        not_ready = self.svc.complete_rollback(1, replacement_id=2)
        self.assertEqual(not_ready["code"], "replacement_not_ready")
        self.assertFalse(self.svc.replacement_status(2)["ready"])
        # 上线后可承接新单
        self.integration_svc.run_action(2, "确认上线")
        self.assertTrue(self.svc.replacement_status(2)["ready"])
        done = self.svc.complete_rollback(1, replacement_id=2)
        self.assertEqual(done["lifecycle"]["replacement_id"], 2)
        # 替换配置开立的是自己的新批次，旧批结论仍挂在原配置凭证下
        new_batch = self.svc.open_batch(2, observations=[{"observation_id": "N-1"}])
        self.assertEqual(new_batch["batch"]["integration_id"], 2)
        old = self.svc.list_recovery_batches(integration_id=1)["items"]
        self.assertTrue(all(b["integration_id"] == 1 for b in old))


class ResumeAndRestartTests(RecoveryTestBase):
    def test_resume_matches_integration_page_conclusion(self) -> None:
        token = self.open_two_observation_batch()
        self.svc.begin_rollback(1)
        self.svc.complete_rollback(1)
        resume = self.svc.resume_sync(token)
        self.assertEqual(resume["action"], "hand_back")
        self.assertEqual(resume["integration_page_status"], "已下线")
        self.assertEqual(resume["hand_back_count"], 1)
        self.assertTrue(resume["offline_conclusion"])

    def test_restart_restores_queue_position_results_and_rollback(self) -> None:
        token = self.open_two_observation_batch()
        self.svc.begin_rollback(1)
        self.svc.complete_rollback(1)
        # 模拟进程重启：内存仓库回到 seed，新的恢复仓库从同一目录加载
        reset_seed_store()
        restarted_store = RecoveryStore(self.dir)
        restarted = SyncRecoveryService(restarted_store)
        restored = restarted.restore_on_startup()
        self.assertEqual(restored["restored"], [{"integration_id": 1, "status": "已下线"}])
        self.assertEqual(store.find("integration", 1)["status"], "已下线")
        view = restarted.recover_by_token(token)["resume"]
        self.assertEqual(view["cursor"], 1)
        results = {o["observation_id"]: o["result"] for o in view["observations"]}
        self.assertEqual(results, {"OBS-1": RESULT_DELIVERED, "OBS-2": RESULT_RESUME})
        self.assertEqual(restarted.resume_sync(token)["action"], "hand_back")
        # 重启后仍不能为下线配置开新批次
        self.assertEqual(restarted.open_batch(1)["code"], "config_offline")


if __name__ == "__main__":
    unittest.main()
