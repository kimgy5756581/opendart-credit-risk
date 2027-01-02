import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from disclosure_check import (  # noqa: E402
    apply_llm_uplift, apply_llm_warnings_file, assess_events,
    attach_warnings, build_llm_prompt, check_disclosures,
    load_llm_warnings, parse_llm_warning, warning_level)
from risk_budget import allocate  # noqa: E402

TODAY = date(2026, 12, 30)


def ev(event_type, severity, days_ago, code="005930", rcept="20261230000001"):
    return {"event_type": event_type, "severity": severity,
            "event_dt": (TODAY - timedelta(days=days_ago)).isoformat(),
            "rcept_no": rcept,
            "companies": {"corp_name": "테스트", "stock_code": code}}


class WarningLevelTest(unittest.TestCase):
    def test_severity3_within_90_is_2(self):
        self.assertEqual(warning_level([ev("rehab", 3, 10)], TODAY), 2)
        self.assertEqual(warning_level([ev("rehab", 3, 90)], TODAY), 2)

    def test_severity3_old_is_0(self):
        self.assertEqual(warning_level([ev("rehab", 3, 91)], TODAY), 0)

    def test_severity2_is_1(self):
        self.assertEqual(warning_level([ev("admin_issue", 2, 5)], TODAY), 1)

    def test_two_severity2_is_2(self):
        events = [ev("admin_issue", 2, 5),
                  ev("substantive_review", 2, 40, rcept="20261120000002")]
        self.assertEqual(warning_level(events, TODAY), 2)

    def test_recent_halt_is_1_old_halt_is_0(self):
        self.assertEqual(warning_level([ev("trading_halt", 1, 3)], TODAY), 1)
        self.assertEqual(warning_level([ev("trading_halt", 1, 60)], TODAY), 0)

    def test_none_is_0(self):
        self.assertEqual(warning_level([], TODAY), 0)


class AssessTest(unittest.TestCase):
    def test_reason_and_dart_link(self):
        a = assess_events([ev("rehab", 3, 2)], TODAY)
        self.assertEqual(a["warning"], 2)
        self.assertIn("회생절차", a["reason"])
        self.assertIn("경고 2단계", a["reason"])
        self.assertEqual(
            a["events"][0]["url"],
            "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261230000001")

    def test_no_events_reason(self):
        a = assess_events([], TODAY)
        self.assertEqual(a["warning"], 0)
        self.assertIn("없음", a["reason"])


class LlmInterfaceTest(unittest.TestCase):
    def test_prompt_has_stock_score_events_and_no_block(self):
        item = {"stock_code": "005930", "corp_name": "삼성전자",
                "band": "safe", "z2": 7.97, "impairment_pct": -10.0}
        a = assess_events([ev("admin_issue", 2, 1)], TODAY)
        prompt = build_llm_prompt(item, a["events"])
        self.assertIn("삼성전자", prompt)
        self.assertIn("7.97", prompt)
        self.assertIn("관리종목 지정", prompt)
        self.assertIn("차단/매수 결정을 내리지 마라", prompt)

    def test_parse_variants(self):
        self.assertEqual(parse_llm_warning('{"warning": 2, "reason": "x"}'), 2)
        self.assertEqual(
            parse_llm_warning('답: {"warning": 1, "reason": "주의"}'), 1)
        self.assertEqual(parse_llm_warning("경고 단계: 2"), 2)
        self.assertEqual(parse_llm_warning("warning=0"), 0)
        self.assertEqual(parse_llm_warning("1"), 1)
        self.assertIsNone(parse_llm_warning("판단 불가"))
        self.assertIsNone(parse_llm_warning(""))


class CheckDisclosuresTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("LLM_API_KEY", None)  # 규칙 기반만

    def test_groups_by_code_without_network(self):
        events = [ev("rehab", 3, 1, code="000660"),
                  ev("admin_issue", 2, 1, code="005930")]
        result = check_disclosures(["005930", "000660", "035420"],
                                   events=events, today=TODAY)
        self.assertEqual(result["005930"]["warning"], 1)
        self.assertEqual(result["000660"]["warning"], 2)
        self.assertEqual(result["035420"]["warning"], 0)
        self.assertEqual(result["000660"]["source"], "rule")


