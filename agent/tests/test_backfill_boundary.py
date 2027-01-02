"""backfill 계열 경계 테스트 (2027-01-01 유휴 감사).

기존 문제: 역순 연도·없는 기업 지정·깨진 재무 행이 조용히
success로 끝나고 partial인데 종료 코드가 0이었으며, 공시 백필은
UTC 날짜와 깨진 행 크래시(run이 running으로 남음)가 있었다.
"""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import backfill as bf  # noqa: E402
import backfill_disclosures as bd  # noqa: E402


class ParseTest(unittest.TestCase):
    def test_years_reversed_and_future_rejected(self):
        for bad in ("2025-2021", "2999", "", "2025-", "abc", "2025,"):
            with self.assertRaises(ValueError, msg=bad):
                bf.parse_years(bad)

    def test_years_dedupe(self):
        self.assertEqual(bf.parse_years("2024,2024,2025"), [2024, 2025])
        self.assertEqual(bf.parse_years("2024-2025"), [2024, 2025])

    def test_reprt_codes_allowlist(self):
        self.assertEqual(bf.parse_reprt_codes("11011,11011"), ["11011"])
        for bad in ("", "99999", "11011,abc"):
            with self.assertRaises(ValueError, msg=bad):
                bf.parse_reprt_codes(bad)


class WindowTest(unittest.TestCase):
    def test_windows_cover_without_gap(self):
        ws = list(bd.windows(date(2026, 1, 1), date(2026, 12, 31)))
        self.assertEqual(ws[0][0], date(2026, 1, 1))
        self.assertEqual(ws[-1][1], date(2026, 12, 31))
        for (_, e), (s2, _) in zip(ws, ws[1:]):
            self.assertEqual((s2 - e).days, 1)


class FetchWindowTest(unittest.TestCase):
    def run_fetch(self, pages):
        it = iter(pages)
        with mock.patch.object(bd, "fetch_json", lambda *a: next(it)), \
                mock.patch.object(bd.time, "sleep", lambda *_: None):
            return bd.fetch_window("k", date(2026, 1, 1), date(2026, 3, 31), "A")

    def test_bad_total_page(self):
        rows, err = self.run_fetch(
            [{"status": "000", "list": [{"rcept_no": "1"}], "total_page": "x", "page_no": 1, "total_count": 1}])
        self.assertEqual(err, "bad_total_page")
        self.assertEqual(len(rows), 1)

    def test_empty_page_is_error_not_success(self):
        rows, err = self.run_fetch(
            [{"status": "000", "list": [], "total_page": "3", "page_no": 1, "total_count": 0}])
        self.assertEqual(err, "empty_page")

    def test_list_not_a_list(self):
        rows, err = self.run_fetch([{"status": "000", "list": {"a": 1}}])
        self.assertEqual(err, "list_not_a_list")

    def test_no_data_013_ok(self):
        rows, err = self.run_fetch([{"status": "013"}])
        self.assertEqual((rows, err), ([], None))




class FetchWindowReviewTest(unittest.TestCase):
    """클로드·챗지피티 검수 지적(H1~H3) 회귀 테스트."""

    def run_fetch(self, pages):
        it = iter(pages)
        with mock.patch.object(bd, "fetch_json", lambda *a: next(it)), \
                mock.patch.object(bd.time, "sleep", lambda *_: None):
            return bd.fetch_window("k", date(2026, 1, 1), date(2026, 3, 31), "A")

    def test_missing_status_is_error(self):
        _, err = self.run_fetch([{}])
        self.assertTrue(err and err.startswith("bad_status"))

    def test_missing_total_page_is_error(self):
        _, err = self.run_fetch([{"status": "000", "list": [{"rcept_no": "1"}], "page_no": 1, "total_count": 1}])
        self.assertEqual(err, "bad_total_page")

    def test_mid_page_013_is_error(self):
        _, err = self.run_fetch([
            {"status": "000", "list": [{"rcept_no": str(i)} for i in range(100)],
             "total_page": "3", "page_no": 1, "total_count": 201},
            {"status": "013"}])
        self.assertEqual(err, "013_mid_page")

    def test_total_page_changed_is_error(self):
        _, err = self.run_fetch([
            {"status": "000", "list": [{"rcept_no": str(i)} for i in range(100)],
             "total_page": "3", "page_no": 1, "total_count": 201},
            {"status": "000", "list": [{"rcept_no": "2"}], "total_page": "2", "page_no": 2, "total_count": 201}])
        self.assertEqual(err, "total_page_changed")


class FetchWindowCountTest(unittest.TestCase):
    def run_fetch(self, pages):
        it = iter(pages)
        with mock.patch.object(bd, "fetch_json", lambda *a: next(it)), \
                mock.patch.object(bd.time, "sleep", lambda *_: None):
            return bd.fetch_window("k", date(2026, 1, 1), date(2026, 3, 31), "A")

    def test_page_no_mismatch(self):
        _, err = self.run_fetch([{"status": "000", "list": [{"rcept_no": "1"}],
                                  "total_page": 1, "page_no": 2,
                                  "total_count": 1}])
        self.assertEqual(err, "page_no_mismatch")

    def test_total_page_count_inconsistent(self):
        _, err = self.run_fetch([{"status": "000", "list": [{"rcept_no": "1"}],
                                  "total_page": 2, "page_no": 1,
                                  "total_count": 1}])
        self.assertEqual(err, "total_page_count_inconsistent")

    def test_013_with_data_is_error(self):
        _, err = self.run_fetch([{"status": "013", "list": [{"rcept_no": "1"}],
                                  "total_count": 1}])
        self.assertEqual(err, "013_with_data")

    def test_total_count_mismatch(self):
        _, err = self.run_fetch([{"status": "000", "list": [{"rcept_no": "1"}],
                                  "total_page": 1, "page_no": 1,
                                  "total_count": 5}])
        self.assertEqual(err, "total_count_mismatch")


if __name__ == "__main__":
    unittest.main()
