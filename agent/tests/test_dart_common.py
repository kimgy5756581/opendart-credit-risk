"""dart_common 경계 테스트 (2027-01-01 유휴 감사).

기존 문제: 키 오류 시 corpCode 상태 XML이 빈 목록으로 통과해
그날 공시 전부가 마스터 없음으로 버려졌고, NaN 금액·깨진
날짜 한 건이 수집 전체를 죽였다.
"""
import io
import sys
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import dart_common as dc  # noqa: E402


class ParseTest(unittest.TestCase):
    def test_amount_nonfinite_and_fraction_are_none(self):
        for v in ("NaN", "Infinity", "-Infinity", "1e999", "123.9"):
            self.assertIsNone(dc.parse_amount(v), v)

    def test_amount_normal(self):
        self.assertEqual(dc.parse_amount("(1,234)"), -1234)
        self.assertEqual(dc.parse_amount("1,000"), 1000)
        self.assertIsNone(dc.parse_amount("-"))

    def test_date_invalid_is_none(self):
        for v in ("20261301", "20260230", "00000000"):
            self.assertIsNone(dc.parse_date(v), v)
        self.assertEqual(str(dc.parse_date("20260101")), "2026-01-01")

    def test_financial_rows_malformed_skipped(self):
        base = dict(corp_code="1", bsns_year="2025", reprt_code="11011",
                    fs_div="CFS", sj_div="BS", account_nm="자산",
                    thstrm_amount="NaN", ord="1")
        stats = {}
        rows = dc.financial_rows(
            [base, dict(base, bsns_year=""), dict(base, account_nm=None),
             dict(base, fs_div=None), None], stats)
        self.assertEqual(len(rows), 0)  # bad_amount 행도 격리
        self.assertEqual(stats, {"bad_amount": 1, "skipped": 4})

    def test_amount_extreme_exponent_and_bigint_min(self):
        self.assertIsNone(dc.parse_amount("1e1000000"))
        self.assertEqual(dc.parse_amount("-9223372036854775808"),
                         -9223372036854775808)


class FetchTest(unittest.TestCase):
    def test_4xx_not_retried_and_key_not_leaked(self):
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

        with mock.patch.object(dc.urllib.request, "urlopen", fake), \
                mock.patch.object(dc.time, "sleep", lambda s: None):
            with self.assertRaises(RuntimeError) as cm:
                dc.fetch("list.json", {}, "SECRETKEY123")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("SECRETKEY123", str(cm.exception))

    def test_corp_status_xml_raises(self):
        raw = b'<?xml version="1.0"?><result><status>010</status>' \
              b'<message>bad key</message></result>'
        with mock.patch.object(dc, "fetch", lambda *a, **k: raw):
            with self.assertRaises(RuntimeError):
                dc.fetch_corp_codes("k")

    def test_corp_zip_without_xml_raises(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("a.txt", "x")
        with mock.patch.object(dc, "fetch", lambda *a, **k: buf.getvalue()):
            with self.assertRaises(RuntimeError):
                dc.fetch_corp_codes("k")

    def test_empty_upserts_return_zero(self):
        self.assertEqual(dc.upsert_companies(None, []), 0)
        self.assertEqual(dc.upsert_financials(None, []), 0)
        self.assertEqual(dc.upsert_disclosures(None, []), 0)


    def test_upsert_sql_parentheses(self):
        import inspect
        src = inspect.getsource(dc.upsert_financials)
        self.assertIn("WHERE (financial_accounts.amount", src)
        self.assertIn(">= financial_accounts.rcept_no)", src)


if __name__ == "__main__":
    unittest.main()
