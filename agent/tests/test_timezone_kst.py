"""스냅샷·수집 날짜가 한국 날짜로 고정되는지 확인한다.

기존 문제: 매일 워크플로는 21:00 UTC(=06:00 KST)에 돌고
Supabase 세션 시간대는 기본 UTC라, score_companies의
CURRENT_DATE는 전날 날짜 스냅샷을 만들었다. 후보 신선도
3일 판정이 하루 보수적으로 밀렸고 개장 전 체크리스트의
"당일 스냅샷" 전제와도 어긋났다. daily_ingest의
date.today()도 UTC 러너에서는 전날에서 창이 끝났다.
"""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class ScoreSnapshotDateTest(unittest.TestCase):
    def test_kst_today_constant(self):
        self.assertIn(
            "KST_TODAY = \"(now() AT TIME ZONE 'Asia/Seoul')::date\"",
            read("scripts/score_companies.py"))

    def test_no_current_date_in_sql(self):
        # 주석 한 줄만 허용하고 SQL에서는 전부 KST_TODAY여야 한다.
        lines = [ln for ln in read("scripts/score_companies.py").splitlines()
                 if "CURRENT_DATE" in ln and not ln.strip().startswith("#")]
        self.assertEqual(lines, [])

    def test_snap_date_fixed_once_per_run(self):
        # 날짜를 한 번만 확정해 파라미터로 넘긴다(클로드 M1).
        src = read("scripts/score_companies.py")
        self.assertEqual(src.count("{KST_TODAY}"), 1)
        self.assertIn("snap_date = cur.fetchone()[0]", src)
        self.assertIn('{"snap": snap_date, "distress": distress_cut,', src)
        self.assertIn("SELECT %(snap)s::date AS today", src)
        # dates CTE에 FROM이 남으면 행이 복제된다(클로드 H-new).
        import re
        self.assertIsNone(re.search(r"AS prev\s+FROM risk_scores", src))


class DailyIngestWindowTest(unittest.TestCase):
    def test_kst_today_at_0600_kst(self):
        from daily_ingest import kst_today
        # 2027-01-03 21:00 UTC = 2027-01-04 06:00 KST
        now = datetime(2027, 1, 3, 21, 0, tzinfo=timezone.utc)
        self.assertEqual(kst_today(now).isoformat(), "2027-01-04")

    def test_no_date_today_call(self):
        # AST로 실제 호출만 잡는다. 주석·docstring 언급은
        # 호출이 아니고, 인라인 호출도 걸린다(클로드 L3·L-d).
        import ast
        tree = ast.parse(read("scripts/daily_ingest.py"))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "today"]
        self.assertEqual(calls, [])

    def test_naive_datetime_rejected(self):
        from daily_ingest import kst_today
        with self.assertRaises(ValueError):
            kst_today(datetime(2027, 1, 3, 21, 0))


if __name__ == "__main__":
    unittest.main()
