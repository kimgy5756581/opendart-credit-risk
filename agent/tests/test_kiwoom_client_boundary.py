"""kiwoom_client 단독 경계 감사 테스트 (2027-01-02).

네트워크 없음: _post/_open 모킹, 가짜 키만 쓴다. 깨진 입력이
과다 매수/매도 재료로 통과하지 않는지(fail-closed) 고정한다.
"""
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from kiwoom_client import KiwoomClient, allocatable_cash_from_detail  # noqa: E402

KST = timezone(timedelta(hours=9))


def make_client(payload=None, capture=None):
    c = KiwoomClient.__new__(KiwoomClient)
    c.app_key = c.secret_key = "fake"
    c.mock = True
    c.base = "https://mockapi.kiwoom.com"
    c.token = "fake-token"
    c._last_call_at = None
    c._now = lambda: 0.0
    c._sleep = lambda s: None

    def fake_post(path, body, api_id, retry=True):
        if capture is not None:
            capture.append((path, body, api_id, retry))
        return payload
    c._post = fake_post
    return c


class AllocatableCashBoundaryTest(unittest.TestCase):
    BASE = {"d2_deposit_krw": 9_000_000,
            "no_receivable_orderable_krw": 8_500_000,
            "cash_receivable_krw": 0}

    def test_normal_and_string_numbers(self):
        self.assertEqual(allocatable_cash_from_detail(self.BASE), 8_500_000)
        self.assertEqual(allocatable_cash_from_detail(
            {k: str(v) for k, v in self.BASE.items()}), 8_500_000)
        self.assertEqual(allocatable_cash_from_detail(
            {**self.BASE, "d2_deposit_krw": "9,000,000"}), 8_500_000)

    def test_bool_rejected(self):
        for key, value in [("d2_deposit_krw", True),
                           ("no_receivable_orderable_krw", True),
                           ("cash_receivable_krw", False)]:
            self.assertEqual(allocatable_cash_from_detail(
                {**self.BASE, key: value}), 0, key)

    def test_negative_or_fractional_receivable_blocks(self):
        for value in (-100, 0.9, -0.9, 1):
            self.assertEqual(allocatable_cash_from_detail(
                {**self.BASE, "cash_receivable_krw": value}), 0, value)

    def test_huge_and_broken_formats_block(self):
        for value in (1e308, 10 ** 30, "1e9", "1_000_000", "9,0",
                      "nan", "inf", 999.9):
            self.assertEqual(allocatable_cash_from_detail(
                {**self.BASE, "d2_deposit_krw": value}), 0, value)

    def test_non_dict_is_zero_not_crash(self):
        for value in (None, [], "x", 0):
            self.assertEqual(allocatable_cash_from_detail(value), 0)


class InitBoundaryTest(unittest.TestCase):
    def _make(self, env):
        old = dict(os.environ)
        os.environ.update(KIWOOM_APP_KEY="fake", KIWOOM_SECRET_KEY="fake",
                          KIWOOM_MOCK="1")
        os.environ.update(env)
        try:
            return KiwoomClient()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_blank_or_padded_keys_rejected(self):
        for env in ({"KIWOOM_APP_KEY": " "},
                    {"KIWOOM_SECRET_KEY": "  "},
                    {"KIWOOM_APP_KEY": " fake"}):
            with self.assertRaises(RuntimeError):
                self._make(env)

    def test_mock_must_be_exactly_1(self):
        for value in (" 1", "1\n", "0", ""):
            with self.assertRaises(RuntimeError):
                self._make({"KIWOOM_MOCK": value})


