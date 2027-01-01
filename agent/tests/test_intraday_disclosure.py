"""장중 당일 공시 직접 조회(N1) 목 테스트. 실제 네트워크 호출 없음.

credit_events는 매일 06:00 KST 1회만 갱신되므로, 장중에는
OpenDART list.json을 당일·corp_code 기준으로 직접 조회해
severity 3 긴급 매도/매수 차단과 안전 게이트에 반영해야 한다.
키가 없거나 조회에 실패하면 당일 공시 미확인으로 기록하고
계획 매수를 fail-closed로 막아야 한다.
"""
import io
import json
import os
import sys
import unittest
import urllib.parse
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from disclosure_check import (  # noqa: E402
    check_intraday_disclosures, classify_disclosure_rows,
    classify_report_name, fetch_today_disclosure_rows,
    merge_intraday_disclosures)
from execution_window import build_plan  # noqa: E402
from intraday_check import run_intraday  # noqa: E402

TODAY = date(2026, 12, 30)
RUN_DATE = "2026-12-30"
CODE = "005930"
CORP = "00126380"


def row(report_nm, rcept_no="20261230000001", rcept_dt="20261230"):
    return {"corp_code": CORP, "corp_name": "삼성전자",
            "stock_code": CODE, "report_nm": report_nm,
            "rcept_no": rcept_no, "rcept_dt": rcept_dt}


def score(band="safe"):
    return {"band": band, "z2": 5.0, "impairment_pct": 0.0,
            "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}}


class FakeClient:
    mock = True

    def __init__(self):
        self.orders = []

    def stock_info(self, code):
        return {"cur_prc": "-100000", "flu_rt": "-1.00"}

    def cash_detail(self):
        return {"d2_deposit_krw": 10_000_000,
                "no_receivable_orderable_krw": 10_000_000,
                "cash_receivable_krw": 0}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "모의투자 주문완료",
                "ord_no": "0000009"}


def make_plan():
    decision = {"record_type": "decision", "stock_code": CODE,
                "corp_name": "삼성전자", "band": "safe",
                "weight_pct": 10.0, "blocked": False,
                "decision": "PASS", "order_status": "planned",
                "order_amount_krw": 1_000_000, "held": False,
                "short_term": {"decision": "PASS"},
                "disclosure_events": []}
    # ACCOUNT_EPOCH(2026-12-30 11:50 KST) 이후 생성된 계획이어야 한다.
    return build_plan([decision], RUN_DATE,
                      created_at="2026-12-30T12:00:00+09:00")


def checked_empty():
    return {CODE: {"status": "checked", "checked": True,
                   "corp_code": CORP, "raw_count": 0, "events": [],
                   "error": None, "date": RUN_DATE}}


class ClassifyTest(unittest.TestCase):
    """DB event_rules(migrations/003+009)와 같은 분류인지 확인."""

    def test_severity_levels(self):
        self.assertEqual(
            classify_report_name("회생절차개시신청")["severity"], 3)
        self.assertEqual(
            classify_report_name("부도발생")["event_type"], "bankruptcy")
        self.assertEqual(
            classify_report_name("관리종목지정")["severity"], 2)
        self.assertEqual(
            classify_report_name("주권매매거래정지")["severity"], 1)
        self.assertIsNone(classify_report_name("분기보고서 (2026.09)"))

    def test_exclusions_mirror_event_rules(self):
        # 종결/해제/자회사 사건은 credit_events에서도 제외된다.
        self.assertIsNone(classify_report_name("회생절차종결"))
        self.assertIsNone(classify_report_name("관리종목지정해제"))
        self.assertIsNone(classify_report_name("종속회사의 부도발생"))
        self.assertIsNone(classify_report_name("감사의견 적정"))
        self.assertEqual(
            classify_report_name("감사의견 비적정")["severity"], 2)

    def test_delisting_resolution_is_not_an_event(self):
        # 2026-12-30 클로드 재검수: "상장폐지 사유 해소"는 좋은
        # 공시다. delisting(sev3)으로 오탐되면 장중 의무 매도와
        # 90일 재진입 금지가 걸리므로 제외 목록에 '해소'가 있어야
        # 한다(DB 마이그레이션 017과 같은 규칙).
        self.assertIsNone(classify_report_name("상장폐지 사유 해소"))
        self.assertIsNone(
            classify_report_name("상장폐지사유해소안내"))
        self.assertIsNone(classify_report_name("상장폐지 해소"))

    def test_highest_severity_wins_like_sql(self):
        # rebuild_credit_events의 DISTINCT ON severity DESC 재현:
        # 상장폐지 사유 공시는 delisting(sev3)이 delisting_cause(sev2)
        # 보다 먼저 잡힌다.
        got = classify_report_name("상장폐지 사유 발생")
        self.assertEqual((got["event_type"], got["severity"]),
                         ("delisting", 3))

    def test_classify_rows_shape(self):
        events = classify_disclosure_rows(
            [row("회생절차개시신청"), row("분기보고서", "20261230000002")],
            stock_code=CODE)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_dt"], RUN_DATE)
        self.assertEqual(events[0]["source"], "opendart_intraday")
        self.assertIn("20261230000001", events[0]["url"])


