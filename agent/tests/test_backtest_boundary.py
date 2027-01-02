"""backtest 계열 경계(2027-01-01 유휴): 깨진 입력이 검증 숫자를
조용히 바꾸거나 동결 행을 지우지 못하게 한다. DB 접속 없음."""

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KST = timezone(timedelta(hours=9))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pb = _load("price_backtest")
bt = _load("backtest")


def epoch(y, m, d):
    return int(datetime(y, m, d, tzinfo=KST).timestamp())


HEADER = ("corp_code,stock_code,corp_name,bsns_year,signal_dt,y,z2,"
          "impairment_pct,decile\n")


def run_pb(rows_csv, caches):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for code, pairs in caches.items():
            (tmp / f"{code}.json").write_text(json.dumps(
                {"code": code, "suffix": "KS", "pairs": pairs}),
                encoding="utf-8")
        sig = tmp / "signals.csv"
        sig.write_text(HEADER + rows_csv, encoding="utf-8")
        return pb.run(sig, tmp)


GOOD = [[epoch(2025, 1, 3), 100.0], [epoch(2026, 1, 5), 200.0]]
ROW = "1,005930,x,2024,2025-01-02,0,1.0,0,1\n"


class PriceWindowBoundaryTest(unittest.TestCase):
    def test_late_start_series_is_not_zero_return(self):
        out, text = run_pb(ROW, {"005930": [[epoch(2027, 6, 1), 100.0],
                                            [epoch(2027, 6, 2), 50.0]]})
        self.assertEqual(out[0]["priced"], 0)
        self.assertEqual(out[0]["price_note"], "entry_lag_too_long")
        self.assertIn("entry_lag_too_long", text)

    def test_late_entry_excluded(self):
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 10, 29), 100.0],
                                         [epoch(2026, 1, 5), 200.0]]})
        self.assertEqual(out[0]["priced"], 0)
        self.assertEqual(out[0]["price_note"], "entry_lag_too_long")

    def test_entry_at_lag_limit_still_priced(self):
        # 신호 2025-01-02 + 14일 = 2025-01-16 진입은 허용 경계다.
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 1, 16), 100.0],
                                         [epoch(2026, 1, 5), 200.0]]})
        self.assertEqual(out[0]["priced"], 1)
        self.assertAlmostEqual(out[0]["ret12"], 1.0)

    def test_late_exit_uses_last_close_before_target_truncated(self):
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 1, 3), 100.0],
                                         [epoch(2025, 12, 30), 80.0],
                                         [epoch(2028, 1, 5), 200.0]]})
        self.assertEqual(out[0]["priced"], 1)
        self.assertEqual(out[0]["truncated"], 1)
        self.assertEqual(out[0]["exit_dt"], "2025-12-30")
        self.assertAlmostEqual(out[0]["ret12"], -0.2)


