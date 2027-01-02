"""daily_ingest 경계 테스트 (2027-01-01 유휴 감사).

기존 문제: total_page 축소 시 뒷페이지가 조용히 소실되고, 깨진
행·중복 상충 행·미래 공시가 통과하며, --days 음수는 무자료
success, 감사의견·재무 013은 침묵, partial인데 종료 코드 0이었다.
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import daily_ingest as di  # noqa: E402

TODAY = di.kst_today()


def row(n=1, **kw):
    base = {"corp_code": "00843900", "corp_name": "x",
            "stock_code": "191410", "corp_cls": "K",
            "report_nm": "사업보고서 (2026.12)",
            "rcept_no": f"{TODAY:%Y%m%d}{n:06d}",
            "flr_nm": "x", "rcept_dt": f"{TODAY:%Y%m%d}", "rm": ""}
    base.update(kw)
    return base


def page(rows, page_no=1, total_page=1, total_count=None):
    return {"status": "000", "page_no": page_no,
            "total_page": total_page,
            "total_count": len(rows) if total_count is None else total_count,
            "list": rows}


class FetchTest(unittest.TestCase):
    def run_fetch(self, pages, days=2):
        it = iter(pages)
        with mock.patch.object(di, "fetch_json", lambda *a: next(it)), \
                mock.patch.object(di.time, "sleep", lambda *_: None):
            return di.fetch_disclosures("k", days)

    def test_days_bounds(self):
        for bad in (0, -1, 32, True, "2"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                di.fetch_disclosures("k", bad)

    def test_total_page_shrink_is_error(self):
        rows, err = self.run_fetch([
            page([row(i) for i in range(100)], 1, 3, 201),
            page([row(200)], 2, 1, 201)])
        self.assertEqual(err, "fatal:total_page_changed")

    def test_page_no_mismatch(self):
        _, err = self.run_fetch([page([row()], page_no=2)])
        self.assertEqual(err, "fatal:page_no_mismatch")

    def test_total_count_mismatch(self):
        _, err = self.run_fetch([page([row()], total_count=2,
                                      total_page=1)])
        self.assertEqual(err, "fatal:total_count_mismatch")

    def test_013_with_data(self):
        _, err = self.run_fetch(
            [{"status": "013", "list": [row()], "total_count": 1}])
        self.assertEqual(err, "fatal:013_with_data")

    def test_013_clean_is_empty_success(self):
        rows, err = self.run_fetch([{"status": "013"}])
        self.assertEqual((rows, err), ([], None))

    def test_invalid_rows_dropped_and_reported(self):
        future = row(2, rcept_dt=f"{TODAY + timedelta(days=1):%Y%m%d}")
        broken = {"report_nm": "x"}
        rows, err = self.run_fetch([page([row(), future, broken])])
        self.assertEqual(len(rows), 1)
        self.assertEqual(err, "invalid_disclosure_rows:2")

    def test_duplicates_are_problems_and_conflicts_quarantined(self):
        # 동일 중복: 고유 건수가 선언보다 모자라므로 partial이다.
        rows, err = self.run_fetch([page([row(), row()])])
        self.assertEqual((len(rows), err),
                         (1, "invalid_disclosure_rows:1"))
        # 상충 중복: 어느 쪽이 맞는지 몰라 둘 다 격리한다.
        rows, err = self.run_fetch(
            [page([row(), row(corp_code="01835944")])])
        self.assertEqual(len(rows), 0)
        self.assertTrue(err.startswith("fatal:"), err)

    def test_error_path_still_validates_rows(self):
        # 페이지 오류로 조기 반환해도 깨진 행이 새면 안 된다.
        rows, err = self.run_fetch([
            page([row(i) for i in range(100)] + [None], 1, 3, 201)])
        self.assertTrue(err.startswith("fatal:"))
        self.assertTrue(all(isinstance(r, dict) for r in rows))

    def test_all_rows_invalid_is_fatal(self):
        rows, err = self.run_fetch([page([{"report_nm": "x"}])])
        self.assertEqual(rows, [])
        self.assertTrue(err.startswith("fatal:"), err)

    def test_window_edge_inclusive(self):
        edge = row(rcept_dt=f"{TODAY - timedelta(days=2):%Y%m%d}")
        rows, err = self.run_fetch([page([edge])], days=2)
        self.assertEqual((len(rows), err), (1, None))
        old = row(rcept_dt=f"{TODAY - timedelta(days=3):%Y%m%d}")
        rows, err = self.run_fetch([page([old])], days=2)
        self.assertEqual(len(rows), 0)
        self.assertTrue(err.startswith("fatal:"), err)


class MainExitTest(unittest.TestCase):
    """partial이면 10, 정상이면 0, 목록 전체 실패면 1. DB 없이 dry-run 경로로 본다."""

    def run_main(self, audit_status="000", fin_status="000",
                 fin_rows=None, audit_payload=None, list_status="000"):
        annual = row()
        def fake_fetch(ep, params, key):
            if ep == "list.json":
                if list_status != "000":
                    return {"status": list_status}
                return page([annual])
            if ep.startswith("accnut"):
                if audit_payload is not None:
                    return audit_payload
                if audit_status != "000":
                    return {"status": audit_status}
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": "적정",
                     "adtor": "a", "rcept_no": annual["rcept_no"]}]}
            if fin_status != "000":
                return {"status": fin_status}
            core = ["자산총계", "유동자산", "유동부채", "이익잉여금",
                    "영업이익", "자본총계", "부채총계", "자본금"]
            return {"status": "000", "list": fin_rows if fin_rows is not None else [
                {"corp_code": annual["corp_code"], "bsns_year": "2026",
                 "reprt_code": "11011", "fs_div": "CFS", "sj_div": "BS",
                 "account_nm": name, "thstrm_amount": "100",
                 "frmtrm_amount": "90", "ord": str(i), "currency": "KRW",
                 "rcept_no": annual["rcept_no"]}
                for i, name in enumerate(core, 1)]}
        with mock.patch.object(di, "fetch_json", fake_fetch), \
                mock.patch.object(di, "dart_key", lambda: "k"), \
                mock.patch.object(di.time, "sleep", lambda *_: None), \
                mock.patch.object(sys, "argv",
                                  ["daily_ingest.py", "--dry-run"]):
            return di.main()

    def test_clean_run_zero(self):
        self.assertEqual(self.run_main(), 0)

    def test_audit_013_is_partial(self):
        self.assertEqual(self.run_main(audit_status="013"), 10)

    def test_fin_013_is_partial(self):
        self.assertEqual(self.run_main(fin_status="013"), 10)

    def test_list_fatal_stops_with_1(self):
        self.assertEqual(self.run_main(list_status="020"), 1)

    def test_audit_mismatch_is_partial_not_crash(self):
        payload = {"status": "000", "list": [
            {"corp_code": "01835944", "bsns_year": "당기",
             "adt_opinion": "의견거절"}]}
        self.assertEqual(self.run_main(audit_payload=payload), 10)

    def test_audit_missing_list_is_partial_not_crash(self):
        self.assertEqual(
            self.run_main(audit_payload={"status": "000"}), 10)
        self.assertEqual(
            self.run_main(audit_payload={"status": "000",
                                         "list": None}), 10)

    def test_fin_other_corp_is_partial(self):
        bad = [{"corp_code": "01835944", "bsns_year": "2026",
                "reprt_code": "11011", "fs_div": "CFS", "sj_div": "BS",
                "account_nm": "자산총계", "thstrm_amount": "100",
                "frmtrm_amount": "90", "ord": "1", "currency": "KRW",
                "rcept_no": "20261231000001"}]
        self.assertEqual(self.run_main(fin_rows=bad), 10)


if __name__ == "__main__":
    unittest.main()