class PostAndTokenBoundaryTest(unittest.TestCase):
    class Resp:
        def __init__(self, raw):
            self.raw = raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.raw

    def _post_client(self, raw):
        c = make_client()
        del c._post
        c._open = lambda req: self.Resp(raw)
        return c

    def test_non_dict_json_rejected(self):
        for raw in (b"[1,2]", b'"ok"', b"null", b"123"):
            with self.assertRaises(RuntimeError):
                self._post_client(raw)._post("/x", {}, "ka00000")

    def test_broken_json_raises_not_silent(self):
        for raw in (b"{oops", b"", b"\xff\xfe{}"):
            with self.assertRaises(Exception):
                self._post_client(raw)._post("/x", {}, "ka00000")

    def test_http_error_retry_policy_unchanged(self):
        for code, retry, expected_calls in ((500, True, 1),
                                            (429, True, 4),
                                            (429, False, 1)):
            c = make_client()
            del c._post
            calls = []

            def opener(req, code=code, calls=calls):
                calls.append(1)
                raise urllib.error.HTTPError(
                    req.full_url, code, "err", {}, None)
            c._open = opener
            with self.assertRaises(urllib.error.HTTPError):
                c._post("/x", {}, "ka00000", retry=retry)
            self.assertEqual(len(calls), expected_calls, (code, retry))

    def test_token_must_be_clean_string(self):
        for payload in ({"token": 123}, {"token": " "},
                        {"token": ["x"]}, {"token": ""},
                        {"token": " abc"}, {}):
            c = make_client(payload)
            c.token = None
            with self.assertRaises(RuntimeError):
                c.issue_token()
            self.assertIsNone(c.token)  # 깨진 토큰을 저장하지 않는다

    def test_token_failure_keeps_existing_token(self):
        c = make_client({"token": 123})
        c.token = "old-token"
        with self.assertRaises(RuntimeError):
            c.issue_token()
        self.assertEqual(c.token, "old-token")

    def test_return_code_variants(self):
        for rc in ("00", None, 0.0, False, " 0", "+0", 1):
            with self.assertRaises(RuntimeError):
                make_client({"return_code": rc}).stock_info("005930")
        for rc in ("0", 0):
            self.assertEqual(
                make_client({"return_code": rc}).stock_info("005930"),
                {"return_code": rc})


class QueryBoundaryTest(unittest.TestCase):
    def test_stock_info_code_normalized_and_validated(self):
        cap = []
        make_client({"return_code": "0"}, cap).stock_info("A005930")
        self.assertEqual(cap[0][1]["stk_cd"], "005930")
        for code in ("", "0059300", "００５９３０", None, "AA005930"):
            with self.assertRaises(ValueError):
                make_client({"return_code": "0"}).stock_info(code)

    def test_daily_bars_base_dt_validated(self):
        for base_dt in ("20261345", "abc", "2026-01-02", 20260102,
                        "", "00000000", "99991231"):
            with self.assertRaises(ValueError):
                make_client({"return_code": "0",
                             "stk_dt_pole_chart_qry": []}).daily_bars(
                                 "005930", base_dt=base_dt)

    def test_daily_bars_default_base_dt_is_kst_today(self):
        cap = []
        make_client({"return_code": "0", "stk_dt_pole_chart_qry": []},
                    cap).daily_bars("005930")
        self.assertEqual(
            cap[0][1]["base_dt"],
            datetime.now(KST).date().strftime("%Y%m%d"))

    def test_daily_bars_known_key_must_be_list(self):
        with self.assertRaises(RuntimeError):
            make_client({"return_code": "0",
                         "stk_dt_pole_chart_qry": {"a": 1},
                         "other": []}).daily_bars("005930")


class RankingBoundaryTest(unittest.TestCase):
    ROW = {"stk_cd": "A005930", "stk_nm": "삼성전자", "now_rank": "1",
           "pred_rank": "2", "cur_prc": "-70000", "flu_rt": "-1.5",
           "trde_prica": "1000"}

    def ranking(self, rows):
        return make_client({"return_code": "0",
                            "trde_prica_upper": rows}
                           ).trading_value_ranking()

    def test_rows_must_be_list(self):
        for rows in ({"a": 1}, "abc", None):
            with self.assertRaises(RuntimeError):
                self.ranking(rows)

    def test_broken_rows_skipped_and_code_normalized(self):
        out = self.ranking(["x", None, {**self.ROW, "stk_cd": "a005930"},
                            {**self.ROW, "stk_cd": "AA000660"}])
        self.assertEqual([r["stock_code"] for r in out], ["005930"])

    def test_negative_rank_does_not_promote(self):
        out = self.ranking([{**self.ROW, "now_rank": "1"},
                            {**self.ROW, "stk_cd": "A000660",
                             "now_rank": "-5"}])
        self.assertEqual(out[0]["stock_code"], "005930")
        self.assertIsNone(out[1]["rank"])

    def test_broken_numbers_become_none_not_crash(self):
        out = self.ranking([{**self.ROW, "now_rank": "1,0",
                             "cur_prc": "nan", "flu_rt": "inf",
                             "trde_prica": "1,0"}])
        self.assertIsNone(out[0]["rank"])
        self.assertIsNone(out[0]["price"])
        self.assertIsNone(out[0]["change_pct"])
        self.assertIsNone(out[0]["trading_value_krw"])

    def test_duplicate_rows_deduped(self):
        self.assertEqual(len(self.ranking([self.ROW, dict(self.ROW)])), 1)