class LlmUpliftTest(unittest.TestCase):
    def test_uplift_requires_citation_and_max_plus_one(self):
        # 규칙 0 (거래정지 60일 전은 경고 없음, 이벤트는 목록에 있음)
        assessment = assess_events([ev("trading_halt", 1, 60)], TODAY)
        self.assertEqual(assessment["warning"], 0)
        # 인용 없이 2단계 주장 -> 거부
        out = apply_llm_uplift(
            assessment, '{"warning": 2, "reason": "위험해 보임"}')
        self.assertEqual(out["warning"], 0)
        self.assertIn("llm_uplift_rejected", out)
        # 없는 접수번호 인용 -> 거부
        out = apply_llm_uplift(
            assessment,
            '{"warning": 2, "reason": "x", '
            '"cited_rcept_no": "20261230999999"}')
        self.assertEqual(out["warning"], 0)
        # 실제 접수번호 인용해도 최대 +1: 0 -> 1 (2 아님)
        out = apply_llm_uplift(
            assessment,
            '{"warning": 2, "reason": "거래정지 맥락", '
            '"cited_rcept_no": "20261230000001"}')
        self.assertEqual(out["warning"], 1)
        self.assertEqual(out["source"], "llm")
        self.assertEqual(out["cited_rcept_no"], "20261230000001")

    def test_llm_cannot_lower_rule_level(self):
        assessment = assess_events([ev("admin_issue", 2, 5)], TODAY)
        self.assertEqual(assessment["warning"], 1)
        out = apply_llm_uplift(
            assessment,
            '{"warning": 0, "reason": "괜찮음", '
            '"cited_rcept_no": "20261230000001"}')
        self.assertEqual(out["warning"], 1)


class LlmWarningsFileTest(unittest.TestCase):
    def _write(self, d, data):
        path = os.path.join(d, "llm_warnings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return path

    def test_missing_file_keeps_rule_level(self):
        assessment = assess_events([ev("admin_issue", 2, 5)], TODAY)
        out = apply_llm_warnings_file(
            {"005930": assessment}, "/nonexistent/llm_warnings.json",
            today=TODAY)
        self.assertEqual(out["005930"]["warning"], 1)
        self.assertEqual(out["005930"]["source"], "rule")
        self.assertEqual(load_llm_warnings("/nonexistent/x.json",
                                           today=TODAY), {})

    def test_file_uplift_citation_required_max_plus_one(self):
        # 규칙 0 (거래정지 60일 전), 파일이 2단계 주장 + 실제 접수번호
        # 인용 -> 최대 +1이라 1단계, 출처는 llm_file
        assessment = assess_events([ev("trading_halt", 1, 60)], TODAY)
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, {
                "date": TODAY.isoformat(),
                "warnings": {"005930": {
                    "warning": 2, "reason": "맥락상 위험",
                    "cited_rcept_no": "20261230000001"}}})
            out = apply_llm_warnings_file({"005930": assessment}, path,
                                          today=TODAY)
            self.assertEqual(out["005930"]["warning"], 1)
            self.assertEqual(out["005930"]["source"], "llm_file")
            self.assertEqual(out["005930"]["cited_rcept_no"],
                             "20261230000001")

    def test_file_without_citation_rejected_and_cannot_lower(self):
        assessment = assess_events([ev("admin_issue", 2, 5)], TODAY)
        self.assertEqual(assessment["warning"], 1)
        with tempfile.TemporaryDirectory() as d:
            # 인용 없이 상향 -> 거부
            path = self._write(d, {"date": TODAY.isoformat(),
                                   "warnings": {"005930": {"warning": 2}}})
            out = apply_llm_warnings_file({"005930": assessment}, path,
                                          today=TODAY)
            self.assertEqual(out["005930"]["warning"], 1)
            self.assertIn("llm_uplift_rejected", out["005930"])
            # 낮게 매겨도 규칙 단계 아래로 내리지 않는다
            path = self._write(d, {"date": TODAY.isoformat(),
                "warnings": {"005930": {
                    "warning": 0, "cited_rcept_no": "20261230000001"}}})
            out = apply_llm_warnings_file({"005930": assessment}, path,
                                          today=TODAY)
            self.assertEqual(out["005930"]["warning"], 1)

    def test_stale_dated_file_ignored(self):
        assessment = assess_events([ev("trading_halt", 1, 60)], TODAY)
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, {
                "date": "2026-12-29",
                "warnings": {"005930": {
                    "warning": 2,
                    "cited_rcept_no": "20261230000001"}}})
            out = apply_llm_warnings_file({"005930": assessment}, path,
                                          today=TODAY)
            self.assertEqual(out["005930"]["warning"], 0)

    def test_check_disclosures_reads_file_and_daily_run_applies(self):
        events = [ev("trading_halt", 1, 60)]
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, {"date": TODAY.isoformat(),
                "warnings": {"005930": {
                    "warning": 2, "cited_rcept_no": "20261230000001"}}})
            result = check_disclosures(["005930"], events=events,
                                       today=TODAY,
                                       llm_warnings_path=path)
            self.assertEqual(result["005930"]["warning"], 1)
            self.assertEqual(result["005930"]["source"], "llm_file")
            # daily_run: log_dir/llm_warnings.json을 읽어 기록에 반영
            scores = {"005930": {"band": "safe", "z2": 7.97,
                                 "impairment_pct": -10.0, "bsns_year": 2025,
                                 "companies": {"corp_name": "삼성전자"}}}
            warnings = {"005930": assess_events(events, TODAY)}
            records = run_daily(["005930"], scores=scores,
                                disclosure_warnings=warnings, log_dir=d,
                                run_date=TODAY.isoformat())
            record = records[0]
            self.assertEqual(record["llm_warning"], 1)
            self.assertEqual(record["disclosure_source"], "llm_file")
            self.assertEqual(record["cited_rcept_no"], "20261230000001")