class PriceCacheBoundaryTest(unittest.TestCase):
    def test_nonfinite_and_unsorted_and_duplicate_excluded(self):
        for pairs, reason in [
                ([[epoch(2025, 1, 3), 100.0],
                  [epoch(2026, 1, 5), float("nan")]], "invalid_nonfinite"),
                ([[epoch(2025, 1, 3), 100.0],
                  [epoch(2026, 1, 5), float("inf")]], "invalid_nonfinite"),
                ([[epoch(2026, 1, 5), 200.0],
                  [epoch(2025, 1, 3), 100.0]], "invalid_order"),
                ([[epoch(2025, 1, 3), 100.0],
                  [epoch(2025, 1, 3), 10.0],
                  [epoch(2026, 1, 5), 200.0]], "invalid_order"),
                ([], "empty_pairs"),
                ("not-a-list", "invalid_shape"),
                ([[epoch(2025, 1, 3)]], "invalid_shape"),
                ([["2025-01-03", 100.0]], "invalid_shape"),
                ([[epoch(2025, 1, 3), True]], "invalid_shape")]:
            out, text = run_pb(ROW, {"005930": pairs})
            self.assertEqual(out[0]["priced"], 0, reason)
            self.assertIn(reason, text)

    def test_broken_cache_json_excludes_only_that_stock(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "005930.json").write_text("{broken", encoding="utf-8")
            (tmp / "000660.json").write_text(json.dumps(
                {"suffix": "KS", "pairs": GOOD}), encoding="utf-8")
            sig = tmp / "signals.csv"
            sig.write_text(HEADER + ROW
                           + "2,000660,y,2024,2025-01-02,0,1.0,0,1\n",
                           encoding="utf-8")
            out, text = pb.run(sig, tmp)
            self.assertEqual([r["priced"] for r in out], [0, 1])
            self.assertIn("invalid_json", text)

    def test_stock_code_traversal_rejected(self):
        with self.assertRaises(ValueError):
            run_pb("1,../outside,x,2024,2025-01-02,0,1.0,0,1\n", {})
        series, suffixes = pb.load_series("/nonexistent", ["../outside"])
        self.assertEqual(series, {})
        self.assertEqual(suffixes["invalid_code"], 1)


class SignalValidationTest(unittest.TestCase):
    def test_bad_decile_y_duplicate_empty_rejected(self):
        for rows in ["1,005930,x,2024,2025-01-02,0,1.0,0,11\n",
                     "1,005930,x,2024,2025-01-02,0,1.0,0,\n",
                     "1,005930,x,2024,2025-01-02,7,1.0,0,1\n",
                     "1,005930,x,2024,not-a-date,0,1.0,0,1\n",
                     ROW + ROW,
                     ""]:
            with self.assertRaises(ValueError, msg=rows):
                run_pb(rows, {"005930": GOOD})

    def test_output_path_must_not_overwrite_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            sig = Path(tmp) / "signals.csv"
            sig.write_text(HEADER + ROW, encoding="utf-8")
            with self.assertRaises(ValueError):
                pb.run(sig, tmp, out_rows=sig)
            with self.assertRaises(ValueError):
                pb.run(sig, tmp, out_md=sig)


class WilsonBoundaryTest(unittest.TestCase):
    def test_invalid_inputs_raise(self):
        for ev, n in [(0, 0), (5, 3), (-1, 10), (3, -10),
                      (float("nan"), 10), (1.5, 10), (True, 10)]:
            with self.assertRaises(ValueError, msg=f"{ev},{n}"):
                bt.wilson(ev, n)

    def test_valid_interval(self):
        lo, hi = bt.wilson(79, 900)
        self.assertTrue(0 < lo < 79 / 900 < hi < 1)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.sql = ""

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        self.conn.executed.append((self.sql, params))

    def fetchall(self):
        return self.conn.rows

    def fetchone(self):
        if "bad_y" in self.sql or "FILTER" in self.sql:
            return self.conn.diagnostic
        return (self.conn.existing,)


class FakeConn:
    def __init__(self, rows, existing=10, diagnostic=(0, 0)):
        self.rows = rows
        self.existing = existing
        self.diagnostic = diagnostic
        self.executed = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True

    def deletes(self):
        return [e for e in self.executed if e[0].startswith("DELETE")]


GOOD_ROWS = [(d, 900, 79 if d == 1 else 15) for d in range(1, 11)]


