"""disclosure_check 경계 테스트(2027-01-02 유휴 감사). 네트워크 없음."""
import io
import json
import os
import sys
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from disclosure_check import (  # noqa: E402
    attach_warnings, check_disclosures, check_intraday_disclosures,
    classify_disclosure_rows, fetch_today_disclosure_rows,
    merge_intraday_disclosures, parse_llm_warning, warning_level)

TODAY = date(2027, 1, 2)


def ev(sev, dt="2027-01-01", rcept="20270101000001"):
    return {"event_type": "x", "severity": sev, "event_dt": dt,
            "rcept_no": rcept}


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Opener:
    def __init__(self, payload):
        self.payload = payload

    def open(self, req, timeout=30):
        return Resp(json.dumps(self.payload).encode())


class TestWarningLevel(unittest.TestCase):
    def test_duplicate_rcept_counted_once(self):
        self.assertEqual(warning_level([ev(2), ev(2)], TODAY), 1)

    def test_broken_severity_floors_at_one_not_crash(self):
        for sev in (float("nan"), "2.0", True, 99, None):
            self.assertEqual(warning_level([ev(sev)], TODAY), 1, sev)

    def test_sev3_broken_or_future_date_is_two(self):
        self.assertEqual(warning_level([ev(3, "20271340")], TODAY), 2)
        self.assertEqual(warning_level([ev(3, "2027-02-01")], TODAY), 2)

    def test_non_dict_event_floors_at_one(self):
        self.assertEqual(warning_level(["x"], TODAY), 1)

    def test_datetime_today_accepted(self):
        self.assertEqual(
            warning_level([ev(3)], datetime(2027, 1, 2, 10)), 2)


class TestClassifyAndIntraday(unittest.TestCase):
    def test_other_stock_row_not_attributed(self):
        rows = [{"report_nm": "회생절차개시신청", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "OTHER",
                 "stock_code": "999999"}]
        self.assertEqual(classify_disclosure_rows(rows, "005930"), [])

    def test_non_dict_rows_skipped(self):
        self.assertEqual(classify_disclosure_rows(["x", None]), [])
        self.assertEqual(classify_disclosure_rows("abc"), [])

    def test_fetch_rows_none_is_unverified_not_checked(self):
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: None)
        self.assertEqual(result["005930"]["status"], "unverified")

    def test_other_corp_rows_unverified(self):
        rows = [{"report_nm": "부도발생", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "999",
                 "stock_code": "005930"}]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005930"]["status"], "unverified")

    def test_string_code_wrapped(self):
        result = check_intraday_disclosures(
            "005930", corp_code_map={}, today=TODAY,
            fetch_rows=lambda c, t: [])
        self.assertEqual(list(result), ["005930"])


class TestFetchTodayStrict(unittest.TestCase):
    def fetch(self, payload):
        return fetch_today_disclosure_rows(
            "001", today=TODAY, api_key="k", opener=Opener(payload))

    def test_non_dict_payload_raises(self):
        with self.assertRaises(RuntimeError):
            self.fetch([1])

    def test_string_list_raises(self):
        with self.assertRaises(RuntimeError):
            self.fetch({"status": "000", "list": "abc", "total_page": 1})

    def test_float_string_total_page_raises_not_truncate(self):
        with self.assertRaises(RuntimeError):
            self.fetch({"status": "000", "list": [], "total_page": "2.0"})


class TestMergeAndParse(unittest.TestCase):
    def test_merge_nan_warning_becomes_two(self):
        merged = merge_intraday_disclosures(
            {"005930": {"warning": float("nan"), "rule_warning": 0,
                        "events": []}},
            {"005930": {"status": "checked", "events": [], "error": None,
                        "raw_count": 0, "corp_code": "001"}},
            today=TODAY)
        self.assertEqual(merged["005930"]["warning"], 2)

    def test_parse_rejects_12_and_bool_and_float(self):
        self.assertIsNone(parse_llm_warning("warning: 12"))
        self.assertIsNone(parse_llm_warning('{"warning": true}'))
        self.assertIsNone(parse_llm_warning('{"warning": 1.0}'))
        self.assertEqual(parse_llm_warning('{"warning": 1}'), 1)

    def test_check_disclosures_broken_inputs(self):
        result = check_disclosures(["005930"], events=["x"], today=TODAY,
                                   llm_warnings={"005930": 2})
        self.assertEqual(result["005930"]["warning"], 1)
        self.assertIn("llm_uplift_rejected", result["005930"])

    def test_attach_skips_broken_items(self):
        self.assertEqual(attach_warnings([{}, "x"], {}), [])



