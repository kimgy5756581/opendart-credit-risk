"""score_companies 경계 테스트.

기존 문제: 점수 스냅샷을 먼저 커밋하고 후보 입력을 따로 갱신해
갱신이 실패하면 최신 점수와 옛 후보가 갈라졌고, 같은 날 재실행에서
원천이 줄어든 기업의 옛 행이 오늘 날짜를 달고 남았으며, NaN·역순
모델 기준값과 절반만 적용된 마이그레이션이 조용히 통과했다.
"""
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import score_companies as sc  # noqa: E402


class FakeCursor:
    def __init__(self, **overrides):
        self.queries = []
        self.rowcount = 1
        self._row = None
        self._rows = []
        self.model_rows = [("z2clip-v1", Decimal("1.10"), Decimal("1.80"))]
        self.latest = (date(2027, 1, 2), 0, 4000)
        # audit표, audit열, 분기뷰, 분기equity, equity, equity_source,
        # candidate표, refresh함수
        self.schema = (True, True, True, True, True, True, True, True)
        self.scored = (4000, 0, 4000, 0)
        self.future_quarter_corps = 0
        self.refreshed = 3900
        self.fail_on = None
        for key, value in overrides.items():
            setattr(self, key, value)

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f"injected failure: {self.fail_on}")
        self._rows = []
        if "pg_advisory_xact_lock" in sql:
            self._row = (None,)
        elif "FROM model_params" in sql:
            self._rows = self.model_rows
            self._row = self.model_rows[0] if self.model_rows else None
        elif "AT TIME ZONE 'Asia/Seoul'" in sql:
            self._row = (date(2027, 1, 4),)
        elif "MAX(snapshot_date)" in sql and "COUNT(*) FILTER" in sql:
            self._row = self.latest
        elif "to_regclass('public.audit_opinions')" in sql:
            self._row = self.schema
        elif "FROM fin_primary" in sql:
            self._row = (self.future_quarter_corps,)
        elif "WITH scored AS MATERIALIZED" in sql:
            self._row = self.scored
        elif "refresh_candidate_inputs()" in sql:
            self._row = (self.refreshed,)
        elif "GROUP BY band" in sql:
            self._rows = [("safe", 4000)]
        elif "WITH dates AS" in sql:
            self._rows = []
        else:
            self._row = None

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows

    def sql_containing(self, needle):
        return [sql for sql, _ in self.queries if needle in sql]


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.autocommit = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class ValidateCutsTest(unittest.TestCase):
    def test_valid_cuts(self):
        self.assertEqual(
            sc.validate_cuts("1.10", "1.80"),
            (Decimal("1.10"), Decimal("1.80")))

    def test_nan_inf_reversed_and_missing_rejected(self):
        for pair in [("NaN", "1.80"), ("1.10", "Infinity"),
                     ("1.80", "1.10"), ("1.10", "1.10"),
                     (None, "1.80"), ("abc", "1.80")]:
            with self.assertRaises(RuntimeError, msg=str(pair)):
                sc.validate_cuts(*pair)


class SchemaTest(unittest.TestCase):
    def test_partial_schema_rejected(self):
        base = [True, True, True, True, True, True, True, True]
        for idx in (0, 1, 4, 5, 6, 7):
            schema = list(base)
            schema[idx] = False
            cur = FakeCursor(schema=tuple(schema))
            with self.assertRaises(RuntimeError, msg=f"idx={idx}"):
                sc.detect_schema(cur)

    def test_absent_optional_schema_allowed(self):
        cur = FakeCursor(schema=(False,) * 8)
        schema = sc.detect_schema(cur)
        self.assertFalse(any(schema.values()))


class RunTest(unittest.TestCase):
    def run_main(self, **overrides):
        cur = FakeCursor(**overrides)
        conn = FakeConn(cur)
        result = sc.main(conn=conn)
        return cur, conn, result

    def test_success_single_essential_commit_and_sql_guards(self):
        cur, conn, result = self.run_main()
        self.assertEqual(result["saved_count"], 4000)
        self.assertEqual(result["refreshed_count"], 3900)
        self.assertEqual(conn.rollbacks, 0)
        # 본 커밋 1회 + 보고 조회 커밋 1회
        self.assertEqual(conn.commits, 2)
        scored_sql = cur.sql_containing("WITH scored AS MATERIALIZED")[0]
        self.assertIn("기업인수목적", scored_sql)
        self.assertIn("DELETE FROM risk_scores", scored_sql)
        self.assertIn("l.signal_dt > %(snap)s", scored_sql)
        self.assertIn("q.bsns_year <= EXTRACT(YEAR", scored_sql)
        self.assertIn("THEN q.equity ELSE s.equity END", scored_sql)
        self.assertIn("COUNT(DISTINCT x.corp_code)", scored_sql)
        model_sql = cur.sql_containing("FROM model_params")[0]
        # 전 버전을 읽어 v1만 쓰고, 다른 버전은 경고·차단한다.
        self.assertIn("SELECT model_version", model_sql)
        self.assertNotIn("LIMIT 1", model_sql)

    def test_refresh_failure_rolls_back_snapshot(self):
        cur = FakeCursor(fail_on="SELECT refresh_candidate_inputs()")
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.rollbacks, 1)

    def test_empty_source_rolls_back(self):
        cur = FakeCursor(scored=(0, 4000, 0, 0))
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(cur.sql_containing("refresh_candidate_inputs()"), [])

    def test_future_snapshot_blocks_before_scoring(self):
        cur = FakeCursor(latest=(date(2027, 1, 5), 0, 4000))
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(cur.sql_containing("WITH scored"), [])

    def test_empty_candidate_refresh_rolls_back(self):
        cur = FakeCursor(refreshed=0)
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.rollbacks, 1)

    def test_invalid_existing_cuts_block(self):
        cur = FakeCursor(model_rows=[("z2clip-v1", Decimal("NaN"), Decimal("1.80"))])
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(cur.sql_containing("WITH scored"), [])

    def test_future_quarter_blocks_before_scoring(self):
        cur = FakeCursor(future_quarter_corps=1)
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(cur.sql_containing("WITH scored"), [])

    def test_other_model_version_only_blocks_regeneration(self):
        cur = FakeCursor(
            model_rows=[("z2clip-v2", Decimal("1.00"), Decimal("1.70"))])
        conn = FakeConn(cur)
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(cur.sql_containing("percentile_cont"), [])

    def test_autocommit_connection_rejected(self):
        cur = FakeCursor()
        conn = FakeConn(cur)
        conn.autocommit = True
        with self.assertRaises(RuntimeError):
            sc.main(conn=conn)
        self.assertEqual(cur.queries, [])

    def test_report_failure_does_not_undo_saved_snapshot(self):
        cur, conn, result = self.run_main(fail_on="GROUP BY band")
        self.assertEqual(result["saved_count"], 4000)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.rollbacks, 1)


if __name__ == "__main__":
    unittest.main()