class BacktestMainBoundaryTest(unittest.TestCase):
    def _run_main(self, conn, argv=()):
        original = bt.connect_db
        bt.connect_db = lambda: conn
        try:
            bt.main(list(argv))
        finally:
            bt.connect_db = original

    def test_empty_or_partial_deciles_never_delete(self):
        for rows in [[], [(d, 1, 0) for d in range(1, 6)],
                     [(d, 100, 2) for d in (1, 2, 3, 4, 5, 6, 7, 8, 9, 11)],
                     [(d, 100, 0) for d in range(1, 11)],
                     [(d, 100, 150) for d in range(1, 11)]]:
            conn = FakeConn(rows)
            with self.assertRaises(ValueError, msg=str(rows[:2])):
                self._run_main(conn, ["--confirm-replace"])
            self.assertEqual(conn.deletes(), [])
            self.assertFalse(conn.committed)
            self.assertTrue(conn.rolled_back)
            self.assertTrue(conn.closed)

    def test_bad_y_or_nonfinite_z2_aborts_before_delete(self):
        for diagnostic in [(3, 0), (0, 2)]:
            conn = FakeConn(GOOD_ROWS, diagnostic=diagnostic)
            with self.assertRaises(ValueError):
                self._run_main(conn, ["--confirm-replace"])
            self.assertEqual(conn.deletes(), [])

    def test_existing_frozen_rows_require_confirm(self):
        conn = FakeConn(GOOD_ROWS, existing=10)
        with self.assertRaises(SystemExit):
            self._run_main(conn)
        self.assertEqual(conn.deletes(), [])
        self.assertFalse(conn.committed)

    def test_confirm_replace_inserts_ten_rows(self):
        conn = FakeConn(GOOD_ROWS, existing=10)
        self._run_main(conn, ["--confirm-replace"])
        inserts = [e for e in conn.executed if e[0].startswith("INSERT")]
        self.assertEqual(len(inserts), 10)
        self.assertTrue(conn.committed)

    def test_first_run_without_existing_rows_needs_no_confirm(self):
        conn = FakeConn(GOOD_ROWS, existing=0)
        self._run_main(conn)
        self.assertTrue(conn.committed)

    def test_sql_guards_present(self):
        self.assertIn("'-Infinity'::numeric", bt.SCORED_CTE)
        self.assertIn("ORDER BY s.z2, l.corp_code, l.bsns_year", bt.SCORED_CTE)


class ReviewFixTest(unittest.TestCase):
    """클로드·챗지피티 검수 지적 반영(2027-01-01): 단일 종가 창,
    Decimal 집계, 중복 날짜 같은 값, price_note 집단 분리."""

    def test_single_price_window_excluded_not_zero_return(self):
        # 진입 종가 하나만 있고 이후 가격이 없으면 ret12=0이 아니라 제외다.
        out, text = run_pb(ROW, {"005930": [[epoch(2025, 1, 3), 100.0]]})
        self.assertEqual(out[0]["priced"], 0)
        self.assertEqual(out[0]["price_note"], "single_price_window")
        self.assertIn("single_price_window", text)

    def test_exit_lag_pullback_to_entry_only_is_single_price(self):
        # 종료 재개가 너무 늦어 목표일 이전 종가가 진입 종가뿐인 경우도 같다.
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 1, 3), 100.0],
                                         [epoch(2028, 1, 5), 200.0]]})
        self.assertEqual(out[0]["priced"], 0)
        self.assertEqual(out[0]["price_note"], "single_price_window")

    def test_short_but_observed_window_stays_truncated(self):
        # 짧더라도 종가가 둘 이상 관측되면 truncated로 유지한다.
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 1, 3), 100.0],
                                         [epoch(2025, 3, 3), 30.0]]})
        self.assertEqual(out[0]["priced"], 1)
        self.assertEqual(out[0]["truncated"], 1)
        self.assertAlmostEqual(out[0]["ret12"], -0.7)

    def test_duplicate_date_same_value_deduped(self):
        out, _ = run_pb(ROW, {"005930": [[epoch(2025, 1, 3), 100.0],
                                         [epoch(2025, 1, 3), 100.0],
                                         [epoch(2026, 1, 5), 200.0]]})
        self.assertEqual(out[0]["priced"], 1)
        self.assertAlmostEqual(out[0]["ret12"], 1.0)

    def test_price_note_split_by_decile_group(self):
        rows = (ROW + "2,000660,y,2024,2025-01-02,0,1.0,0,5\n")
        late = [[epoch(2027, 6, 1), 100.0], [epoch(2027, 6, 2), 50.0]]
        out, text = run_pb(rows, {"005930": late, "000660": late})
        self.assertIn("decile1 {'entry_lag_too_long': 1}", text)
        self.assertIn("decile2-10 {'entry_lag_too_long': 1}", text)

    def test_aggregate_sql_casts_to_int(self):
        # SUM(y)가 Decimal로 오면 validate_rows가 거부하므로 SQL에서 고정한다.
        with self.assertRaises(ValueError):
            bt.validate_rows([(d, 900, Decimal(15)) for d in range(1, 11)])
        conn = FakeConn(GOOD_ROWS, existing=0)
        original = bt.connect_db
        bt.connect_db = lambda: conn
        try:
            bt.main([])
        finally:
            bt.connect_db = original
        agg = [sql for sql, _ in conn.executed if "GROUP BY decile" in sql]
        self.assertEqual(len(agg), 1)
        self.assertIn("COUNT(*)::int", agg[0])
        self.assertIn("SUM(y)::int", agg[0])


