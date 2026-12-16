"""调度任务日志降噪：空跑不落库，失败必须留痕。"""
import unittest
from unittest.mock import patch

from app.services.audit import audit_system_task


class _Collector:
    def __init__(self):
        self.records = []

    def enqueue(self, record):
        self.records.append(record)
        return True


class SystemTaskNoiseTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, body):
        collector = _Collector()
        with patch("app.services.audit.audit_service", collector):
            await body()
        return collector.records

    async def test_idle_cycle_is_not_logged(self):
        async def idle():
            async with audit_system_task(
                "system.member.warranty_auto_kick", "system_task"
            ) as audit:
                audit.update({"scanned": 10, "processed": 0, "failed": 0})
                audit["_audit_skip"] = True

        self.assertEqual(await self._run(idle), [])

    async def test_cycle_with_real_work_is_logged(self):
        async def working():
            async with audit_system_task(
                "system.member.warranty_auto_kick", "system_task"
            ) as audit:
                audit.update({"scanned": 10, "processed": 2, "failed": 0})
                audit["_audit_skip"] = False

        records = await self._run(working)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].action, "system.member.warranty_auto_kick")
        self.assertEqual(records[0].result, "success")
        self.assertEqual(records[0].details.get("processed"), 2)

    async def test_failure_is_logged_even_when_marked_idle(self):
        """失败必须留下证据，不能被降噪规则吞掉。"""

        async def broken():
            async with audit_system_task("system.x", "system_task") as audit:
                audit["_audit_skip"] = True
                raise RuntimeError("boom")

        collector = _Collector()
        with patch("app.services.audit.audit_service", collector):
            with self.assertRaises(RuntimeError):
                await broken()
        self.assertEqual(len(collector.records), 1)
        self.assertEqual(collector.records[0].result, "error")
        self.assertEqual(collector.records[0].error_code, "RuntimeError")


if __name__ == "__main__":
    unittest.main()
