"""export/summary 경계 구현 회귀시험(2027-01-02 유휴).

기존 문제: 빈·깨진 로그가 공개본을 0건으로 덮거나 export 전체를
죽였고, 날짜 다른 ML 그림자 쌍이 정상 차이로 공개됐으며,
비공개 파일 하나가 깨지면 이후 실행이 반복 실패했고, 보유
파일을 못 읽는 것이 보유 없음으로 둔갑했다.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from export_ops import export, fetch_holdings  # noqa: E402
from llm_warning_pipeline import collect, collect_codes_with_status  # noqa: E402
from summary import load_logs_with_diagnostics, summarize  # noqa: E402

DECISION = {"record_type": "decision", "date": "2027-01-04",
            "run_at": "2027-01-04T09:30:00+09:00",
            "stock_code": "000001", "corp_name": "테스트",
            "blocked": False, "ordered": False}


def _write_log(d, records, name="decisions-20270104.jsonl"):
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        for r in records:
            f.write(r if isinstance(r, str)
                    else json.dumps(r, ensure_ascii=False) + "\n")


class ExportHoldTest(unittest.TestCase):
    def test_empty_logs_hold_last_good_public(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "ops_summary.json")
            _write_log(d, [DECISION])
            export(log_dir=d, out_path=out, fetch=False)
            os.unlink(os.path.join(d, "decisions-20270104.jsonl"))
            payload = export(log_dir=d, out_path=out, fetch=False)
            self.assertEqual(payload["summary_status"], "held")
            self.assertEqual(payload["total_decisions"], 1)
            self.assertIn("no_log_files", payload["held_reasons"])
            with open(out, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["total_decisions"], 1)

    def test_corrupt_line_holds_not_crashes(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "ops_summary.json")
            _write_log(d, [DECISION, "{bad}\n"])
            payload = export(log_dir=d, out_path=out, fetch=False)
            self.assertEqual(payload["summary_status"], "held")
            self.assertIn("corrupt_lines", payload["held_reasons"])

    def test_incomplete_tail_is_not_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [DECISION, '{"record_type": "decis'])
            records, diag = load_logs_with_diagnostics(d)
            self.assertEqual(len(records), 1)
            self.assertEqual(diag["incomplete_tail_count"], 1)
            self.assertEqual(diag["hold_reasons"], [])

    def test_string_blocked_is_invalid_field(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [{**DECISION, "blocked": "false"}])
            _records, diag = load_logs_with_diagnostics(d)
            self.assertIn("invalid_fields", diag["hold_reasons"])
        s = summarize([{**DECISION, "blocked": "false"}])
        self.assertEqual(s["blocked_count"], 0)


class MlPairGateTest(unittest.TestCase):
    def _shadow(self, profile, day, equity):
        return {"record_type": "shadow", "date": day,
                "profile": profile, "status": "virtual_v2",
                "shadow_version": 2,
                "shadow_start_date": "2027-01-04",
                "config": {"total_budget": 10_000_000},
                "equity_krw": equity, "return_pct": 0.0,
                "max_drawdown_pct": 0.0, "invested_pct": 0.0}

    def test_date_mismatch_pair_held(self):
        s = summarize([self._shadow("ml_brake", "2027-01-05", 110),
                       self._shadow("ml_no_brake", "2027-01-04", 100)])
        self.assertIsNone(s["ml_shadow_pair"])
        self.assertEqual(s["ml_shadow_pair_status"], "date_mismatch")

    def test_same_condition_pair_computed(self):
        s = summarize([self._shadow("ml_brake", "2027-01-05", 110),
                       self._shadow("ml_no_brake", "2027-01-05", 100)])
        self.assertEqual(s["ml_shadow_pair"]["equity_diff_krw"], 10)
        self.assertEqual(s["ml_shadow_pair_status"], "ok")


class PrivateSectionTest(unittest.TestCase):
    def test_broken_private_shapes_do_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [DECISION])
            with open(os.path.join(
                    d, "shadow-plan-v2-bold-20270104.json"), "w") as f:
                json.dump([], f)
            with open(os.path.join(d, "portfolio_private.json"),
                      "w") as f:
                json.dump([], f)
            out = os.path.join(d, "ops_summary.json")
            payload = export(log_dir=d, out_path=out, fetch=False)
            self.assertEqual(payload["summary_status"], "fresh")
            self.assertTrue(payload["holdings_unknown"])
            self.assertIsNone(payload["holdings_count"])
            self.assertIn("shadow_plans", payload["section_errors"])

    def test_cash_failure_separate_and_no_d2_substitute(self):
        class Client:
            mock = True

            def holdings_detail(self):
                return [{"stock_code": "000001", "corp_name": "테스트",
                         "qty": 1, "purchase_price": 100,
                         "eval_amount": 110, "profit_rate_pct": 10.0}]

            def cash_detail(self):
                return {"deposit_krw": 500}

        h = fetch_holdings(Client())
        self.assertFalse(h["holdings_stale"])
        self.assertIsNone(h["cash_krw"])
        self.assertEqual(h["deposit_krw"], 500)

    def test_non_mock_client_rejected(self):
        class Client:
            mock = False

            def holdings_detail(self):
                return []

        with self.assertRaises(RuntimeError):
            fetch_holdings(Client())


class CollectStatusTest(unittest.TestCase):
    def test_unknown_holdings_partial_with_plan(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump({"items": [{"stock_code": "000002"}]}, f)
            codes, status = collect_codes_with_status(d)
            self.assertEqual(codes, {"000002": "target"})
            self.assertEqual(status["completeness"], "partial")
            result = collect(log_dir=d, fetch=lambda c, today=None: [])
            self.assertIsNotNone(result["collect_error"])
            self.assertEqual(len(result["candidates"]), 1)

    def test_unknown_holdings_no_plan_is_unknown_not_empty_ok(self):
        with tempfile.TemporaryDirectory() as d:
            codes, status = collect_codes_with_status(d)
            self.assertEqual(codes, {})
            self.assertEqual(status["completeness"], "unknown")



class ReviewFixTest(unittest.TestCase):
    def test_unknown_holdings_stays_unknown_on_rerun(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [DECISION])
            out = os.path.join(d, "ops_summary.json")
            first = export(log_dir=d, out_path=out, fetch=False)
            second = export(log_dir=d, out_path=out, fetch=False)
            self.assertTrue(first["holdings_unknown"])
            self.assertTrue(second["holdings_unknown"])
            self.assertIsNone(second["holdings_count"])

    def test_bad_plan_code_is_partial_not_complete(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "portfolio_private.json"),
                      "w") as f:
                json.dump({"holdings": [],
                           "holdings_updated_at":
                           "2027-01-04T09:00:00+09:00"}, f)
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump({"items": [{}, {"stock_code": "000002"}]}, f)
            codes, status = collect_codes_with_status(d)
            self.assertEqual(codes, {"000002": "target"})
            self.assertEqual(status["completeness"], "partial")
            self.assertEqual(status["plan_status"], "error")

    def test_null_blocked_holds(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [{**DECISION, "blocked": None}])
            _records, diag = load_logs_with_diagnostics(d)
            self.assertIn("invalid_fields", diag["hold_reasons"])

    def test_non_utf8_log_holds_not_crashes(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      "wb") as f:
                f.write(b'{"date": "2027-01-04"}\n\xff\n')
            payload = export(log_dir=d,
                             out_path=os.path.join(d, "ops.json"),
                             fetch=False)
            self.assertEqual(payload["summary_status"], "held")

    def test_private_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [DECISION])
            target = os.path.join(d, "elsewhere.json")
            with open(target, "w") as f:
                f.write("{}")
            os.symlink(target,
                       os.path.join(d, "portfolio_private.json"))
            with self.assertRaises(ValueError):
                export(log_dir=d, out_path=os.path.join(d, "ops.json"),
                       fetch=False)


class ReviewFix2Test(unittest.TestCase):
    def test_non_string_record_type_holds_not_crashes(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [{**DECISION, "record_type": []}])
            _records, diag = load_logs_with_diagnostics(d)
            self.assertIn("invalid_fields", diag["hold_reasons"])

    def test_balanced_broken_tail_is_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            _write_log(d, [DECISION, '{"x":}'])
            _records, diag = load_logs_with_diagnostics(d)
            self.assertIn("corrupt_lines", diag["hold_reasons"])

    def test_quarantine_approved_line_skipped(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            bad = json.dumps({**DECISION, "dry_run": True})
            _write_log(d, [DECISION, bad + "\n"])
            with open(os.path.join(d, "summary_quarantine.json"),
                      "w") as f:
                json.dump([{
                    "file": "decisions-20270104.jsonl",
                    "line_sha256": hashlib.sha256(
                        bad.encode()).hexdigest(),
                    "reason": "테스트 dry-run 기록",
                    "approved_by": "user", "date": "2027-01-02"}], f)
            records, diag = load_logs_with_diagnostics(d)
            self.assertEqual(diag["hold_reasons"], [])
            self.assertEqual(diag["quarantined_count"], 1)
            self.assertEqual(len(records), 1)


if __name__ == "__main__":
    unittest.main()