class TestClaudeReviewFixes(unittest.TestCase):
    """클로드 실제 파일 검수 H1·H2·M1·M4 반영 확인."""

    def test_foreign_row_keeps_own_sev3_event(self):
        rows = [
            {"report_nm": "부도발생", "rcept_dt": "20270102",
             "rcept_no": "20270102000001", "corp_code": "001",
             "stock_code": "005930"},
            {"report_nm": "타사 공시", "rcept_dt": "20270102",
             "rcept_no": "20270102000002", "corp_code": "999",
             "stock_code": "999999"}]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        entry = result["005930"]
        self.assertEqual(entry["status"], "unverified")
        self.assertEqual([e["severity"] for e in entry["events"]], [3])

    def test_same_corp_other_stock_code_event_kept(self):
        rows = [{"report_nm": "부도발생", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "001",
                 "stock_code": "005930"}]
        result = check_intraday_disclosures(
            ["005935"], corp_code_map={"005935": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005935"]["status"], "checked")
        self.assertEqual(len(result["005935"]["events"]), 1)

    def test_corp_code_conflict_drops_only_that_stock(self):
        import disclosure_check as dc
        from unittest import mock
        rows = [{"stock_code": "005930", "corp_code": "001"},
                {"stock_code": "005930", "corp_code": "777"},
                {"stock_code": "000660", "corp_code": "002"}]
        with mock.patch.dict(os.environ, {"SUPABASE_ANON_KEY": "k"}), \
                mock.patch.object(dc, "_get", return_value=rows):
            mapping = dc.fetch_corp_code_map(["005930", "000660"])
        self.assertEqual(mapping, {"000660": "002"})

    def test_fetch_events_paginates_and_rejects_error_dict(self):
        import disclosure_check as dc
        from unittest import mock
        page1 = [{"event_dt": "2027-01-01"}] * 500
        page2 = [{"event_dt": "2026-11-01"}]
        with mock.patch.dict(os.environ, {"SUPABASE_ANON_KEY": "k"}), \
                mock.patch.object(dc, "_get",
                                  side_effect=[page1, page2, []]) as get:
            rows = dc.fetch_events(["005930"], today=TODAY)
        self.assertEqual(len(rows), 501)
        self.assertIn("offset=500", get.call_args_list[1][0][0])
        with mock.patch.dict(os.environ, {"SUPABASE_ANON_KEY": "k"}), \
                mock.patch.object(dc, "_get",
                                  return_value={"message": "error"}):
            with self.assertRaises(RuntimeError):
                dc.fetch_events(["005930"], today=TODAY)

    def test_broken_row_reason_explains_level(self):
        result = check_disclosures(["005930"], events=["x"], today=TODAY)
        self.assertEqual(result["005930"]["warning"], 1)
        self.assertIn("깨진/미래 날짜 이벤트 행", result["005930"]["reason"])



class TestChatGptReviewFixes(unittest.TestCase):
    """챗지피티 실제 파일 검수 H1~H3 반영 확인."""

    def test_corp_missing_other_stock_not_attributed(self):
        rows = [{"report_nm": "부도발생", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "stock_code": "999999"}]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005930"]["status"], "unverified")
        self.assertEqual(result["005930"]["events"], [])

    def test_broken_row_keeps_own_sev3(self):
        rows = [{"report_nm": "부도발생", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "001",
                 "stock_code": "005930"}, {}]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005930"]["status"], "unverified")
        self.assertEqual(
            [e["severity"] for e in result["005930"]["events"]], [3])

    def test_merge_severity_upgrade_same_rcept(self):
        merged = merge_intraday_disclosures(
            {"005930": {"warning": 1, "rule_warning": 1,
                        "events": [ev(1, "2027-01-02")]}},
            {"005930": {"status": "checked",
                        "events": [ev(3, "2027-01-02")],
                        "error": None, "raw_count": 1,
                        "corp_code": "001"}},
            today=TODAY)
        self.assertEqual(merged["005930"]["warning"], 2)
        self.assertEqual(merged["005930"]["events"][0]["severity"], 3)

    def test_fetch_today_inconsistent_payloads_raise(self):
        for payload in ({"status": "000", "total_count": 1,
                         "total_page": 1},
                        {"status": "013", "list": [{"a": 1}]},
                        {"status": "000", "list": [], "total_count": 1,
                         "total_page": 1}):
            with self.assertRaises(RuntimeError):
                fetch_today_disclosure_rows(
                    "001", today=TODAY, api_key="k",
                    opener=Opener(payload))



class TestChatGptH3Residual(unittest.TestCase):
    def test_none_row_keeps_own_sev3(self):
        rows = [{"report_nm": "부도발생", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "001",
                 "stock_code": "005930"}, None, "x"]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005930"]["status"], "unverified")
        self.assertEqual(
            [e["severity"] for e in result["005930"]["events"]], [3])

    def test_013_with_total_count_raises(self):
        with self.assertRaises(RuntimeError):
            fetch_today_disclosure_rows(
                "001", today=TODAY, api_key="k",
                opener=Opener({"status": "013", "total_count": 1}))

    def test_blank_report_name_is_broken(self):
        rows = [{"report_nm": "  ", "rcept_dt": "20270102",
                 "rcept_no": "20270102000001", "corp_code": "001",
                 "stock_code": "005930"}]
        result = check_intraday_disclosures(
            ["005930"], corp_code_map={"005930": "001"}, today=TODAY,
            fetch_rows=lambda c, t: rows)
        self.assertEqual(result["005930"]["status"], "unverified")



class Test013StrictCount(unittest.TestCase):
    def test_013_abnormal_total_count_raises(self):
        for bad in (1.0, "1.0", True, 1, "1"):
            with self.assertRaises(RuntimeError):
                fetch_today_disclosure_rows(
                    "001", today=TODAY, api_key="k",
                    opener=Opener({"status": "013", "total_count": bad}))

    def test_013_zero_is_empty(self):
        self.assertEqual(fetch_today_disclosure_rows(
            "001", today=TODAY, api_key="k",
            opener=Opener({"status": "013", "total_count": 0,
                           "list": []})), [])


if __name__ == "__main__":
    unittest.main()