class DashboardGuardTest(unittest.TestCase):
    def test_index_html_validates_backtest_rows(self):
        html = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("invalid backtest_results", html)
        self.assertIn("zero backtest events", html)
        self.assertIn("Number.isFinite(lift)", html)
        self.assertIn("[backtest-validation]", html)

    @unittest.skipUnless(shutil.which("node"), "node 없음")
    def test_dashboard_validation_counterexamples_in_node(self):
        html = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        block = html.split("// [backtest-validation]")[1] \
                    .split("// [/backtest-validation]")[0]

        def good_rows():
            rows = []
            for d in range(1, 11):
                n, ev = 900, (79 if d == 1 else 15)
                lo, hi = bt.wilson(ev, n)
                # PostgREST numeric 문자열 형식을 기본으로 쓴다.
                rows.append({"decile": d, "n": n, "events": ev,
                             "event_rate": str(ev / n),
                             "ci_lo": str(lo), "ci_hi": str(hi)})
            return rows

        cases = {"valid_string_numeric": (good_rows(), True)}
        plain = good_rows()
        for r in plain:
            r.update(event_rate=float(r["event_rate"]),
                     ci_lo=float(r["ci_lo"]), ci_hi=float(r["ci_hi"]))
        cases["valid_number"] = (plain, True)
        string_counts = good_rows()
        for r in string_counts:
            r.update(decile=str(r["decile"]), n=str(r["n"]),
                     events=str(r["events"]))
        cases["valid_string_counts"] = (string_counts, True)
        rounded = good_rows()
        rounded[0]["event_rate"] = "0.088"  # 소수 3자리 반올림 허용
        cases["valid_rounded_rate"] = (rounded, True)
        for bad in (None, "", " ", False, True, []):
            for field in ("event_rate", "ci_lo", "n", "events", "decile"):
                rows = good_rows()
                rows[0][field] = bad
                cases[f"bad_{field}_{bad!r}"] = (rows, False)
        mismatch = good_rows()
        mismatch[0]["event_rate"] = "0.5"  # events/n=79/900과 어긋남
        cases["rate_mismatch"] = (mismatch, False)
        outside_ci = good_rows()
        outside_ci[0].update(ci_lo="0.20", ci_hi="0.30")  # 비율이 CI 밖
        cases["rate_outside_ci"] = (outside_ci, False)

        script = ("const bt = JSON.parse(process.argv[2]);\n" + block
                  + "\nconsole.log(rowsOk);\n")
        with tempfile.TemporaryDirectory() as tmp:
            js = Path(tmp) / "check.js"
            js.write_text(script, encoding="utf-8")
            for name, (rows, expected) in cases.items():
                proc = subprocess.run(
                    ["node", str(js), json.dumps(rows)],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")
                self.assertEqual(proc.stdout.strip(), str(expected).lower(),
                                 name)


if __name__ == "__main__":
    unittest.main()
