"""write-ahead 경계(2027-01-01 유휴): 의도 기록 성공이 곧
독자가 읽을 수 있는 보류 기록이어야 한다."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from order_ledger import append_order_intent, intent_fields  # noqa: E402
import daily_run as dr  # noqa: E402
from execution_window import save_plan  # noqa: E402


def intent(**kw):
    return {"date": "2027-01-04", "stock_code": "005930",
            **intent_fields("sell", "i-1"), **kw}


class AppendOrderIntentBoundaryTest(unittest.TestCase):
    def test_rejects_traversal_and_bad_names(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("../escape.jsonl", "decisions-20261340.jsonl",
                         "other-20270104.jsonl", "decisions-20270104.json",
                         "decisions-20270104.jsonl\n"):
                self.assertFalse(append_order_intent(d, name, intent()), name)
            self.assertEqual(os.listdir(d), [])

    def test_rejects_unreadable_records(self):
        with tempfile.TemporaryDirectory() as d:
            bad = [["not-dict"], {"n": 1}, 
                   intent(intent_id=""), intent(order_side="hold"),
                   intent(stock_code="")]
            for rec in bad:
                self.assertFalse(append_order_intent(
                    d, "decisions-20270104.jsonl", rec), rec)

    def test_rejects_symlink_log(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "target.jsonl")
            open(target, "w").close()
            os.symlink(target, os.path.join(d, "decisions-20270104.jsonl"))
            self.assertFalse(append_order_intent(
                d, "decisions-20270104.jsonl", intent()))
            self.assertEqual(open(target).read(), "")

    def test_outcome_record_accepted_and_readable(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(append_order_intent(
                d, "decisions-20270104.jsonl", intent()))
            outcome = {"record_type": "sell", "date": "2027-01-04",
                       "stock_code": "005930",
                       "order_side": "sell", "intent_id": "i-1",
                       "ledger_stage": "accepted_unconfirmed",
                       "order_submitted": True, "order_accepted": True}
            self.assertTrue(append_order_intent(
                d, "decisions-20270104.jsonl", outcome))
            rows = [json.loads(ln) for ln in open(
                os.path.join(d, "decisions-20270104.jsonl"))]
            self.assertEqual([r["intent_id"] for r in rows], ["i-1", "i-1"])


class BatchAppendBoundaryTest(unittest.TestCase):
    def test_symlink_batch_append_raises(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "target.jsonl")
            open(target, "w").close()
            link = os.path.join(d, "intraday-20270104.jsonl")
            os.symlink(target, link)
            with self.assertRaises(OSError):
                dr._append_jsonl_records(link, [{"n": 1}])
            self.assertEqual(open(target).read(), "")


class SavePlanBoundaryTest(unittest.TestCase):
    def test_tmp_symlink_does_not_overwrite_victim(self):
        with tempfile.TemporaryDirectory() as d:
            victim = os.path.join(d, "victim.txt")
            with open(victim, "w") as f:
                f.write("keep")
            os.symlink(victim, os.path.join(d, "plan-20270104.json.tmp"))
            save_plan(d, {"plan_date": "2027-01-04", "items": []})
            self.assertEqual(open(victim).read(), "keep")
            self.assertTrue(os.path.exists(
                os.path.join(d, "plan-20270104.json")))

    def test_plan_date_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                save_plan(d, {"plan_date": "../../x", "items": []})



class ReviewFixTest(unittest.TestCase):
    def test_nan_extra_field_sanitized_not_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(append_order_intent(
                d, "decisions-20270104.jsonl",
                intent(return_msg=float("nan"))))
            row = json.loads(open(os.path.join(
                d, "decisions-20270104.jsonl")).readline())
            self.assertIsNone(row["return_msg"])

    def test_intent_without_date_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            rec = intent()
            del rec["date"]
            self.assertFalse(append_order_intent(
                d, "decisions-20270104.jsonl", rec))

    def test_past_reconciliation_does_not_release_new_ordering(self):
        from execution_window import load_unresolved_buy_codes
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "record_type": "reconciliation",
                    "date": "2027-01-04",
                    "run_at": "2027-01-04T10:05:00+09:00",
                    "stock_code": "005930", "order_side": "buy",
                    "reconciliation_resolved": True,
                    "reconciliation_outcome": "not_submitted"}) + "\n")
            with open(os.path.join(d, "plan-20270104.json"),
                      "w", encoding="utf-8") as f:
                json.dump({
                    "created_at": "2027-01-04T09:00:00+09:00",
                    "items": [{"stock_code": "005930",
                               "status": "ordering",
                               "ordering_at":
                                   "2027-01-04T10:10:00+09:00"}]}, f)
            self.assertIn("005930", load_unresolved_buy_codes(d))

    def test_utf8_torn_log_is_unreadable_hold(self):
        from execution_window import load_unresolved_buy_codes
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      "wb") as f:
                f.write("한글".encode("utf-8")[:-1] + b"\n")
            self.assertIn("__log_unreadable__",
                          load_unresolved_buy_codes(d))


class OrderingReleaseTimeTest(unittest.TestCase):
    def _codes(self, resolved_run_at, ordering_at):
        from execution_window import load_unresolved_buy_codes
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "record_type": "reconciliation",
                    "date": "2027-01-04", "run_at": resolved_run_at,
                    "stock_code": "005930", "order_side": "buy",
                    "reconciliation_resolved": True,
                    "reconciliation_outcome": "not_submitted"}) + "\n")
            with open(os.path.join(d, "plan-20270104.json"),
                      "w", encoding="utf-8") as f:
                json.dump({
                    "created_at": "2027-01-04T09:00:00+09:00",
                    "items": [{"stock_code": "005930",
                               "status": "ordering",
                               "ordering_at": ordering_at}]}, f)
            return load_unresolved_buy_codes(d)

    def test_naive_reconciliation_before_ordering_holds(self):
        self.assertIn("005930", self._codes(
            "2027-01-04T08:30:00", "2027-01-04T09:05:00+09:00"))

    def test_broken_ordering_at_holds(self):
        self.assertIn("005930", self._codes(
            "2027-01-05T08:30:00+09:00", "broken"))

    def test_reconciliation_after_ordering_releases(self):
        self.assertNotIn("005930", self._codes(
            "2027-01-04T11:00:00+09:00",
            "2027-01-04T10:10:00+09:00"))


class CorruptExistingPlanTest(unittest.TestCase):
    def test_corrupt_plan_not_overwritten(self):
        from daily_run import run_daily
        scores = {"005930": {"band": "safe", "z2": 7.97,
                             "impairment_pct": -10.0,
                             "bsns_year": 2025,
                             "companies": {"corp_name": "삼성전자"}}}

        class FakeClient:
            mock = True

            def stock_info(self, code):
                return {"cur_prc": "-100000"}

            def order(self, *a, **k):
                raise AssertionError("주문하면 안 된다")

            def holdings(self):
                return set()

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "plan-20270104.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken")
            run_daily(["005930"], scores=scores, execute=True,
                      plan_only=True, client=FakeClient(), log_dir=d,
                      run_date="2027-01-04")
            self.assertEqual(open(path, encoding="utf-8").read(),
                             "{broken")


class CorruptCreatedAtTest(unittest.TestCase):
    def test_missing_ordering_at_past_reconciliation_holds(self):
        t = OrderingReleaseTimeTest()
        self.assertIn("005930", t._codes(
            "2027-01-04T10:05:00+09:00", None))

    def test_broken_created_at_plan_halts(self):
        from execution_window import load_unresolved_buy_codes
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "plan-20270104.json"),
                      "w", encoding="utf-8") as f:
                json.dump({"created_at": "broken",
                           "plan_date": "2027-01-04",
                           "items": [{"stock_code": "005930",
                                      "status": "ordering",
                                      "ordering_at":
                                          "2027-01-04T10:10:00+09:00"}]},
                          f)
            self.assertIn("__plan_unreadable__",
                          load_unresolved_buy_codes(d))


if __name__ == "__main__":
    unittest.main()