class HoldingsBoundaryTest(unittest.TestCase):
    ROW = {"stk_cd": "A005930", "stk_nm": "삼성전자", "rmnd_qty": "2",
           "pur_pric": "70000", "evlt_amt": "140000", "prft_rt": "1.5",
           "trde_able_qty": "2"}

    def holdings(self, rows):
        return make_client({"return_code": "0",
                            "acnt_evlt_remn_indv_tot": rows}
                           ).holdings_detail()

    def test_code_normalization_closes_duplicate_bypass(self):
        for rows in ([{**self.ROW, "stk_cd": "a005930"},
                      {**self.ROW, "stk_cd": "005930"}],
                     [{**self.ROW, "stk_cd": "05930"},
                      {**self.ROW, "stk_cd": "005930"}]):
            with self.assertRaises(RuntimeError):
                self.holdings(rows)

    def test_invalid_code_with_qty_raises(self):
        # A05930: 6자라 A 접두사 제거를 피해 영숫자 코드로
        # 통과하면 005930과 중복 검사를 우회한다(클로드 검수).
        for code in ("AA005930", "A 005930", "0005930", "００５９３０",
                     "A05930", "ABCDEF"):
            with self.assertRaises(RuntimeError):
                self.holdings([{**self.ROW, "stk_cd": code}])

    def test_broken_money_becomes_none_not_crash_or_zero(self):
        out = self.holdings([{**self.ROW, "pur_pric": "nan",
                              "evlt_amt": "inf", "prft_rt": "nan"}])
        self.assertIsNone(out[0]["purchase_price"])
        self.assertIsNone(out[0]["eval_amount"])
        self.assertIsNone(out[0]["profit_rate_pct"])
        out = self.holdings([{**self.ROW, "pur_pric": "-70000"}])
        self.assertIsNone(out[0]["purchase_price"])
        out = self.holdings([{**self.ROW, "pur_pric": "1,0"}])
        self.assertIsNone(out[0]["purchase_price"])

    def test_empty_list_is_legit_no_holdings(self):
        self.assertEqual(self.holdings([]), [])


class CashDetailBoundaryTest(unittest.TestCase):
    FULL = {"entr": "9000000", "ord_alow_amt": "9000000",
            "d2_entra": "9000000", "100stk_ord_alow_amt": "8500000",
            "ch_uncla": "0"}

    def cash(self, patch):
        return make_client({"return_code": "0", **self.FULL, **patch}
                           ).cash_detail()

    def test_fractional_receivable_not_truncated_to_zero(self):
        detail = self.cash({"ch_uncla": "0.9"})
        self.assertIsNone(detail["cash_receivable_krw"])
        self.assertEqual(allocatable_cash_from_detail(detail), 0)

    def test_broken_amounts_are_none(self):
        for patch in ({"d2_entra": "9,0"}, {"d2_entra": "9e6"},
                      {"d2_entra": "1e308"}, {"d2_entra": ""},
                      {"d2_entra": None}, {"d2_entra": True},
                      {"d2_entra": "9000000.9"}):
            self.assertIsNone(self.cash(patch)["d2_deposit_krw"], patch)

    def test_correct_comma_amount_accepted(self):
        self.assertEqual(
            self.cash({"d2_entra": "9,000,000"})["d2_deposit_krw"],
            9_000_000)