class FetchTodayTest(unittest.TestCase):
    def _opener(self, payloads, seen_urls):
        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        class Opener:
            def open(self, req, timeout=None):
                seen_urls.append(req.full_url)
                return Resp(json.dumps(payloads.pop(0)).encode())

        return Opener()

    def test_pagination_and_params(self):
        urls = []
        opener = self._opener([
            {"status": "000", "total_page": 2, "list": [row("부도발생")]},
            {"status": "000", "total_page": 2,
             "list": [row("분기보고서", "20261230000002")]},
        ], urls)
        rows = fetch_today_disclosure_rows(
            CORP, today=TODAY, api_key="test-key", opener=opener)
        self.assertEqual(len(rows), 2)
        params = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
        self.assertEqual(params["corp_code"], [CORP])
        self.assertEqual(params["bgn_de"], ["20261230"])
        self.assertEqual(params["end_de"], ["20261230"])
        self.assertEqual(
            urllib.parse.parse_qs(
                urllib.parse.urlparse(urls[1]).query)["page_no"], ["2"])

    def test_no_data_status_is_empty(self):
        opener = self._opener([{"status": "013", "message": "없음"}], [])
        self.assertEqual(fetch_today_disclosure_rows(
            CORP, today=TODAY, api_key="test-key", opener=opener), [])

    def test_error_status_raises_without_key(self):
        opener = self._opener(
            [{"status": "010", "message": "등록되지 않은 키"}], [])
        with self.assertRaises(RuntimeError) as ctx:
            fetch_today_disclosure_rows(
                CORP, today=TODAY, api_key="secret-test-key", opener=opener)
        self.assertNotIn("secret-test-key", str(ctx.exception))

    def test_network_error_does_not_leak_key(self):
        class BrokenOpener:
            def open(self, req, timeout=None):
                raise OSError(f"failed {req.full_url}")

        with self.assertRaises(RuntimeError) as ctx:
            fetch_today_disclosure_rows(
                CORP, today=TODAY, api_key="secret-test-key",
                opener=BrokenOpener())
        self.assertNotIn("secret-test-key", str(ctx.exception))

    def test_key_from_environment_only(self):
        urls = []
        opener = self._opener([{"status": "013"}], urls)
        with mock.patch.dict(os.environ, {"DART_API_KEY": "env-key"}):
            fetch_today_disclosure_rows(CORP, today=TODAY, opener=opener)
        self.assertIn("crtfc_key=env-key", urls[0])
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                fetch_today_disclosure_rows(CORP, today=TODAY, opener=opener)