class IntegrationTest(unittest.TestCase):
    def test_warning_reduces_weight(self):
        passed = [{"stock_code": "A", "band": "safe", "z2": 8.0},
                  {"stock_code": "B", "band": "safe", "z2": 8.0}] + \
                 [{"stock_code": str(i), "band": "safe", "z2": 8.0}
                  for i in range(8)]
        warnings = {"B": {"warning": 2, "reason": "경고 2단계",
                          "events": [], "source": "rule"}}
        out = {o["stock_code"]: o
               for o in allocate(attach_warnings(passed, warnings))}
        self.assertLess(out["B"]["weight_pct"], out["A"]["weight_pct"])
        self.assertEqual(out["B"]["llm_warning"], 2)
        self.assertEqual(out["A"]["llm_warning"], 0)

    def test_daily_run_records_warning(self):
        scores = {
            "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
                       "bsns_year": 2025,
                       "companies": {"corp_name": "삼성전자"}},
            "000660": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
                       "bsns_year": 2025,
                       "companies": {"corp_name": "SK하이닉스"}},
        }
        warnings = {"000660": assess_events(
            [ev("rehab", 3, 1, code="000660")], TODAY)}
        for i in range(8):  # 상한 20%에 둘 다 걸리지 않게 종목 수를 늘린다
            scores[f"10000{i}"] = dict(scores["005930"])
        records = run_daily(["005930", "000660"] + [f"10000{i}" for i in range(8)],
                            scores=scores,
                            disclosure_warnings=warnings, log_dir=None,
                            run_date="2026-12-30")
        by_code = {r["stock_code"]: r for r in records}
        self.assertEqual(by_code["000660"]["llm_warning"], 2)
        self.assertIn("회생절차", by_code["000660"]["disclosure_reason"])
        self.assertEqual(len(by_code["000660"]["disclosure_events"]), 1)
        self.assertLess(by_code["000660"]["weight_pct"],
                        by_code["005930"]["weight_pct"])
        self.assertFalse(any(r["ordered"] for r in records))


if __name__ == "__main__":
    unittest.main()