class OrderBoundaryTest(unittest.TestCase):
    def test_dry_run_must_be_bool(self):
        cap = []
        for value in ("false", 0, None, "", 1):
            with self.assertRaises(ValueError):
                make_client({"return_code": "0"}, cap).order(
                    "005930", 1, dry_run=value)
        self.assertEqual(cap, [])  # 전송 자체가 없었다

    def test_fullwidth_code_rejected(self):
        with self.assertRaises(ValueError):
            make_client().order("００５９３０", 1, dry_run=True)

    def test_huge_qty_price_rejected(self):
        with self.assertRaises(ValueError):
            make_client().order("005930", 10 ** 18, dry_run=True)
        with self.assertRaises(ValueError):
            make_client().order("005930", 1, price=10 ** 18,
                                dry_run=True)

    def test_side_case_still_rejected(self):
        with self.assertRaises(ValueError):
            make_client().order("005930", 1, side="BUY", dry_run=True)


class RawJsonBoundaryTest(unittest.TestCase):
    """_open만 모킹해 원본 JSON부터 검증(챗지피티 검수 H1·H2)."""

    def raw_client(self, raw: bytes):
        c = make_client()
        del c._post  # 실제 _post 사용

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return raw
        c._open = lambda req: Resp()
        return c

    def test_json_number_underflow_not_zero_receivable(self):
        c = self.raw_client(
            b'{"return_code":0,"entr":"0","ord_alow_amt":"0",'
            b'"d2_entra":9000000,"100stk_ord_alow_amt":8500000,'
            b'"ch_uncla":1e-400}')
        self.assertEqual(
            allocatable_cash_from_detail(c.cash_detail()), 0)

    def test_json_number_underflow_not_zero_holding(self):
        c = self.raw_client(
            b'{"return_code":0,"acnt_evlt_remn_indv_tot":'
            b'[{"stk_cd":"005930","rmnd_qty":1e-400}]}')
        with self.assertRaises(RuntimeError):
            c.holdings_detail()

    def test_duplicate_keys_rejected(self):
        for raw in (
                b'{"return_code":0,"ch_uncla":100,"ch_uncla":0}',
                b'{"return_code":0,"acnt_evlt_remn_indv_tot":'
                b'[{"stk_cd":"005930","rmnd_qty":2}],'
                b'"acnt_evlt_remn_indv_tot":[]}'):
            with self.assertRaises(ValueError):
                self.raw_client(raw)._post("/x", {}, api_id="t")

    def test_decimal_rounding_not_integer(self):
        cash = {"d2_deposit_krw": "8499999.99999999999",
                "no_receivable_orderable_krw": 8500000,
                "cash_receivable_krw": 0}
        self.assertEqual(allocatable_cash_from_detail(cash), 0)

    def test_zero_qty_positive_tradeable_raises(self):
        c = self.raw_client(
            b'{"return_code":0,"acnt_evlt_remn_indv_tot":'
            b'[{"stk_cd":"005930","rmnd_qty":0,"trde_able_qty":2}]}')
        with self.assertRaises(RuntimeError):
            c.holdings_detail()
        ok = self.raw_client(
            b'{"return_code":0,"acnt_evlt_remn_indv_tot":'
            b'[{"stk_cd":"005930","rmnd_qty":0,"trde_able_qty":0}]}')
        self.assertEqual(ok.holdings_detail(), [])

    def test_nbsp_tradeable_is_broken_not_missing(self):
        c = make_client({"return_code": "0",
                         "acnt_evlt_remn_indv_tot": [
                             {"stk_cd": "005930", "rmnd_qty": "2",
                              "trde_able_qty": "\u00a0"}]})
        out = c.holdings_detail()
        self.assertIn("tradeable_qty", out[0])
        self.assertIsNone(out[0]["tradeable_qty"])

    def test_token_internal_newline_rejected(self):
        c = make_client({"token": "ab\ncd"})
        c.token = None
        with self.assertRaises(RuntimeError):
            c.issue_token()
        self.assertIsNone(c.token)


if __name__ == "__main__":
    unittest.main()