class CheckIntradayTest(unittest.TestCase):
    def test_missing_key_is_unverified_not_silent_pass(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            result = check_intraday_disclosures([CODE], today=TODAY)
        self.assertEqual(result[CODE]["status"], "unverified")
        self.assertFalse(result[CODE]["checked"])
        self.assertIn("DART_API_KEY", result[CODE]["error"])

    def test_fetch_failure_is_unverified_and_sanitized(self):
        def broken(corp_code, today):
            raise RuntimeError("boom secret-test-key")

        result = check_intraday_disclosures(
            [CODE], corp_code_map={CODE: CORP}, today=TODAY,
            api_key="secret-test-key", fetch_rows=broken)
        self.assertEqual(result[CODE]["status"], "unverified")
        self.assertNotIn("secret-test-key", result[CODE]["error"])

    def test_missing_corp_code_is_unverified(self):
        result = check_intraday_disclosures(
            [CODE], corp_code_map={}, today=TODAY,
            fetch_rows=lambda corp, today: [])
        self.assertEqual(result[CODE]["status"], "unverified")
        self.assertIn("corp_code", result[CODE]["error"])

    def test_checked_with_severity3_event(self):
        result = check_intraday_disclosures(
            [CODE], corp_code_map={CODE: CORP}, today=TODAY,
            fetch_rows=lambda corp, today: [row("회생절차개시신청"),
                                            row("분기보고서",
                                                "20261230000002")])
        self.assertEqual(result[CODE]["status"], "checked")
        self.assertEqual(result[CODE]["raw_count"], 2)
        self.assertEqual(len(result[CODE]["events"]), 1)
        self.assertEqual(result[CODE]["events"][0]["severity"], 3)

    def test_merge_dedupes_and_raises_warning(self):
        existing = {CODE: {"warning": 0, "rule_warning": 0,
                           "reason": "없음", "source": "rule",
                           "events": [{"event_type": "rehab", "severity": 3,
                                       "event_dt": RUN_DATE,
                                       "rcept_no": "20261230000001"}]}}
        intraday = check_intraday_disclosures(
            [CODE], corp_code_map={CODE: CORP}, today=TODAY,
            fetch_rows=lambda corp, today: [row("회생절차개시신청")])
        merged = merge_intraday_disclosures(existing, intraday, today=TODAY)
        self.assertEqual(len(merged[CODE]["events"]), 1)  # 중복 제거
        self.assertEqual(merged[CODE]["warning"], 2)
        self.assertEqual(merged[CODE]["intraday_disclosure_status"],
                         "checked")


class IntradayIntegrationTest(unittest.TestCase):
    """run_intraday에 목 조회를 주입해 매도/매수 차단까지 확인."""

    def _holding_run(self, fetch_rows, client):
        holding = {"stock_code": CODE, "corp_name": "삼성전자",
                   "qty": 10, "tradeable_qty": 10,
                   "purchase_date": "2026-12-01"}
        return run_intraday(
            holdings=[holding], execute=True, client=client,
            scores={CODE: score()}, disclosures={CODE: {
                "warning": 0, "reason": "없음", "events": []}},
            prices={CODE: 100_000}, log_dir=None, run_date=RUN_DATE,
            corp_code_map={CODE: CORP}, dart_fetch_rows=fetch_rows)

    def test_today_severity3_sells_holding_intraday(self):
        client = FakeClient()
        records = self._holding_run(
            lambda corp, today: [row("회생절차개시신청")], client)
        r = records[0]
        self.assertEqual(r["trigger"], "sell_severity3")
        self.assertEqual(r["intraday_disclosure_status"], "checked")
        self.assertEqual(client.orders, [(CODE, 10, "sell")])

    def test_unverified_holding_recorded_not_sold(self):
        client = FakeClient()

        def broken(corp, today):
            raise RuntimeError("조회 실패")

        records = self._holding_run(broken, client)
        r = records[0]
        self.assertEqual(r["intraday_disclosure_status"], "unverified")
        self.assertIn("당일 공시 미확인", r["reason"])
        self.assertEqual(client.orders, [])

    def _plan_run(self, now_time, client, **kwargs):
        return run_intraday(
            holdings=[], execute=True, client=client,
            scores={CODE: score()},
            # check_disclosures 계약: 사건 없어도 종목 행이 있다.
            disclosures={CODE: {"warning": 0, "reason": "없음",
                                "events": []}},
            plan=make_plan(),
            plan_quotes={CODE: {"price": 100_000, "change_pct": -1.0}},
            now_time=now_time, log_dir=None, run_date=RUN_DATE,
            **kwargs)

    def test_today_severity3_blocks_plan_buy(self):
        client = FakeClient()
        records = self._plan_run(
            "10:30", client, corp_code_map={CODE: CORP},
            dart_fetch_rows=lambda corp, today: [row("회생절차개시신청")])
        execution = [r for r in records
                     if r["record_type"] == "execution"][0]
        self.assertEqual(execution["action"], "SKIP")
        self.assertEqual(execution["reason_code"], "urgent_block")
        self.assertEqual(client.orders, [])

    def test_today_severity2_blocks_plan_buy_at_force(self):
        client = FakeClient()
        records = self._plan_run(
            "15:00", client, corp_code_map={CODE: CORP},
            dart_fetch_rows=lambda corp, today: [row("관리종목지정")])
        execution = [r for r in records
                     if r["record_type"] == "execution"][0]
        self.assertEqual(execution["action"], "SKIP")
        self.assertEqual(client.orders, [])

    def test_unverified_blocks_plan_buy_fail_closed(self):
        # 키 없음: 10:30에는 대기(재확인 가능), 15:00 강제 실행에서도
        # 미확인이면 건너뛴다. 어느 쪽도 주문이 나가지 않는다.
        with mock.patch.dict(os.environ, {}, clear=True):
            client = FakeClient()
            records = self._plan_run("10:30", client)
            execution = [r for r in records
                         if r["record_type"] == "execution"][0]
            self.assertEqual(execution["action"], "WAIT")
            self.assertEqual(execution["reason_code"],
                             "disclosure_unverified")
            self.assertIn("당일 공시 미확인", execution["reason"])
            self.assertEqual(client.orders, [])

            client = FakeClient()
            records = self._plan_run("15:00", client)
            execution = [r for r in records
                         if r["record_type"] == "execution"][0]
            self.assertEqual(execution["action"], "SKIP")
            self.assertEqual(execution["reason_code"],
                             "disclosure_unverified_at_force")
            self.assertEqual(client.orders, [])

    def test_checked_no_event_allows_plan_buy(self):
        client = FakeClient()
        records = self._plan_run(
            "10:30", client, intraday_disclosures=checked_empty())
        execution = [r for r in records
                     if r["record_type"] == "execution"][0]
        self.assertEqual(execution["action"], "EXECUTE")
        self.assertEqual(len(client.orders), 1)
        self.assertEqual(client.orders[0][2], "buy")


if __name__ == "__main__":
    unittest.main()
