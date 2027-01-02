import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ops_runner  # noqa: E402
from ops_guard import KST, claim_marker, guard, slot_for  # noqa: E402

UTC = timezone.utc
# 2026-12-30 수요일 10:00 KST = 01:00 UTC, 거래일·장시간
NOW_KST = datetime(2026, 12, 30, 10, 0, tzinfo=KST)


class GuardBoundaryTest(unittest.TestCase):
    def test_unknown_mode_raises_value_error(self):
        with self.assertRaises(ValueError):
            guard("bogus", NOW_KST)

    def test_slot_same_instant_any_timezone(self):
        self.assertEqual(slot_for("intraday", NOW_KST),
                         slot_for("intraday", NOW_KST.astimezone(UTC)))
        self.assertEqual(slot_for("daily", NOW_KST), "20261230")

    def test_marker_blocks_across_timezones(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNotNone(claim_marker(d, "intraday", NOW_KST))
            self.assertIsNone(
                claim_marker(d, "intraday", NOW_KST.astimezone(UTC)))

    def test_broken_marker_write_does_not_block_slot(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("ops_guard.json.dump",
                            side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    claim_marker(d, "intraday", NOW_KST)
            self.assertIsNotNone(claim_marker(d, "intraday", NOW_KST))


class RunnerBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(ops_runner, "LOG_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _latest(self, job):
        path = os.path.join(self.tmp.name, "run_results",
                            f"latest-{job}.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def test_unknown_job_raises(self):
        with self.assertRaises(ValueError):
            ops_runner.run_job("bogus", now=NOW_KST)

    def test_skipped_does_not_overwrite_latest(self):
        ok = {"job": "daily", "status": "ok"}
        ops_runner._write_result("daily", ok)
        night = datetime(2026, 12, 30, 2, 0, tzinfo=KST)
        result = ops_runner.run_job("daily", now=night)
        self.assertEqual(result["status"], "skipped_guard")
        self.assertEqual(self._latest("daily")["status"], "ok")

    def test_duplicate_does_not_overwrite_latest(self):
        claim_marker(self.tmp.name, "daily", NOW_KST)
        ops_runner._write_result("daily", {"job": "daily", "status": "ok"})
        result = ops_runner.run_job("daily", now=NOW_KST)
        self.assertEqual(result["status"], "duplicate_skipped")
        self.assertEqual(self._latest("daily")["status"], "ok")

    def test_timeout_keeps_partial_output_and_marker(self):
        import subprocess
        exc = subprocess.TimeoutExpired(
            cmd=["x"], timeout=1800, output=b"partial-out",
            stderr="partial-err")
        with mock.patch.object(ops_runner.subprocess, "run",
                               side_effect=exc):
            result = ops_runner.run_job("intraday", now=NOW_KST)
        self.assertEqual(result["status"], "timeout_unknown")
        self.assertIn("partial-out", result["steps"][0]["stdout_tail"])
        self.assertIn("partial-err", result["steps"][0]["stderr_tail"])
        # 미대조 timeout_unknown이 남아 재진입이 막힌다
        again = ops_runner.run_job("intraday", now=NOW_KST)
        self.assertEqual(again["status"], "blocked_unknown")
        # 대조 완료(.ack) 후에는 다음 슬롯 실행이 가능하다
        marker_dir = os.path.join(self.tmp.name, "run_markers")
        for name in os.listdir(marker_dir):
            if name.endswith(".json"):
                open(os.path.join(marker_dir, name + ".ack"), "w").close()
        later = NOW_KST + timedelta(hours=1)
        proc = mock.Mock(returncode=0, stdout="done", stderr="")
        with mock.patch.object(ops_runner.subprocess, "run",
                               return_value=proc):
            freed = ops_runner.run_job("intraday", now=later)
        self.assertEqual(freed["status"], "ok")

    def test_result_write_failure_reported_not_raised(self):
        proc = mock.Mock(returncode=0, stdout="done", stderr="")
        with mock.patch.object(ops_runner.subprocess, "run",
                               return_value=proc), \
                mock.patch.object(ops_runner, "_write_result",
                                  side_effect=OSError("read-only")):
            result = ops_runner.run_job("intraday", now=NOW_KST)
        self.assertEqual(result["status"], "ok")
        self.assertIn("read-only", result["result_write_error"])

    def test_utc_now_normalized_to_kst_slot(self):
        proc = mock.Mock(returncode=0, stdout="done", stderr="")
        with mock.patch.object(ops_runner.subprocess, "run",
                               return_value=proc):
            result = ops_runner.run_job(
                "intraday", now=NOW_KST.astimezone(UTC))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["started_at"].endswith("+09:00"))


class ReviewFixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(ops_runner, "LOG_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_jan4_late_open_blocks_daily_too(self):
        before = datetime(2027, 1, 4, 9, 30, tzinfo=KST)
        self.assertFalse(guard("daily", before)["allowed"])
        self.assertFalse(guard("intraday", before)["allowed"])
        after = datetime(2027, 1, 4, 10, 5, tzinfo=KST)
        self.assertTrue(guard("daily", after)["allowed"])

    def test_busy_lock_skips_without_marker(self):
        held = ops_runner._acquire_exec_lock()
        self.assertIsNotNone(held)
        try:
            result = ops_runner.run_job("intraday", now=NOW_KST)
        finally:
            held.close()
        self.assertEqual(result["status"], "busy_skipped")
        # 마커가 없어 같은 슬롯 재시도가 가능하다
        proc = mock.Mock(returncode=0, stdout="done", stderr="")
        with mock.patch.object(ops_runner.subprocess, "run",
                               return_value=proc):
            again = ops_runner.run_job("intraday", now=NOW_KST)
        self.assertEqual(again["status"], "ok")

    def test_now_for_test_requires_check_only(self):
        argv = ["ops_runner.py", "daily",
                "--now-for-test", "2026-12-30T10:00:00+09:00"]
        with mock.patch.object(sys, "argv", argv):
            with self.assertRaises(SystemExit):
                ops_runner.main()


if __name__ == "__main__":
    unittest.main()
