"""partial 재수집 테스트 (2027-01-02 유휴, 클로드·챗지피티 검수 반영).

기존 문제: 사업보고서가 --days 창을 벗어나면 감사의견·재무 partial
실패를 다시 시도할 계기가 없어 영구 누락됐다. disclosures와 결측
상태에서 대상을 도출하는 무스키마 재시도를 검증한다.

FakeCursor 한계: 실제 PostgreSQL을 실행하지 않고 SQL 부분 문자열로
미리 준비한 행을 돌려준다. LIKE·ANY·bool_or·NULL 비교·CHAR 패딩 같은
SQL 의미는 검증하지 못하므로, SQL 문자열·파라미터 단언으로 일부만
보강한다. 실제 DB 통합 검증은 노트북 몫이다(audit.md 참조).
"""
import contextlib
import io
import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import daily_ingest as di  # noqa: E402

TODAY = date(2027, 4, 10)
CORE = [group[0] for group in di.CORE_ACCOUNT_GROUPS]
LATEST_RCEPT = "20270407000001"
OLD_RCEPT = "20270101000001"


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append((sql, params))
        self.rowcount = 0
        self.row = None
        if "to_regclass('public.retry_attempts')" in sql:
            self.row = ("retry_attempts",) \
                if self.conn.attempt_table else (None,)
            self.rows = []
            return
        if sql.strip().startswith("INSERT INTO retry_attempts"):
            # 실제 SQL 의미 흉내: attempt_count는 하루 한 번만,
            # last_attempt_on은 GREATEST, first는 LEAST,
            # 엔드포인트별 횟수는 호출마다 증가(v5 M2/L-4).
            (corp, year, rcept, audit_inc, fin_inc,
             first_on, last_on) = params
            key = (corp, year, rcept)
            old_count, last = self.conn.attempts.get(key, (0, None))
            count = old_count
            if last is None or last < last_on:
                count += 1
            self.conn.attempts[key] = (
                count, max(last, last_on) if last else last_on)
            endpoints = getattr(self.conn, "endpoint_attempts", None)
            if endpoints is None:
                endpoints = self.conn.endpoint_attempts = {}
            audit_n, fin_n = endpoints.get(key, (0, 0))
            # 옛 초안 행 전이 흉내(클로드 v7 L-2): 전체 횟수만
            # 있고 엔드포인트 기록이 0/0이면 첫 실제 기록
            # 시점에 전이 전 전체 횟수를 legacy 대리값으로
            # 확정한다.
            legacy = getattr(self.conn, "legacy_attempts", None)
            if legacy is None:
                legacy = self.conn.legacy_attempts = {}
            if legacy.get(key, 0) == 0 and audit_n == 0 \
                    and fin_n == 0 and old_count > 0:
                legacy[key] = old_count
            endpoints[key] = (audit_n + audit_inc, fin_n + fin_inc)
            self.rows = []
            return
        if "FROM retry_attempts" in sql:
            endpoints = getattr(self.conn, "endpoint_attempts", {})
            legacy = getattr(self.conn, "legacy_attempts", {})
            self.rows = [
                (corp, year, rcept, count, last_on,
                 endpoints.get((corp, year, rcept), (0, 0))[0],
                 endpoints.get((corp, year, rcept), (0, 0))[1],
                 legacy.get((corp, year, rcept), 0))
                for (corp, year, rcept), (count, last_on)
                in self.conn.attempts.items()]
            return
        if sql.strip().startswith("DELETE FROM financial_accounts"):
            # 실제 DELETE 가드(판정 당시 rcept_no·amount·currency와
            # 대체 행 EXISTS)를 흉내 낸다. before_delete 훅으로
            # 판정과 삭제 사이의 동시 갱신을 재현할 수 있다.
            if getattr(self.conn, "before_delete", None):
                hook, self.conn.before_delete = \
                    self.conn.before_delete, None
                hook(self.conn)
            (corp, year, _reprt, fs, sj, account, rcept, amount,
             currency, corp2, year2, _reprt2, fs2, sj2, account2,
             rcept2, amount2) = params
            superseding_exists = any(
                row[0] == corp2 and row[1] == year2 and row[2] == fs2
                and row[3] == sj2 and row[4] == account2
                and row[5] == amount2 and row[6] == "KRW"
                and row[7] == rcept2
                for row in self.conn.fins)
            before = len(self.conn.fins)
            if superseding_exists:
                self.conn.fins = [
                    row for row in self.conn.fins
                    if not (row[0] == corp and row[1] == year
                            and row[2] == fs and row[3] == sj
                            and row[4] == account
                            and row[7] == rcept
                            and row[5] == amount
                            and row[6] == currency)]
            self.rowcount = before - len(self.conn.fins)
            self.rows = []
            return
        if "FROM disclosures" in sql:
            self.rows = self.conn.disclosures
        elif "FROM audit_opinions" in sql:
            self.rows = self.conn.audits
        elif "bool_or" in sql:
            if self.conn.presence is not None:
                self.rows = self.conn.presence
            else:
                seen = {}
                for corp, year, fs, *_ in self.conn.fins:
                    seen[(corp, year)] = seen.get((corp, year), False) \
                        or fs == "CFS"
                self.rows = [(corp, year, cfs)
                             for (corp, year), cfs in seen.items()]
        elif "FROM financial_accounts" in sql:
            self.rows = self.conn.fins
        else:
            self.rows = []

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return getattr(self, "row", None)


class FakeConn:
    """audits: (corp, year, class, rcept_no)
    fins: (corp, year, fs_div, sj_div, account_nm, amount, currency,
           rcept_no)"""

    def __init__(self, disclosures=(), audits=(), fins=(), presence=None,
                 attempts=None, attempt_table=True):
        self.disclosures = list(disclosures)
        self.audits = list(audits)
        self.fins = list(fins)
        self.presence = presence
        self.queries = []
        self.before_delete = None
        # 시도 이력: {(corp, year, rcept): (count, last_on)}.
        # attempt_table=False면 022 미적용 환경을 흉내 낸다.
        self.attempts = dict(attempts or {})
        self.endpoint_attempts = {}
        self.legacy_attempts = {}
        self.attempt_table = attempt_table

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


def disclosure(corp="00843900", age=3, year=2026, rcept=LATEST_RCEPT,
               report=None, today=TODAY):
    return (corp, "x", "191410",
            report or f"사업보고서 ({year}.12)", rcept,
            today - timedelta(days=age))


def full_fin(corp="00843900", year=2026, fs="CFS", rcept=LATEST_RCEPT,
             currency="KRW", sj="BS", amount=100):
    return [(corp, year, fs, sj, name, amount, currency, rcept)
            for name in CORE]


def audit_row(corp="00843900", year=2026, opinion="clean",
              rcept=LATEST_RCEPT):
    return (corp, year, opinion, rcept)


class DueTest(unittest.TestCase):
    def test_due_ages_and_grace(self):
        for age in (3, 4, 5, 8, 13, 21, 34, 55, 90, 91, 92):
            self.assertTrue(di.retry_due(age), age)
        for age in (0, 1, 2, 11, 12, 30, 60, 93):
            self.assertFalse(di.retry_due(age), age)

    def test_retry_day_count_matches_design(self):
        # 예정 구간 3~7, 8~10, 13~15, 21~23, 34~36, 55~57, 90~92.
        due_days = [age for age in range(121) if di.retry_due(age)]
        self.assertEqual(len(due_days), 23)
        self.assertEqual(di.RETRY_ACTIVE_DAYS, 92)
        # 창 안 최대 3일(나이 0~2)을 합쳐 최신 접수당 최대 26회.
        self.assertEqual(len(due_days) + 3, 26)

    def test_core_missing_variants(self):
        names = ["자산총계", "유동자산", "유동부채", "이익잉여금(결손금)",
                 "영업이익(손실)", "자본총계", "부채총계", "자본금"]
        self.assertEqual(di.core_missing(names), [])
        self.assertEqual(di.core_missing(["자산총계"]),
                         ["유동자산", "유동부채", "이익잉여금", "영업이익",
                          "자본총계", "부채총계", "자본금"])

    def test_time_budget_helper(self):
        self.assertFalse(di.retry_budget_exceeded(100.0, 100.0))
        self.assertFalse(di.retry_budget_exceeded(
            100.0, 100.0 + di.RETRY_TIME_BUDGET_SECONDS))
        self.assertTrue(di.retry_budget_exceeded(
            100.0, 100.0 + di.RETRY_TIME_BUDGET_SECONDS + 1))


class FindTargetsTest(unittest.TestCase):
    def find(self, conn, exclude=(), has_audit=True, today=TODAY):
        return di.find_retry_targets(conn, today, set(exclude), has_audit)

    def test_missing_audit_and_fin_due_after_window(self):
        conn = FakeConn([disclosure(age=3)])
        due, waiting, expired, deferred, unchecked = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_audit"])
        self.assertTrue(due[0]["need_fin"])
        self.assertEqual((waiting, expired, deferred, unchecked),
                         ([], [], [], []))

    def test_complete_is_not_target(self):
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()],
                        fins=full_fin())
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_other_audit_and_partial_core_are_targets(self):
        conn = FakeConn([disclosure(age=8)],
                        audits=[audit_row(opinion="other")],
                        fins=full_fin()[:-1])  # 자본금 결측
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_audit"] and due[0]["need_fin"])

    def test_block_audit_row_is_not_retried(self):
        # 차단 의견이 최신 접수를 반영했으면 다시 받지 않는다.
        conn = FakeConn([disclosure(age=8)],
                        audits=[audit_row(opinion="disclaimer",
                                          rcept=LATEST_RCEPT)],
                        fins=full_fin())
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_waiting_expired_and_exclude(self):
        conn = FakeConn([
            disclosure(corp="00000001", age=11, rcept="20270330000001"),
            disclosure(corp="00000002", age=100, rcept="20261231000001"),
            disclosure(corp="00000003", age=3, rcept="20270407000003"),
        ])
        due, waiting, expired, _, _ = self.find(
            conn, exclude={("00000003", 2026)})
        self.assertEqual(due, [])
        self.assertEqual([t["corp_code"] for t in waiting], ["00000001"])
        self.assertEqual([t["corp_code"] for t in expired], ["00000002"])

    def test_latest_correction_resets_age(self):
        conn = FakeConn([
            disclosure(age=100, rcept="20261231000001"),
            disclosure(age=3, rcept="20270407000002",
                       report="[기재정정]사업보고서 (2026.12)"),
        ])
        due, _, expired, _, _ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["age_days"], 3)
        self.assertEqual(expired, [])

    def test_no_audit_table_still_retries_fin(self):
        conn = FakeConn([disclosure(age=3)])
        due, _, _, _, unchecked = self.find(conn, has_audit=False)
        self.assertEqual(len(due), 1)
        self.assertFalse(due[0]["need_audit"])
        self.assertTrue(due[0]["need_fin"])
        self.assertEqual(len(unchecked), 1)
        self.assertFalse(any("audit_opinions" in sql
                             for sql, _ in conn.queries))

    def test_no_audit_table_fin_complete_is_unchecked(self):
        # 재무가 완전해도 감사의견 미확인 사실이 남아야 한다.
        conn = FakeConn([disclosure(age=3)], fins=full_fin())
        due, waiting, expired, deferred, unchecked = self.find(
            conn, has_audit=False)
        self.assertEqual((due, waiting, expired, deferred),
                         ([], [], [], []))
        self.assertEqual(
            [(t["corp_code"], t["year"]) for t in unchecked],
            [("00843900", 2026)])

    # --- 정정 최신성 (검수 지적 1) ---
    def test_correction_stale_clean_audit_is_target(self):
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row(opinion="clean",
                                          rcept=OLD_RCEPT)],
                        fins=full_fin())
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_audit"])
        self.assertFalse(due[0]["need_fin"])

    def test_correction_stale_qualified_and_missing_rcept(self):
        for stored in (OLD_RCEPT, None, "깨짐", "2027040700001"):
            conn = FakeConn(
                [disclosure(age=3)],
                audits=[audit_row(opinion="qualified", rcept=stored)],
                fins=full_fin())
            due, *_ = self.find(conn)
            self.assertEqual(len(due), 1, stored)
            self.assertTrue(due[0]["need_audit"], stored)

    def test_correction_one_stale_fin_account_is_target(self):
        fins = full_fin()
        fins[3] = fins[3][:7] + (OLD_RCEPT,)  # 이익잉여금만 옛 접수
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertFalse(due[0]["need_audit"])
        self.assertTrue(due[0]["need_fin"])

    def test_fin_account_without_rcept_is_target(self):
        fins = full_fin()
        fins[0] = fins[0][:7] + (None,)
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])

    # --- fs_div 혼합 완전성 (검수 지적 2) ---
    def test_fs_mixed_cfs4_ofs4_is_incomplete(self):
        fins = full_fin()[:4] + full_fin(fs="OFS")[4:]
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])

    def test_ofs_full_but_noncore_cfs_present_is_incomplete(self):
        # 핵심 계정 밖 CFS 행 하나가 fin_primary를 CFS로 바꾼다.
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()],
                        fins=full_fin(fs="OFS"),
                        presence=[("00843900", 2026, True)])
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])

    def test_cfs_full_ofs_partial_is_complete(self):
        fins = full_fin() + full_fin(fs="OFS")[:2]
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_ofs_full_without_cfs_is_complete(self):
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()],
                        fins=full_fin(fs="OFS"))
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_non_krw_core_is_incomplete_but_sj_div_ignored(self):
        # credit_signals는 currency KRW만 보지만 sj_div는 거르지 않는다.
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()],
                        fins=full_fin(currency="USD"))
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()],
                        fins=full_fin(sj="XX"))
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_null_amount_core_is_incomplete(self):
        fins = full_fin()
        fins[0] = fins[0][:5] + (None,) + fins[0][6:]
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        due, *_ = self.find(conn)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])

    # --- 상한 기아 방지 (검수 지적 3) ---
    def test_cap_rotation_covers_all_over_days(self):
        rows = [disclosure(corp=f"{i:08d}", age=8,
                           rcept=f"20270402{i:06d}")
                for i in range(di.MAX_RETRY_TARGETS_PER_RUN + 5)]
        due1, _, _, deferred1, _ = self.find(FakeConn(rows))
        # 다음 날(나이 9일, 같은 예정 구간)에는 다른 구간이 선택된다.
        due2, _, _, _, _ = self.find(FakeConn(rows),
                                     today=TODAY + timedelta(days=1))
        self.assertEqual(len(due1), di.MAX_RETRY_TARGETS_PER_RUN)
        self.assertEqual(len(deferred1), 5)
        covered = {t["corp_code"] for t in due1 + due2}
        self.assertEqual(len(covered), len(rows))

    def test_urgent_target_beats_rotation(self):
        rows = [disclosure(corp=f"{i:08d}", age=8,
                           rcept=f"20270402{i:06d}")
                for i in range(di.MAX_RETRY_TARGETS_PER_RUN + 4)]
        rows.append(disclosure(corp="99999999", age=90,
                               rcept="20270110000001"))
        due, _, _, deferred, _ = self.find(FakeConn(rows))
        self.assertIn("99999999", [t["corp_code"] for t in due])
        self.assertEqual(len(deferred), 5)

    # --- 90~92일 경계 (검수 지적 6) ---
    def test_age_90_to_92_due_93_expired(self):
        for age, bucket in ((90, "due"), (91, "due"), (92, "due"),
                            (93, "expired")):
            conn = FakeConn([disclosure(
                age=age, rcept="20270101000001")])
            due, waiting, expired, _, _ = self.find(conn)
            found = {"due": due, "expired": expired}[bucket]
            self.assertEqual(len(found), 1, age)
            self.assertEqual(waiting, [], age)

    # --- SQL 사업보고서 필터 (검수 지적 7) ---
    def test_no_space_annual_report_is_target(self):
        for report in ("사업보고서(2026.12)",
                       "[기재정정]사업보고서(2026.12)"):
            conn = FakeConn([disclosure(age=3, report=report)])
            due, *_ = self.find(conn)
            self.assertEqual(len(due), 1, report)

    def test_non_annual_report_filtered_by_regex(self):
        conn = FakeConn([
            disclosure(age=3, report="사업보고서 제출 안내"),
            disclosure(corp="00000009", age=3, rcept="20270407000009",
                       report="분기보고서 (2026.09)"),
        ])
        self.assertEqual(self.find(conn), ([], [], [], [], []))

    def test_sql_strings_and_params(self):
        conn = FakeConn([disclosure(age=3)])
        self.find(conn)
        sqls = [sql for sql, _ in conn.queries]
        disclosure_sql = next(s for s in sqls if "FROM disclosures" in s)
        self.assertIn("LIKE '%%사업보고서%%'", disclosure_sql)
        self.assertNotIn("사업보고서 (", disclosure_sql)
        audit_sql = next(s for s in sqls if "FROM audit_opinions" in s)
        self.assertIn("rcept_no", audit_sql)
        presence_sql = next(s for s in sqls if "bool_or" in s)
        self.assertIn("bool_or(fs_div = 'CFS')", presence_sql)
        core_sql, core_params = next(
            (s, p) for s, p in conn.queries
            if "FROM financial_accounts" in s and "bool_or" not in s)
        for column in ("fs_div", "sj_div", "amount", "currency",
                       "rcept_no"):
            self.assertIn(column, core_sql)
        self.assertIn(di.ANNUAL_REPORT, core_params)
        self.assertIn("이익잉여금(결손금)", core_params[-1])

    # --- 만료 목록 정렬 (검수 지적 9) ---
    def test_expired_sorted_and_lines_complete(self):
        rows = [disclosure(corp=corp, age=100,
                           rcept=f"20261231{i:06d}")
                for i, corp in enumerate(
                    ("00000003", "00000001", "00000002"))]
        _, _, expired, _, _ = self.find(FakeConn(rows))
        self.assertEqual([t["corp_code"] for t in expired],
                         ["00000001", "00000002", "00000003"])
        self.assertEqual(
            di.expired_key_lines(expired),
            ["retry_expired 00000001 2026",
             "retry_expired 00000002 2026",
             "retry_expired 00000003 2026"])


class MainIsolationTest(unittest.TestCase):
    """호출 예외가 나머지 기업·재무를 죽이지 않고 partial(10)이 된다."""

    def run_main(self, fetch, list_rows=None):
        annual = {"corp_code": "00843900", "corp_name": "x",
                   "stock_code": "191410", "corp_cls": "K",
                   "report_nm": "사업보고서 (2026.12)",
                   "rcept_no": "20270410000001", "flr_nm": "x",
                   "rcept_dt": "20270410", "rm": ""}
        today = di.kst_today()
        annual["rcept_no"] = f"{today:%Y%m%d}000001"
        annual["rcept_dt"] = f"{today:%Y%m%d}"
        year = today.year - 1
        annual["report_nm"] = f"사업보고서 ({year}.12)"
        rows = list_rows(annual, year, today) if list_rows else [annual]

        def fake_fetch(ep, params, key):
            if ep == "list.json":
                return {"status": "000", "page_no": 1, "total_page": 1,
                        "total_count": len(rows), "list": rows}
            return fetch(ep, annual, year)

        with mock.patch.object(di, "fetch_json", fake_fetch), \
                mock.patch.object(di, "dart_key", lambda: "k"), \
                mock.patch.object(di.time, "sleep", lambda *_: None), \
                mock.patch.object(sys, "argv",
                                  ["daily_ingest.py", "--dry-run"]):
            return di.main()

    def fin_payload(self, annual, year, fs="CFS", names=None,
                    currency="KRW", rcept=None):
        return {"status": "000", "list": [
            {"corp_code": annual["corp_code"], "bsns_year": str(year),
             "reprt_code": "11011", "fs_div": fs, "sj_div": "BS",
             "account_nm": name, "thstrm_amount": "100",
             "frmtrm_amount": "90", "ord": str(i), "currency": currency,
             "rcept_no": rcept or annual["rcept_no"]}
            for i, name in enumerate(names or CORE, 1)]}

    def audit_payload(self, annual, opinion="적정", rcept=None):
        return {"status": "000", "list": [
            {"bsns_year": "당기", "adt_opinion": opinion,
             "adtor": "a", "rcept_no": rcept or annual["rcept_no"]}]}

    def test_audit_fetch_exception_still_collects_fin(self):
        calls = []

        def fetch(ep, annual, year):
            calls.append(ep)
            if ep.startswith("accnut"):
                raise RuntimeError("network down")
            return self.fin_payload(annual, year)

        self.assertEqual(self.run_main(fetch), 10)
        self.assertIn("fnlttSinglAcnt.json", calls)

    def test_fin_core_incomplete_is_partial(self):
        def fetch(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual)
            payload = self.fin_payload(annual, year)
            payload["list"] = payload["list"][:1]
            return payload

        self.assertEqual(self.run_main(fetch), 10)

    def test_json_null_audit_and_fin_are_partial(self):
        # JSON null은 예외가 아니라 정상 반환 None이다. 양쪽 모두
        # 실패 partial(10)이어야 하고, 한쪽 null이 다른 쪽을 막지 않는다.
        calls = []

        def fetch_both_null(ep, annual, year):
            calls.append(ep)
            return None

        self.assertEqual(self.run_main(fetch_both_null), 10)
        self.assertIn("accnutAdtorNmNdAdtOpinion.json", calls)
        self.assertIn("fnlttSinglAcnt.json", calls)

        def fetch_audit_null(ep, annual, year):
            if ep.startswith("accnut"):
                return None
            return self.fin_payload(annual, year)

        self.assertEqual(self.run_main(fetch_audit_null), 10)

        def fetch_fin_null(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual)
            return None

        self.assertEqual(self.run_main(fetch_fin_null), 10)

    def test_fs_mixed_response_is_partial_ofs_full_is_ok(self):
        def fetch_mixed(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual)
            mixed = self.fin_payload(annual, year, names=CORE[:4])
            mixed["list"] += self.fin_payload(
                annual, year, fs="OFS", names=CORE[4:])["list"]
            return mixed

        self.assertEqual(self.run_main(fetch_mixed), 10)

        def fetch_ofs(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual)
            return self.fin_payload(annual, year, fs="OFS")

        self.assertEqual(self.run_main(fetch_ofs), 0)

    def test_stale_fin_and_audit_response_are_partial(self):
        def fetch(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual, rcept=OLD_RCEPT)
            return self.fin_payload(annual, year, rcept=OLD_RCEPT)

        self.assertEqual(self.run_main(fetch), 10)

    def test_annual_by_key_picks_max_rcept(self):
        # 최대 접수번호 행이 먼저 와도 옛 행이 덮으면 안 된다.
        def list_rows(annual, year, today):
            older = dict(annual)
            older["rcept_no"] = f"{today:%Y%m%d}000000"
            return [annual, older]

        def fetch(ep, annual, year):
            if ep.startswith("accnut"):
                return self.audit_payload(annual)
            return self.fin_payload(annual, year)

        self.assertEqual(self.run_main(fetch, list_rows=list_rows), 0)


class MainRetryIntegrationTest(unittest.TestCase):
    """DB 경로 통합: 재시도·잔존 결측·시간 예산·차단기·만료 출력."""

    def run_db_main(self, conn, fetch, has_audit_table=True,
                    upsert_fin=None, monotonic=None, list_rows=None,
                    today=None):
        calls = []
        saved = {}

        def fake_fetch(ep, params, key):
            calls.append((ep, params))
            if ep == "list.json":
                if list_rows:
                    return {"status": "000", "page_no": 1,
                            "total_page": 1,
                            "total_count": len(list_rows),
                            "list": list_rows}
                return {"status": "013"}
            return fetch(ep, params)

        def default_upsert_fin(c, rows):
            for r in rows:
                c.fins.append((r[0], r[1], r[3], r[4], r[5], r[6],
                               r[8], r[9]))
            return len(rows)

        def fake_upsert_audit(c, corp, yr, parsed, latest_rcept_no=None):
            saved[(corp, yr)] = parsed["opinion_class"]
            saved[("latest", corp, yr)] = latest_rcept_no
            return "saved"

        patches = [
            mock.patch.object(di, "fetch_json", fake_fetch),
            mock.patch.object(di, "dart_key", lambda: "k"),
            mock.patch.object(di, "connect_db", lambda: conn),
            mock.patch.object(di, "start_run", lambda *a: 1),
            mock.patch.object(
                di, "finish_run",
                lambda c, run_id, status, fetched, upserted, error=None:
                (saved.update(finish=status, error=error),
                 getattr(conn, "finish_status", status))[1]),
            mock.patch.object(
                di, "fetch_corp_codes",
                lambda k: [{"corp_code": row["corp_code"],
                            "corp_name": "x", "corp_eng_name": "",
                            "stock_code": row.get("stock_code") or "",
                            "modify_date": "20270101"}
                           for row in (list_rows or [])]),
            mock.patch.object(di, "upsert_companies", lambda c, r: 0),
            mock.patch.object(di, "upsert_disclosures", lambda c, r: 0),
            mock.patch.object(di, "refresh_credit_events", lambda c: None),
            mock.patch.object(di, "audit_table_exists",
                              lambda c: has_audit_table),
            mock.patch.object(di, "upsert_audit_opinion",
                              fake_upsert_audit),
            mock.patch.object(di, "upsert_financials",
                              upsert_fin or default_upsert_fin),
            mock.patch.object(di.time, "sleep", lambda *_: None),
            mock.patch.object(sys, "argv", ["daily_ingest.py"]),
        ]
        if monotonic is not None:
            patches.append(mock.patch.object(di.time, "monotonic",
                                             monotonic))
        if today is not None:
            # 여러 날 실행 재현용: kst_today를 그날 날짜로 고정한다.
            # 고정하지 않으면 예정일 23일을 돌려도 기록 날짜가
            # 하루로 뭉개져 여러 날 거동을 검증할 수 없다
            # (클로드 v6 L-1).
            patches.append(mock.patch.object(
                di, "kst_today", lambda now=None: today))
        stdout = io.StringIO()
        for patch in patches:
            patch.start()
        try:
            with contextlib.redirect_stdout(stdout):
                code = di.main()
        finally:
            for patch in reversed(patches):
                patch.stop()
        return code, calls, saved, stdout.getvalue()

    def retry_conn(self, age=3, corp="00843900", audits=(), fins=()):
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=age)
        rcept = f"{rcept_dt:%Y%m%d}000001"
        row = (corp, "x", "191410", f"사업보고서 ({year}.12)",
               rcept, rcept_dt)
        return FakeConn([row], audits=audits, fins=fins), year, rcept

    def fixed_filing_conn(self, corps, filed, year, attempts=None,
                          endpoint_attempts=None, audits=(),
                          fins=(), legacy_attempts=None):
        """동일 접수일 집단. 날짜를 진행시키는 여러 날 재현용이다.

        접수번호는 filed 날짜 접두사를 쓰고, 실행 날짜는
        run_db_main(today=filed+age)로 넘긴다(클로드 v6 L-1).
        """
        rows = [(corp, "x", "191410", f"사업보고서 ({year}.12)",
                 f"{filed:%Y%m%d}{int(corp):06d}", filed)
                for corp in corps]
        conn = FakeConn(rows, audits=audits, fins=fins,
                        attempts=attempts)
        conn.endpoint_attempts = dict(endpoint_attempts or {})
        conn.legacy_attempts = dict(legacy_attempts or {})
        return conn

    def ok_fetch(self, year, rcept, opinion="의견거절"):
        def fetch(ep, params):
            if ep.startswith("accnut"):
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": opinion,
                     "adtor": "a", "rcept_no": rcept}]}
            return {"status": "000", "list": [
                {"corp_code": params["corp_code"],
                 "bsns_year": str(year), "reprt_code": "11011",
                 "fs_div": "CFS", "sj_div": "BS", "account_nm": name,
                 "thstrm_amount": "100", "frmtrm_amount": "90",
                 "ord": str(i), "currency": "KRW", "rcept_no": rcept}
                for i, name in enumerate(CORE, 1)]}
        return fetch

    def test_out_of_window_missing_is_retried(self):
        conn, year, rcept = self.retry_conn(age=3)
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept))
        self.assertEqual(code, 0)
        self.assertEqual(saved[("00843900", year)], "disclaimer")
        self.assertEqual(saved["finish"], "success")
        endpoints = [ep for ep, _ in calls]
        self.assertIn("accnutAdtorNmNdAdtOpinion.json", endpoints)
        self.assertIn("fnlttSinglAcnt.json", endpoints)

    def test_fin_residual_incomplete_is_partial(self):
        # 응답은 완전하지만 upsert가 DB에 반영되지 않은 경우.
        conn, year, rcept = self.retry_conn(age=3)
        code, _, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept, opinion="적정"),
            upsert_fin=lambda c, rows: len(rows))
        self.assertEqual(code, 10)
        self.assertIn("fin_residual_incomplete", saved["error"])

    def test_no_audit_table_fin_complete_is_partial(self):
        today = di.kst_today()
        year = today.year - 1
        conn, _, rcept = self.retry_conn(
            age=3, fins=full_fin(year=year,
                                 rcept=f"{today - timedelta(days=3):%Y%m%d}000001"))
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            has_audit_table=False)
        self.assertEqual(code, 10)
        self.assertIn("retry_audit_unchecked_no_table", saved["error"])
        # 재무가 완전하므로 재무 재시도 호출은 없어야 한다.
        self.assertNotIn("fnlttSinglAcnt.json",
                         [ep for ep, _ in calls])

    def test_expired_full_list_on_stdout_sorted(self):
        today = di.kst_today()
        year = today.year - 1
        rows = []
        for i, corp in enumerate(("00000003", "00000001", "00000002")):
            rcept_dt = today - timedelta(days=100)
            rows.append((corp, "x", "191410",
                         f"사업보고서 ({year}.12)",
                         f"{rcept_dt:%Y%m%d}{i:06d}", rcept_dt))
        conn = FakeConn(rows)
        code, _, saved, stdout = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        lines = [line for line in stdout.splitlines()
                 if line.startswith("retry_expired ")]
        self.assertEqual(lines, [
            f"retry_expired 00000001 {year}",
            f"retry_expired 00000002 {year}",
            f"retry_expired 00000003 {year}"])
        self.assertIn("retry_expired", saved["error"])

    def test_time_budget_skips_retry(self):
        conn, year, rcept = self.retry_conn(age=3)
        ticks = iter([0.0, 100000.0, 100000.0, 100000.0])
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        self.assertIn("retry_time_budget_exceeded", saved["error"])
        endpoints = [ep for ep, _ in calls]
        self.assertNotIn("accnutAdtorNmNdAdtOpinion.json", endpoints)
        self.assertNotIn("fnlttSinglAcnt.json", endpoints)

    def test_circuit_breaker_stops_remaining_retries(self):
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=3)
        rows = [(f"{i:08d}", "x", "191410",
                 f"사업보고서 ({year}.12)",
                 f"{rcept_dt:%Y%m%d}{i:06d}", rcept_dt)
                for i in range(4)]
        conn = FakeConn(rows)

        def failing_fetch(ep, params):
            raise RuntimeError("api down")

        code, calls, saved, _ = self.run_db_main(conn, failing_fetch)
        self.assertEqual(code, 10)
        self.assertIn("retry_circuit_open", saved["error"])
        # 엔드포인트별 연속 실패 3회(대상 3개×2개) 뒤 남은
        # 대상은 시도하지 않는다.
        endpoints = [ep for ep, _ in calls if ep != "list.json"]
        self.assertEqual(len(endpoints), 6)


class V2RotationTest(unittest.TestCase):
    """챗지피티 v2 높음 1: 순환 기아 완전 해소 시뮬레이션."""

    def cohort(self, size, age, stale=False, start=0):
        return [{"corp_code": f"{start + i:08d}", "year": 2026,
                 "age_days": age, "stale_only": stale}
                for i in range(size)]

    def test_same_filing_day_cohort_all_selected(self):
        for size in (750, 800, 1000):
            covered = set()
            for age in range(3, 93):
                if not di.retry_due(age):
                    continue
                selected, deferred = di.select_due_targets(
                    self.cohort(size, age), TODAY)
                self.assertEqual(
                    len(selected),
                    min(di.MAX_RETRY_TARGETS_PER_RUN, size),
                    (size, age))
                covered.update(t["corp_code"] for t in selected)
            self.assertEqual(len(covered), size, size)

    def test_attempt_index_follows_due_days(self):
        self.assertEqual([di.attempt_index(age)
                          for age in di.RETRY_DUE_DAYS],
                         list(range(23)))
        self.assertEqual(di.attempt_index(90), 20)

    def test_urgent_cohort_rotates_not_fixed(self):
        covered = set()
        for age in (90, 91, 92):
            selected, _ = di.select_due_targets(
                self.cohort(200, age), TODAY)
            covered.update(t["corp_code"] for t in selected)
        # 고정 정렬이면 50건만 반복 선택된다.
        self.assertEqual(len(covered), 150)

    def test_mixed_age_cohorts_share_capacity(self):
        due = self.cohort(100, 8) + self.cohort(100, 13, start=1000)
        selected, _ = di.select_due_targets(due, TODAY)
        by_age = {}
        for target in selected:
            by_age[target["age_days"]] = \
                by_age.get(target["age_days"], 0) + 1
        self.assertEqual(by_age, {8: 25, 13: 25})
        due = (self.cohort(100, 8) + self.cohort(100, 13, start=1000)
               + self.cohort(100, 21, start=2000))
        selected, _ = di.select_due_targets(due, TODAY)
        by_age = {}
        for target in selected:
            by_age[target["age_days"]] = \
                by_age.get(target["age_days"], 0) + 1
        self.assertEqual(sorted(by_age.values()), [16, 17, 17])
        self.assertEqual(by_age[21], 17)  # 나이 많은 집단 우선

    def test_stale_only_behind_true_missing(self):
        # 진짜 결측이 우선이지만 후순위 최소 몫(5건)은 보장된다.
        due = self.cohort(50, 8) + self.cohort(50, 8, stale=True,
                                               start=1000)
        selected, deferred = di.select_due_targets(due, TODAY)
        self.assertEqual(
            sum(1 for t in selected if t["stale_only"]),
            di.RETRY_LOW_PRIORITY_RESERVE)
        self.assertEqual(
            sum(1 for t in selected if not t["stale_only"]),
            di.MAX_RETRY_TARGETS_PER_RUN
            - di.RETRY_LOW_PRIORITY_RESERVE)
        due = self.cohort(30, 8) + self.cohort(50, 8, stale=True,
                                               start=1000)
        selected, _ = di.select_due_targets(due, TODAY)
        self.assertEqual(
            sum(1 for t in selected if t["stale_only"]), 20)


class V2AuditGuardTest(unittest.TestCase):
    """챗지피티 v2 높음 2: 최신 정정 미반영 차단 해제 방지."""

    class AuditConn:
        def __init__(self, existing):
            self.existing = existing
            self.inserts = []

        def cursor(self):
            conn = self

            class Cursor:
                rowcount = 1

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def execute(self, sql, params=None):
                    if sql.strip().startswith("SELECT"):
                        self.row = conn.existing
                    else:
                        conn.inserts.append((sql, params))

                def fetchone(self):
                    return self.row

            return Cursor()

    def upsert(self, existing, parsed, latest=None):
        import audit_opinions as ao
        conn = self.AuditConn(existing)
        result = ao.upsert_audit_opinion(
            conn, "00843900", 2026, parsed, latest_rcept_no=latest)
        return result, conn

    def test_intermediate_clean_does_not_release_block(self):
        # 기존 disclaimer -> 중간 clean -> 최신 정정 미확인.
        result, conn = self.upsert(
            ("disclaimer", "20270301000001"),
            {"opinion_class": "clean",
             "rcept_no": "20270310000001"},
            latest="20270320000001")
        self.assertEqual(result, "preserved")
        self.assertEqual(conn.inserts, [])

    def test_clean_at_latest_releases_block(self):
        result, conn = self.upsert(
            ("disclaimer", "20270301000001"),
            {"opinion_class": "clean",
             "rcept_no": "20270320000001"},
            latest="20270320000001")
        self.assertEqual(result, "downgraded")
        self.assertEqual(len(conn.inserts), 1)

    def test_older_nonblock_does_not_reverse_update(self):
        result, conn = self.upsert(
            ("clean", "20270310000001"),
            {"opinion_class": "qualified",
             "rcept_no": "20270301000001"},
            latest="20270310000001")
        self.assertEqual(result, "preserved")
        self.assertEqual(conn.inserts, [])

    def test_older_block_still_saved_conservatively(self):
        result, conn = self.upsert(
            ("clean", "20270310000001"),
            {"opinion_class": "disclaimer",
             "rcept_no": "20270301000001"},
            latest="20270310000001")
        self.assertEqual(result, "saved")
        self.assertEqual(len(conn.inserts), 1)

    def test_invalid_rcept_clean_does_not_release_block(self):
        result, conn = self.upsert(
            ("adverse", "20270301000001"),
            {"opinion_class": "clean", "rcept_no": "깨짐"},
            latest="20270320000001")
        self.assertEqual(result, "preserved")
        self.assertEqual(conn.inserts, [])


class V2FinMismatchTest(unittest.TestCase):
    """챗지피티 v2 높음 3: 계정명 변형 공존 MAX 불일치."""

    def entries(self, extra=(), operating=-10):
        rows = [{"fs_div": "CFS", "sj_div": "BS", "account_nm": name,
                 "amount": operating if name == "영업이익" else 100,
                 "currency": "KRW", "rcept_no": LATEST_RCEPT}
                for name in CORE]
        return rows + list(extra)

    def test_negative_transition_variant_mismatch(self):
        status = di.fin_core_status(
            self.entries(extra=[{
                "fs_div": "CFS", "sj_div": "BS",
                "account_nm": "영업이익(손실)", "amount": 100,
                "currency": "KRW", "rcept_no": OLD_RCEPT}]),
            LATEST_RCEPT)
        self.assertEqual(status["mismatch"], ["영업이익"])
        self.assertEqual(status["missing"], [])
        self.assertEqual(status["stale_only"], [])

    def test_retained_earnings_variant_mismatch(self):
        rows = self.entries(operating=100)
        for row in rows:
            if row["account_nm"] == "이익잉여금":
                row["amount"] = -50
        rows.append({"fs_div": "CFS", "sj_div": "BS",
                     "account_nm": "이익잉여금(결손금)", "amount": 100,
                     "currency": "KRW", "rcept_no": OLD_RCEPT})
        status = di.fin_core_status(rows, LATEST_RCEPT)
        self.assertEqual(status["mismatch"], ["이익잉여금"])

    def test_same_account_different_sj_div_mismatch(self):
        status = di.fin_core_status(
            self.entries(extra=[{
                "fs_div": "CFS", "sj_div": "IS",
                "account_nm": "영업이익", "amount": 100,
                "currency": "KRW", "rcept_no": OLD_RCEPT}]),
            LATEST_RCEPT)
        self.assertEqual(status["mismatch"], ["영업이익"])

    def test_same_amount_variant_is_complete(self):
        status = di.fin_core_status(
            self.entries(operating=100, extra=[{
                "fs_div": "CFS", "sj_div": "BS",
                "account_nm": "영업이익(손실)", "amount": 100,
                "currency": "KRW", "rcept_no": OLD_RCEPT}]),
            LATEST_RCEPT)
        self.assertEqual(status, {"missing": [], "stale_only": [],
                                  "mismatch": []})

    def test_stale_only_classification(self):
        rows = self.entries(operating=100)
        for row in rows:
            row["rcept_no"] = OLD_RCEPT
        status = di.fin_core_status(rows, LATEST_RCEPT)
        self.assertEqual(sorted(status["stale_only"]), sorted(CORE))
        self.assertEqual(status["missing"], [])

    def test_mismatch_is_retry_target_and_reconciled(self):
        fins = full_fin()
        fins = [row[:5] + (-10 if row[4] == "영업이익" else row[5],)
                + row[6:] for row in fins]
        fins.append(("00843900", 2026, "CFS", "BS", "영업이익(손실)",
                     100, "KRW", OLD_RCEPT))
        conn = FakeConn([disclosure(age=3)],
                        audits=[audit_row()], fins=fins)
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_fin"])
        self.assertFalse(due[0]["stale_only"])
        deleted = di.reconcile_stale_core_variants(
            conn, "00843900", 2026, LATEST_RCEPT)
        self.assertEqual(
            deleted,
            [("CFS", "BS", "영업이익(손실)", 100, OLD_RCEPT)])
        self.assertEqual(
            di.fin_residual_missing(conn, "00843900", 2026,
                                    LATEST_RCEPT), [])

    def test_different_sj_div_not_reconciled(self):
        fins = full_fin()
        fins = [row[:5] + (-10 if row[4] == "영업이익" else row[5],)
                + row[6:] for row in fins]
        fins.append(("00843900", 2026, "CFS", "IS", "영업이익",
                     100, "KRW", OLD_RCEPT))
        conn = FakeConn(fins=fins)
        deleted = di.reconcile_stale_core_variants(
            conn, "00843900", 2026, LATEST_RCEPT)
        self.assertEqual(deleted, [])
        self.assertEqual(
            di.fin_residual_status(conn, "00843900", 2026,
                                   LATEST_RCEPT)["mismatch"],
            ["영업이익"])


class V2BoundaryTest(unittest.TestCase):
    """접수번호 형식, stale-only 도출, rollback 격리."""

    def test_financial_rows_bad_and_missing_rcept(self):
        import dart_common as dc
        base = {"corp_code": "00843900", "bsns_year": "2026",
                "reprt_code": "11011", "fs_div": "CFS",
                "sj_div": "BS", "account_nm": "자산총계",
                "thstrm_amount": "100", "frmtrm_amount": "90",
                "ord": "1", "currency": "KRW"}
        stats = {}
        rows = dc.financial_rows(
            [dict(base, rcept_no="20270407000001"),
             dict(base, account_nm="유동자산", rcept_no=None),
             dict(base, account_nm="유동부채", rcept_no=""),
             dict(base, account_nm="자본총계", rcept_no="깨짐"),
             dict(base, account_nm="부채총계",
                  rcept_no="2027040700001"),
             dict(base, account_nm="자본금", rcept_no=20270407000001),
             dict(base, account_nm="영업이익",
                  rcept_no=" 20270407000002 ")], stats)
        self.assertEqual([row[5] for row in rows],
                         ["자산총계", "유동자산", "유동부채", "영업이익"])
        self.assertEqual(rows[1][9], None)
        self.assertEqual(rows[3][9], "20270407000002")
        self.assertEqual(stats, {"rcept_missing": 2,
                                 "bad_rcept_no": 3})

    def test_upsert_financials_excludes_bad_rcept(self):
        import dart_common as dc
        bad = ("00843900", 2026, "11011", "CFS", "BS", "자산총계",
               100, 90, "KRW", "zzzzzzzzzzzzzz", 1)
        self.assertEqual(dc.upsert_financials(None, [bad]), 0)

    def test_stale_only_target_flag(self):
        conn = FakeConn(
            [disclosure(age=3)],
            audits=[audit_row(opinion="clean", rcept=OLD_RCEPT)],
            fins=full_fin(rcept=OLD_RCEPT))
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["stale_only"])
        conn = FakeConn(
            [disclosure(age=3)],
            fins=full_fin(rcept=OLD_RCEPT))
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertFalse(due[0]["stale_only"])

    def test_api_response_kind(self):
        self.assertEqual(di.api_response_kind({"status": "000"}), "ok")
        self.assertEqual(
            di.api_response_kind({"status": "013"}), "no_data")
        self.assertEqual(
            di.api_response_kind({"status": "020"}), "error")
        self.assertEqual(di.api_response_kind({}), "error")
        self.assertEqual(di.api_response_kind(None), "not_dict")

    def test_rollback_failure_isolated_and_not_success(self):
        import dart_common as dc

        class BrokenConn:
            def __init__(self):
                self.params = None
                self.committed = False

            def rollback(self):
                raise RuntimeError("connection closed")

            def cursor(self):
                conn = self

                class Cursor:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def execute(self, sql, params=None):
                        conn.params = params

                return Cursor()

            def commit(self):
                self.committed = True

        self.assertIsInstance(
            dc.safe_rollback(BrokenConn()), RuntimeError)
        conn = BrokenConn()
        self.assertEqual(
            dc.finish_run(conn, 1, "success", 1, 1, None), "partial")
        self.assertEqual(conn.params[0], "partial")
        self.assertIn("rollback_failed", conn.params[3])
        failed = []
        di.record_rollback(BrokenConn(), failed, "test")
        self.assertEqual(failed[0][:2], ["rollback_failed", "test"])


class V2MainGuardTest(unittest.TestCase):
    """시간 예산·차단기·창 안 보호 통합."""

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch

    def test_budget_checked_before_fin_call(self):
        conn, year, rcept = self.retry_conn(age=3)
        ticks = iter([0.0, 10.0, 100000.0])
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        endpoints = [ep for ep, _ in calls]
        self.assertIn("accnutAdtorNmNdAdtOpinion.json", endpoints)
        self.assertNotIn("fnlttSinglAcnt.json", endpoints)
        self.assertIn("retry_time_budget_exceeded_before_fin",
                      saved["error"])

    def test_api_error_dict_trips_circuit(self):
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=3)
        rows = [(f"{i:08d}", "x", "191410",
                 f"사업보고서 ({year}.12)",
                 f"{rcept_dt:%Y%m%d}{i:06d}", rcept_dt)
                for i in range(4)]
        code, calls, saved, _ = self.run_db_main(
            FakeConn(rows),
            lambda ep, params: {"status": "020",
                                "message": "limit"})
        self.assertEqual(code, 10)
        self.assertIn("retry_circuit_open", saved["error"])
        self.assertIn("audit_api_error", saved["error"])
        endpoints = [ep for ep, _ in calls if ep != "list.json"]
        self.assertEqual(len(endpoints), 6)

    def test_no_data_013_does_not_trip_circuit(self):
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=3)
        rows = [(f"{i:08d}", "x", "191410",
                 f"사업보고서 ({year}.12)",
                 f"{rcept_dt:%Y%m%d}{i:06d}", rcept_dt)
                for i in range(4)]
        code, calls, saved, _ = self.run_db_main(
            FakeConn(rows), lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertNotIn("retry_circuit_open", saved["error"])
        self.assertIn("audit_no_data", saved["error"])
        self.assertIn("fin_no_data", saved["error"])
        endpoints = [ep for ep, _ in calls if ep != "list.json"]
        self.assertEqual(len(endpoints), 8)

    def window_rows(self, count):
        today = di.kst_today()
        year = today.year - 1
        return [{"corp_code": f"{i:08d}", "corp_name": "x",
                 "stock_code": "191410", "corp_cls": "K",
                 "report_nm": f"사업보고서 ({year}.12)",
                 "rcept_no": f"{today:%Y%m%d}{i:06d}",
                 "flr_nm": "x", "rcept_dt": f"{today:%Y%m%d}",
                 "rm": ""} for i in range(count)], year

    def test_window_circuit_breaker_protects_scoring(self):
        rows, _year = self.window_rows(12)
        code, calls, saved, _ = self.run_db_main(
            FakeConn(), lambda ep, params: {"status": "020"},
            list_rows=rows)
        self.assertEqual(code, 10)
        self.assertIn("window_circuit_open", saved["error"])
        self.assertIn("window_skipped", saved["error"])
        endpoints = [ep for ep, _ in calls if ep != "list.json"]
        # 감사의견 전체를 먼저 받고 재무를 받는다. 엔드포인트마다
        # 연속 실패 10회에서 멈추고 남은 2개씩 건너뛴다.
        self.assertEqual(len(endpoints), 20)
        self.assertEqual(saved["finish"], "partial")

    def test_window_time_budget_skips_remaining(self):
        rows, _year = self.window_rows(2)
        ticks = iter([0.0, 100000.0])
        code, calls, saved, _ = self.run_db_main(
            FakeConn(), lambda ep, params: {"status": "000",
                                            "list": []},
            list_rows=rows,
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        self.assertIn("window_time_budget_exceeded", saved["error"])
        endpoints = [ep for ep, _ in calls if ep != "list.json"]
        self.assertEqual(endpoints, [])

    def test_expired_stale_only_reason_separated(self):
        today = di.kst_today()
        year = today.year - 1
        conn, _year, _rcept = self.retry_conn(
            age=100,
            audits=[("00843900", year, "clean", "20260101000001")],
            fins=full_fin(year=year, rcept="20260101000001"))
        code, _calls, saved, _stdout = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_expired_stale_only", saved["error"])
        self.assertNotIn('"retry_expired"', saved["error"])



class V3RereviewTest(unittest.TestCase):
    """클로드·챗지피티 v3 재검수 지적 반영 회귀 테스트."""

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch

    def cohort(self, size, age, start=0):
        return [{"corp_code": f"{start + i:08d}", "year": 2026,
                 "age_days": age, "stale_only": False}
                for i in range(size)]

    def test_dynamic_cohort_all_selected_despite_recovery(self):
        # 공통 높음 재현: 동일 접수일 1000개, 예정일 23일 전부
        # 실행, 하루 50개, 매 예정일 선택분 중 10개 복구(이탈).
        # 용량 1150이라 전 기업 최소 1회 선택돼야 한다.
        alive = self.cohort(1000, 3)
        seen = set()
        for age in di.RETRY_DUE_DAYS:
            for target in alive:
                target["age_days"] = age
            selected, deferred = di.select_due_targets(alive, TODAY)
            self.assertEqual(len(selected), 50, age)
            seen.update(t["corp_code"] for t in selected)
            recovered = {t["corp_code"] for t in selected[:10]}
            alive = [t for t in alive
                     if t["corp_code"] not in recovered]
        self.assertEqual(len(seen), 1000)

    def test_dynamic_cohort_success_rate_30_percent(self):
        # 클로드 시뮬레이션 조건(성공률 30%)에서도 미선택이
        # 없어야 한다. 복구는 선택 순서 앞쪽 30%로 고정한다.
        alive = self.cohort(1000, 3)
        seen = set()
        for age in di.RETRY_DUE_DAYS:
            for target in alive:
                target["age_days"] = age
            selected, _ = di.select_due_targets(alive, TODAY)
            seen.update(t["corp_code"] for t in selected)
            recovered = {t["corp_code"]
                         for t in selected[:int(len(selected) * 0.3)]}
            alive = [t for t in alive
                     if t["corp_code"] not in recovered]
        self.assertEqual(len(seen), 1000)

    def test_finish_run_partial_demotion_reaches_exit_code(self):
        # 챗지피티 M1: failed가 비어도 finish_run이 rollback
        # 실패로 partial 강등하면 종료 코드는 10이어야 한다.
        conn, year, rcept = self.retry_conn(age=3)
        conn.finish_status = "partial"
        code, _calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept))
        self.assertEqual(saved["finish"], "success")
        self.assertEqual(code, 10)

    def test_block_audit_stale_correction_is_target(self):
        # 클로드 M2: disclaimer R1 뒤 [기재정정] R2가 최신이면
        # 재무가 완전해도 감사의견 재수집 대상·partial이다.
        conn = FakeConn(
            [disclosure(age=8,
                        report="[기재정정]사업보고서 (2026.12)")],
            audits=[audit_row(opinion="disclaimer", rcept=OLD_RCEPT)],
            fins=full_fin())
        due, waiting, expired, deferred, _ = di.find_retry_targets(
            conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["need_audit"])
        self.assertFalse(due[0]["need_fin"])
        self.assertEqual((waiting, expired, deferred), ([], [], []))
        # adverse도 같고, 저장 접수번호가 없으면 역시 대상이다.
        for opinion, stored in (("adverse", OLD_RCEPT),
                                ("disclaimer", None)):
            conn = FakeConn(
                [disclosure(age=8)],
                audits=[audit_row(opinion=opinion, rcept=stored)],
                fins=full_fin())
            due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
            self.assertEqual(len(due), 1, (opinion, stored))
            self.assertTrue(due[0]["need_audit"], (opinion, stored))

    def test_attachment_only_does_not_reset_age_or_latest(self):
        # 클로드 M3: [첨부추가]·[첨부정정]은 본문 최신 접수를
        # 바꾸지 않는다. 원래 접수 기준 나이·최신성으로 판단한다.
        for prefix in ("[첨부추가]", "[첨부정정]"):
            self.assertTrue(di.is_attachment_only_annual(
                f"{prefix}사업보고서 (2026.12)"), prefix)
            conn = FakeConn(
                [disclosure(age=8, rcept=OLD_RCEPT),
                 disclosure(age=3, rcept=LATEST_RCEPT,
                            report=f"{prefix}사업보고서 (2026.12)")],
                audits=[audit_row(opinion="disclaimer",
                                  rcept=OLD_RCEPT)],
                fins=full_fin(rcept=OLD_RCEPT))
            due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
            # 첨부 접수가 최신으로 잡히면 나이 3·stale 대상이
            # 되지만, 본문 기준이면 나이 8이고 의견·재무 모두
            # 본문 접수를 반영해 대상이 아니다.
            self.assertEqual(due, [], prefix)
        # 첨부만 있으면 도출 대상이 아니다.
        conn = FakeConn([disclosure(
            age=3, report="[첨부정정]사업보고서 (2026.12)")])
        self.assertEqual(
            di.find_retry_targets(conn, TODAY, set(), True),
            ([], [], [], [], []))
        # [기재정정]이 함께 있으면 본문 정정으로 본다.
        self.assertFalse(di.is_attachment_only_annual(
            "[첨부정정][기재정정]사업보고서 (2026.12)"))
        self.assertFalse(di.is_attachment_only_annual(
            "[기재정정]사업보고서 (2026.12)"))

    def test_delete_guard_blocks_concurrent_update(self):
        # 챗지피티 M2 / 클로드 L2: 판정 뒤 행이 동시 갱신되면
        # DELETE의 rcept_no 가드가 최신 행 삭제를 막는다.
        fins = full_fin()
        fins = [row[:5] + (-10 if row[4] == "영업이익" else row[5],)
                + row[6:] for row in fins]
        fins.append(("00843900", 2026, "CFS", "BS", "영업이익(손실)",
                     100, "KRW", OLD_RCEPT))
        conn = FakeConn(fins=fins)

        def concurrent_update(c):
            c.fins = [
                row[:7] + ("20270409000001",)
                if row[4] == "영업이익(손실)" else row
                for row in c.fins]

        conn.before_delete = concurrent_update
        deleted = di.reconcile_stale_core_variants(
            conn, "00843900", 2026, LATEST_RCEPT)
        self.assertEqual(deleted, [])
        self.assertTrue(any(row[4] == "영업이익(손실)"
                            for row in conn.fins))
        delete_sql = next(sql for sql, _ in conn.queries
                          if sql.strip().startswith("DELETE"))
        self.assertIn("AND rcept_no = %s", delete_sql)
        self.assertIn("amount IS NOT DISTINCT FROM %s", delete_sql)
        self.assertIn("EXISTS", delete_sql)

    def test_circuit_rechecked_before_fin_call(self):
        # 챗지피티 M3: 재무 연속 실패가 임계에 닿은 뒤에는
        # 감사의견이 성공해도 재무 호출에 진입하지 않는다.
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=3)
        rows = [(f"{i:08d}", "x", "191410",
                 f"사업보고서 ({year}.12)",
                 f"{rcept_dt:%Y%m%d}{i:06d}", rcept_dt)
                for i in range(5)]
        fin_calls = []

        def fetch(ep, params):
            if ep.startswith("accnut"):
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": "적정",
                     "adtor": "a",
                     "rcept_no": f"{rcept_dt:%Y%m%d}000001"}]}
            fin_calls.append(params["corp_code"])
            raise RuntimeError("fin api down")

        code, _calls, saved, _ = self.run_db_main(
            FakeConn(rows), fetch)
        self.assertEqual(code, 10)
        # 재무 호출은 임계 3회까지만, 이후 대상은 건너뜀 기록.
        self.assertEqual(len(fin_calls), 3)
        self.assertIn("retry_skipped_circuit_open", saved["error"])

    def test_truncate_failed_json_stays_valid(self):
        # 챗지피티 L2: 4000자 절단이 JSON을 깨면 안 된다.
        failed = [["window_skipped", 3]] + [
            [f"{i:08d}", 2026, "audit_fetch", "x" * 200]
            for i in range(50)]
        text = di.truncate_failed_json(failed)
        self.assertLessEqual(len(text), 4000)
        parsed = json.loads(text)
        self.assertEqual(parsed[0], ["window_skipped", 3])
        self.assertEqual(parsed[-1][0], "truncated")
        self.assertGreater(parsed[-1][1], 0)
        # 항목 하나가 한도를 넘어도 유효한 JSON이다.
        text = di.truncate_failed_json([["big", "y" * 10000]])
        self.assertLessEqual(len(text), 4000)
        self.assertTrue(json.loads(text))


class V4RereviewTest(unittest.TestCase):
    """클로드·챗지피티 v4 재검수 지적 반영 회귀 테스트.

    선택 시뮬레이션은 시도 이력(retry_attempts 정렬 힌트)이
    있는 상태를 전제한다. 선택된 대상은 attempt_count가
    늘어 다음 날 미시도 기업보다 뒤로 간다.
    """

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch

    def cohort(self, codes, age, low=False):
        return [{"corp_code": code, "year": 2026, "age_days": age,
                 "stale_only": low, "low_priority": low,
                 "attempt_count": 0, "last_attempt_on": None}
                for code in codes]

    def simulate(self, groups, recover=lambda selected: (),
                 skip_ages=()):
        """groups: [(codes, filed_offset, low)]. 달력일마다
        due인 집단만 모아 선택하고, 선택분은 시도 기록을
        남긴 뒤 recover가 고른 기업을 이탈시킨다.
        반환: (covered, last_deferred)"""
        alive = []
        for codes, offset, low in groups:
            for target in self.cohort(codes, 0, low=low):
                target["filed_offset"] = offset
                alive.append(target)
        covered = set()
        last_deferred = []
        day = 0
        while alive and day <= di.RETRY_ACTIVE_DAYS + 2:
            due = []
            for target in alive:
                age = day - target["filed_offset"]
                if age >= 0 and di.retry_due(age) \
                        and age not in skip_ages:
                    target["age_days"] = age
                    due.append(target)
            if due:
                selected, last_deferred = di.select_due_targets(
                    due, TODAY + timedelta(days=day))
                self.assertLessEqual(
                    len(selected), di.MAX_RETRY_TARGETS_PER_RUN)
                for target in selected:
                    target["attempt_count"] += 1
                    target["last_attempt_on"] = \
                        TODAY + timedelta(days=day)
                    covered.add(target["corp_code"])
                gone = {t["corp_code"] for t in recover(selected)}
                alive = [t for t in alive
                         if t["corp_code"] not in gone]
            day += 1
        return covered, last_deferred

    def test_two_filing_days_500_each_all_selected(self):
        # 챗지피티 H1 재현: 접수일 1일 차이 500+500개,
        # 하루 상한 50, 매 실행 앞 10개 복구. 홈 슬롯만으로는
        # 00000134 등이 끝까지 미선택이었다. 시도 이력이
        # 있으면 전 기업 최소 1회 선택돼야 한다.
        codes_a = [f"{i:08d}" for i in range(500)]
        codes_b = [f"{i:08d}" for i in range(500, 1000)]
        covered, _ = self.simulate(
            [(codes_a, 0, False), (codes_b, 1, False)],
            recover=lambda selected: selected[:10])
        self.assertEqual(len(covered), 1000)
        self.assertIn("00000134", covered)

    def test_random_codes_1000_several_seeds(self):
        # 클로드 M-1: 무작위 8자리 코드 1000개. 홈 슬롯
        # 크기 치우침과 무관하게 미시도 우선으로 전 기업
        # 최소 1회 선택돼야 한다(복구 10개 포함).
        import random
        for seed in (1, 7, 42, 2027):
            codes = [f"{n:08d}" for n in random.Random(seed).sample(
                range(100_000_000), 1000)]
            covered, _ = self.simulate(
                [(codes, 0, False)],
                recover=lambda selected: selected[:10])
            self.assertEqual(len(covered), 1000, seed)

    def test_one_missed_execution_still_all_selected(self):
        # 실행 1회 누락(나이 34일 구간 통째로 건너뜀)에도
        # 용량 22일×50=1100이라 전 기업 최소 1회여야 한다.
        codes = [f"{i:08d}" for i in range(1000)]
        covered, _ = self.simulate(
            [(codes, 0, False)],
            recover=lambda selected: selected[:10],
            skip_ages={34, 35, 36})
        self.assertEqual(len(covered), 1000)

    def test_low_priority_100_with_structural_60(self):
        # 후순위 100 + 구조적 결측 60(복구 없음). 후순위
        # 최소 몫 5건×23일=115라 후순위 전 기업 최소 1회
        # 선택돼야 한다.
        low_codes = [f"{i:08d}" for i in range(100)]
        true_codes = [f"{i:08d}" for i in range(1000, 1060)]
        covered, _ = self.simulate(
            [(low_codes, 0, True), (true_codes, 0, False)])
        self.assertTrue(set(low_codes) <= covered)
        self.assertTrue(set(true_codes) <= covered)

    def test_success_rate_30_percent_all_selected(self):
        codes = [f"{i:08d}" for i in range(1000)]
        covered, _ = self.simulate(
            [(codes, 0, False)],
            recover=lambda selected: selected[
                :int(len(selected) * 0.3)])
        self.assertEqual(len(covered), 1000)

    def test_capacity_shortage_is_deferred_not_silent(self):
        # 용량 자체가 부족한 조건은 전 기업 선택을 주장하지
        # 않는다. 2000개면 23일×50=1150개까지만 선택되고
        # 나머지는 deferred로 남는다(partial 표면화).
        codes = [f"{i:08d}" for i in range(2000)]
        covered, last_deferred = self.simulate([(codes, 0, False)])
        self.assertEqual(len(covered), 1150)
        self.assertTrue(last_deferred)
        # 후순위 200 + 구조적 결측 60도 같다: 후순위 몫
        # 5건×23일=115개까지만 선택된다.
        low_codes = [f"{i:08d}" for i in range(200)]
        true_codes = [f"{i:08d}" for i in range(1000, 1060)]
        covered, last_deferred = self.simulate(
            [(low_codes, 0, True), (true_codes, 0, False)])
        self.assertEqual(
            len([c for c in low_codes if c in covered]), 115)
        self.assertTrue(last_deferred)

    def test_attempt_state_loss_surfaces_as_partial(self):
        # 022 미적용: 수집은 계속되지만 partial로 드러난다.
        conn, year, rcept = self.retry_conn(age=3)
        conn.attempt_table = False
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept))
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_state_missing", saved["error"])
        endpoints = [ep for ep, _ in calls]
        self.assertIn("accnutAdtorNmNdAdtOpinion.json", endpoints)
        self.assertIn("fnlttSinglAcnt.json", endpoints)
        # 표가 있으면 시도가 기록되고 상태 partial이 없다.
        conn, year, rcept = self.retry_conn(age=3)
        code, _calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept))
        self.assertEqual(code, 0)
        self.assertEqual(
            conn.attempts[("00843900", year, rcept)][0], 1)
        # 나이 8일 미기록이어도 그 실행에서 기록·복구되면
        # 경보가 없다(v5 M3: 실행 후 잔여 기준). 잔여 경보
        # 케이스는 V5RereviewTest에서 따로 검증한다.
        conn, year, rcept = self.retry_conn(age=8)
        code, _calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept))
        self.assertEqual(code, 0)
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"] or "")

    def breaker_conn(self, audit_only_corp=None, fin_only_corp=None):
        today = di.kst_today()
        year = today.year - 1
        rcept_dt = today - timedelta(days=3)
        rows, audits, fins = [], [], []
        for i in range(5):
            corp = f"{i:08d}"
            rcept = f"{rcept_dt:%Y%m%d}{i:06d}"
            rows.append((corp, "x", "191410",
                         f"사업보고서 ({year}.12)", rcept, rcept_dt))
            if corp == audit_only_corp:
                fins += full_fin(corp=corp, year=year, rcept=rcept)
            if corp == fin_only_corp:
                audits.append((corp, year, "clean", rcept))
        return FakeConn(rows, audits=audits, fins=fins), year, rcept_dt

    def breaker_fetch(self, year, rcept_dt, down):
        def fetch(ep, params):
            corp = params["corp_code"]
            rcept = f"{rcept_dt:%Y%m%d}{int(corp):06d}"
            if ep.startswith("accnut"):
                if down == "audit":
                    raise RuntimeError("audit api down")
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": "적정",
                     "adtor": "a", "rcept_no": rcept}]}
            if down == "fin":
                raise RuntimeError("fin api down")
            return {"status": "000", "list": [
                {"corp_code": corp, "bsns_year": str(year),
                 "reprt_code": "11011", "fs_div": "CFS",
                 "sj_div": "BS", "account_nm": name,
                 "thstrm_amount": "100", "frmtrm_amount": "90",
                 "ord": str(i), "currency": "KRW",
                 "rcept_no": rcept}
                for i, name in enumerate(CORE, 1)]}
        return fetch

    def test_breaker_audit_down_fin_continues(self):
        # 공통 중간: 감사의견 장애가 재무까지 끊으면 안 된다.
        # 0~2번 양쪽 필요(감사의견 실패 3회로 차단기 열림),
        # 3번 감사의견만 필요, 4번 재무만 필요. 4번 재무
        # 호출까지 도달해야 한다.
        conn, year, rcept_dt = self.breaker_conn(
            audit_only_corp="00000003", fin_only_corp="00000004")
        code, calls, saved, _ = self.run_db_main(
            conn, self.breaker_fetch(year, rcept_dt, down="audit"))
        self.assertEqual(code, 10)
        fin_corps = [p["corp_code"] for ep, p in calls
                     if ep == "fnlttSinglAcnt.json"]
        audit_corps = [p["corp_code"] for ep, p in calls
                       if ep.startswith("accnut")]
        self.assertEqual(fin_corps, ["00000000", "00000001",
                                     "00000002", "00000004"])
        self.assertEqual(audit_corps, ["00000000", "00000001",
                                       "00000002"])
        self.assertIn("retry_skipped_circuit_open", saved["error"])

    def test_breaker_fin_down_audit_continues(self):
        # 반대 방향: 재무 장애가 감사의견까지 끊으면 안 된다.
        conn, year, rcept_dt = self.breaker_conn(
            audit_only_corp="00000004", fin_only_corp="00000003")
        code, calls, saved, _ = self.run_db_main(
            conn, self.breaker_fetch(year, rcept_dt, down="fin"))
        self.assertEqual(code, 10)
        audit_corps = [p["corp_code"] for ep, p in calls
                       if ep.startswith("accnut")]
        fin_corps = [p["corp_code"] for ep, p in calls
                     if ep == "fnlttSinglAcnt.json"]
        self.assertEqual(audit_corps, ["00000000", "00000001",
                                       "00000002", "00000004"])
        self.assertEqual(fin_corps, ["00000000", "00000001",
                                     "00000002"])
        self.assertIn("retry_skipped_circuit_open", saved["error"])

    def test_rollback_failure_keeps_partial_json_valid(self):
        # 챗지피티 M2: rollback 실패 메모가 partial 오류
        # JSON을 깨면 안 되고 종료 상태는 partial이어야 한다.
        import dart_common as dc

        class BrokenConn:
            def __init__(self):
                self.params = None

            def rollback(self):
                raise RuntimeError("connection closed")

            def cursor(self):
                conn = self

                class Cursor:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def execute(self, sql, params=None):
                        conn.params = params

                return Cursor()

            def commit(self):
                pass

        failed = [["window_skipped", 3]] + [
            [f"{i:08d}", 2026, "audit_fetch", "x" * 200]
            for i in range(50)]
        conn = BrokenConn()
        status = dc.finish_run(
            conn, 1, "partial", 1, 1,
            di.truncate_failed_json(failed))
        self.assertEqual(status, "partial")
        error = conn.params[3]
        self.assertLessEqual(len(error), 4000)
        parsed = json.loads(error)  # 깨졌으면 여기서 실패
        self.assertEqual(parsed[0], ["window_skipped", 3])
        # error가 없어도 유효한 JSON 목록이 남는다.
        conn = BrokenConn()
        self.assertEqual(
            dc.finish_run(conn, 1, "success", 1, 1, None),
            "partial")
        parsed = json.loads(conn.params[3])
        self.assertEqual(parsed[0][0], "rollback_failed")

    def test_stale_clean_audit_not_low_priority(self):
        # 클로드 L-1: stale clean 감사의견은 후순위 층에
        # 넣지 않는다. 재무만 stale이면 후순위다.
        conn = FakeConn(
            [disclosure(age=3)],
            audits=[audit_row(opinion="clean", rcept=OLD_RCEPT)],
            fins=full_fin(rcept=OLD_RCEPT))
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["stale_only"])
        self.assertFalse(due[0]["low_priority"])
        conn = FakeConn(
            [disclosure(age=3)],
            audits=[audit_row(opinion="clean", rcept=LATEST_RCEPT)],
            fins=full_fin(rcept=OLD_RCEPT))
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["low_priority"])

    def test_attachment_prefix_exact_rule(self):
        # 챗지피티 L2: 명시 규칙([첨부추가]·[첨부정정])만
        # 첨부 전용으로 본다.
        self.assertTrue(di.is_attachment_only_annual(
            "[첨부추가]사업보고서 (2026.12)"))
        self.assertTrue(di.is_attachment_only_annual(
            "[첨부정정]사업보고서 (2026.12)"))
        self.assertFalse(di.is_attachment_only_annual(
            "[첨부]사업보고서 (2026.12)"))
        self.assertFalse(di.is_attachment_only_annual(
            "[첨부서류추가]사업보고서 (2026.12)"))
        self.assertFalse(di.is_attachment_only_annual(
            "[첨부정정][기재정정]사업보고서 (2026.12)"))


class V5RereviewTest(unittest.TestCase):
    """클로드·챗지피티 v5 재검수 지적 반영 회귀 테스트.

    선택이 아니라 실제 호출 기준으로 검증한다(챗지피티 H1):
    배정량 이내 집단·복수 나이 집단·시간 예산·차단기에서
    미시도 기업이 실제로 호출되는지, 호출 없이 시도 기록만
    남지 않는지(M1)를 본다.
    """

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch
    fixed_filing_conn = MainRetryIntegrationTest.fixed_filing_conn

    def target(self, corp, age, count=0, low=False):
        return {"corp_code": corp, "year": 2026, "age_days": age,
                "stale_only": low, "low_priority": low,
                "attempt_count": count,
                "last_attempt_on": TODAY if count else None}

    def audit_only_conn(self, specs, attempts=None):
        """specs: [(corp, age)]. 재무는 완전, 감사의견만 결측."""
        today = di.kst_today()
        year = today.year - 1
        rows, fins = [], []
        for corp, age in specs:
            rcept_dt = today - timedelta(days=age)
            rcept = f"20270101{int(corp):06d}"
            rows.append((corp, "x", "191410",
                         f"사업보고서 ({year}.12)", rcept, rcept_dt))
            fins += full_fin(corp=corp, year=year, rcept=rcept)
        return FakeConn(rows, fins=fins, attempts=attempts), year

    def clean_audit_fetch(self, down=()):
        def fetch(ep, params):
            corp = params["corp_code"]
            if ep.startswith("accnut"):
                if corp in down:
                    raise RuntimeError("audit api down")
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": "적정",
                     "adtor": "a",
                     "rcept_no": f"20270101{int(corp):06d}"}]}
            return {"status": "013"}
        return fetch

    def test_unattempted_last_in_cohort_executes_first(self):
        # H1: 배정량 이내(전원 선택) 집단에서도 입력 마지막의
        # 미시도 기업이 실행 순서 맨 앞이어야 한다.
        due = [self.target(f"{i:08d}", 3, count=5) for i in range(3)]
        due.append(self.target("00000003", 3, count=0))
        selected, deferred = di.select_due_targets(due, TODAY)
        self.assertEqual(deferred, [])
        self.assertEqual(selected[0]["corp_code"], "00000003")

    def test_unattempted_in_later_cohort_executes_first(self):
        # H1: 집단 합친 뒤에도 뒤 집단 미시도 기업이 앞 집단
        # 기시도 기업보다 먼저 실행된다.
        due = [self.target(f"{i:08d}", 3, count=5) for i in range(3)]
        due.append(self.target("00000003", 8, count=0))
        selected, _ = di.select_due_targets(due, TODAY)
        self.assertEqual(selected[0]["corp_code"], "00000003")

    def test_actual_call_starvation_repro_23_days(self):
        # H1 재현: 동일 접수일 4개, 앞 3개 감사의견 반복 장애,
        # 4번째 정상, 상한 50, 재시도 예정일 23일 전부 실행.
        # 예전에는 4번째 실제 호출이 0회였다(차단기가 앞 3개
        # 실패로 열려 매번 건너뜀). 이제 2일째부터 미시도인
        # 4번째가 먼저 실행돼 호출돼야 한다. 실행 날짜를
        # 접수일+나이로 진행시킨다(클로드 v6 L-1: kst_today가
        # 고정되면 기록 날짜가 하루로 뭉개져 여러 날 거동을
        # 검증할 수 없다).
        corps = [f"{i:08d}" for i in range(4)]
        filed = date(2027, 3, 10)
        year = 2026
        fins = []
        for corp in corps:
            fins += full_fin(
                corp=corp, year=year,
                rcept=f"{filed:%Y%m%d}{int(corp):06d}")
        attempts, endpoint_attempts = {}, {}
        calls_by_day = []
        for age in di.RETRY_DUE_DAYS:
            conn = self.fixed_filing_conn(
                corps, filed, year, attempts=attempts,
                endpoint_attempts=endpoint_attempts, fins=fins)

            def fetch(ep, params):
                corp = params["corp_code"]
                if ep.startswith("accnut"):
                    if corp in corps[:3]:
                        raise RuntimeError("audit api down")
                    return {"status": "000", "list": [
                        {"bsns_year": "당기", "adt_opinion": "적정",
                         "adtor": "a",
                         "rcept_no":
                             f"{filed:%Y%m%d}{int(corp):06d}"}]}
                return {"status": "013"}

            code, calls, _saved, _ = self.run_db_main(
                conn, fetch, today=filed + timedelta(days=age))
            self.assertEqual(code, 10)
            attempts = conn.attempts
            endpoint_attempts = conn.endpoint_attempts
            calls_by_day.append(
                [p["corp_code"] for ep, p in calls
                 if ep.startswith("accnut")])
        self.assertEqual(calls_by_day[0], corps[:3])
        self.assertEqual(calls_by_day[1][0], corps[3])
        total_fourth = sum(day.count(corps[3])
                           for day in calls_by_day)
        self.assertEqual(total_fourth, 22)
        # 날짜가 진행돼 전체 횟수가 날마다 쌓이고 마지막
        # 시도일이 마지막 예정일이다.
        key0 = (corps[0], year, f"{filed:%Y%m%d}000000")
        self.assertEqual(attempts[key0][0], 23)
        self.assertEqual(attempts[key0][1],
                         filed + timedelta(days=92))
        key3 = (corps[3], year, f"{filed:%Y%m%d}000003")
        self.assertEqual(attempts[key3][0], 22)
        self.assertEqual(endpoint_attempts[key3], (22, 0))

    def test_budget_attempted_front_unattempted_behind_called(self):
        # H1+시간 예산: 앞 집단 기시도 기업이 예산을 소진하기
        # 전에 뒤 집단 미시도 기업이 먼저 호출돼야 한다.
        today = di.kst_today()
        year = today.year - 1
        attempts = {(f"{i:08d}", year, f"20270101{i:06d}"):
                    (5, today - timedelta(days=1)) for i in range(3)}
        conn, _year = self.audit_only_conn(
            [("00000000", 3), ("00000001", 3), ("00000002", 3),
             ("00000003", 8)], attempts=attempts)
        ticks = iter([0.0, 10.0, 100000.0])
        code, calls, saved, _ = self.run_db_main(
            conn, self.clean_audit_fetch(),
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        audit_corps = [p["corp_code"] for ep, p in calls
                       if ep.startswith("accnut")]
        self.assertEqual(audit_corps, ["00000003"])
        self.assertIn("retry_time_budget_exceeded", saved["error"])
        self.assertEqual(
            conn.attempts[("00000003", year, "20270101000003")][0], 1)

    def test_fin_only_budget_cross_records_no_attempt(self):
        # M1 재현: 재무 전용 1개, 진입 599.9초 통과 뒤 재무
        # 호출 직전 601초 중단이면 호출도 기록도 없어야 한다.
        conn, year, rcept = self.retry_conn(age=3)
        conn.audits = [("00843900", year, "clean", rcept)]
        ticks = iter([0.0, 599.9, 601.0])
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            monotonic=lambda: next(ticks, 601.0))
        self.assertEqual(code, 10)
        self.assertNotIn("fnlttSinglAcnt.json",
                         [ep for ep, _ in calls])
        self.assertEqual(conn.attempts, {})
        self.assertIn("retry_time_budget_exceeded_before_fin",
                      saved["error"])

    def test_audit_called_fin_budget_records_audit_only(self):
        # M1/L-4: 감사의견은 호출됐고 재무는 예산으로 중단되면
        # 감사의견 시도만 기록된다.
        conn, year, rcept = self.retry_conn(age=3)
        ticks = iter([0.0, 10.0, 100000.0])
        code, calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        self.assertIn("accnutAdtorNmNdAdtOpinion.json",
                      [ep for ep, _ in calls])
        self.assertNotIn("fnlttSinglAcnt.json",
                         [ep for ep, _ in calls])
        key = ("00843900", year, rcept)
        self.assertEqual(conn.attempts[key][0], 1)
        self.assertEqual(conn.endpoint_attempts[key], (1, 0))

    def test_circuit_all_skipped_records_no_attempt(self):
        # M1: 차단기로 전부 건너뛰는 대상은 시도 기록이 없어
        # 미시도 우선순위를 유지한다.
        corps = [f"{i:08d}" for i in range(5)]
        conn, year = self.audit_only_conn(
            [(corp, 3) for corp in corps])
        code, calls, saved, _ = self.run_db_main(
            conn, self.clean_audit_fetch(down=set(corps)))
        self.assertEqual(code, 10)
        self.assertEqual(
            sorted(corp for corp, _y, _r in conn.attempts),
            corps[:3])
        self.assertIn("retry_skipped_circuit_open", saved["error"])

    def test_record_failures_aggregated(self):
        # 클로드 L-2: 기록 실패는 건수+대표 사유 한 항목이다.
        corps = [f"{i:08d}" for i in range(3)]
        conn, _year = self.audit_only_conn(
            [(corp, 3) for corp in corps])
        with mock.patch.object(
                di, "record_retry_attempt",
                side_effect=RuntimeError("record down " + "x" * 300)):
            code, calls, saved, _ = self.run_db_main(
                conn, self.clean_audit_fetch())
        self.assertEqual(code, 10)
        self.assertEqual(
            len([1 for ep, _ in calls if ep.startswith("accnut")]), 3)
        parsed = json.loads(saved["error"])
        entries = [e for e in parsed
                   if e and e[0] == "retry_attempt_record_failed"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1], 3)
        self.assertTrue(entries[0][2].startswith("record down"))
        self.assertLessEqual(len(entries[0][2]), 200)

    def test_unrecorded_old_residual_only(self):
        # M3/L-3: expired는 경보 제외, waiting 잔여는 경보,
        # 예산으로 시도 못 한 due 잔여는 경보, 기록된 due는
        # 실패해도 경보 없음.
        conn, year, _rcept = self.retry_conn(age=100)
        code, _calls, saved, _ = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_expired", saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])
        conn, year, _rcept = self.retry_conn(age=11)
        code, _calls, saved, _ = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_unrecorded_old", saved["error"])
        conn, year, rcept = self.retry_conn(age=8)
        ticks = iter([0.0, 100000.0])
        code, _calls, saved, _ = self.run_db_main(
            conn, self.ok_fetch(year, rcept),
            monotonic=lambda: next(ticks, 100000.0))
        self.assertEqual(code, 10)
        self.assertEqual(conn.attempts, {})
        self.assertIn("retry_attempt_unrecorded_old", saved["error"])
        conn, year, _rcept = self.retry_conn(age=8)
        code, _calls, saved, _ = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])

    def test_truncate_rollback_survives_omitted_exact(self):
        # 클로드 L-1/챗지피티 L1: rollback 항목이 목록 뒤에
        # 있어도 절단에서 살아남고, 빠진 수가 정확하다.
        import dart_common as dc
        failed = [[f"{i:08d}", 2026, "audit_fetch", "x" * 200]
                  for i in range(50)]
        failed.append(["rollback_failed", "ctx", "boom"])
        text = dc.truncate_failed_json(failed)
        self.assertLessEqual(len(text), 4000)
        parsed = json.loads(text)
        self.assertIn(["rollback_failed", "ctx", "boom"], parsed)
        kept = [e for e in parsed if e[0] != "truncated"]
        marker = [e for e in parsed if e[0] == "truncated"]
        self.assertEqual(len(marker), 1)
        self.assertEqual(marker[0][1], 51 - len(kept))
        # 이미 절단된 목록에 rollback을 덧붙여 다시 절단해도
        # 원래 빠진 수가 사라지지 않는다.
        text = dc.truncate_failed_json(failed[:50])
        text = dc.append_failed_entry(
            text, ["rollback_failed", "finish_run", "boom"])
        parsed = json.loads(text)
        self.assertIn(["rollback_failed", "finish_run", "boom"],
                      parsed)
        kept = [e for e in parsed if e[0] != "truncated"]
        marker = [e for e in parsed if e[0] == "truncated"]
        self.assertEqual(marker[0][1], 51 - len(kept))
        # 큰 항목 뒤의 작은 항목은 담기고 빠진 수는 1이다.
        parsed = json.loads(dc.truncate_failed_json(
            [["big", "y" * 10000], ["small", 1]]))
        self.assertIn(["small", 1], parsed)
        self.assertIn(["truncated", 1], parsed)

    def test_record_attempt_monotonic_and_endpoints(self):
        # M2/L-4: 같은 날 재기록·과거 날짜 기록은 전체 횟수와
        # last_attempt_on을 되돌리지 못하고, 엔드포인트별
        # 횟수는 따로 센다. SQL에도 가드가 있어야 한다.
        conn = FakeConn()
        target = {"corp_code": "00000001", "year": 2026,
                  "row": {"rcept_no": "20270101000001"}}
        di.record_retry_attempt(conn, target, TODAY, "audit")
        di.record_retry_attempt(conn, target, TODAY, "fin")
        di.record_retry_attempt(
            conn, target, TODAY - timedelta(days=1), "audit")
        key = ("00000001", 2026, "20270101000001")
        self.assertEqual(conn.attempts[key], (1, TODAY))
        self.assertEqual(conn.endpoint_attempts[key], (2, 1))
        di.record_retry_attempt(
            conn, target, TODAY + timedelta(days=1), "fin")
        self.assertEqual(conn.attempts[key][0], 2)
        sql = conn.queries[-1][0]
        for token in ("GREATEST", "LEAST", "CASE WHEN",
                      "audit_attempt_count", "fin_attempt_count"):
            self.assertIn(token, sql)


class V6RereviewTest(unittest.TestCase):
    """클로드·챗지피티 v6 재검수 지적 반영 회귀 테스트.

    핵심은 엔드포인트별 미시도가 전체 횟수 동률에 가려지는
    반례(공통 높음/중간)와, 통합 실행 순서가 층을 무시하던
    문제(클로드 M-2)다. 실제 호출 기준으로, 날짜를
    진행시키며 검증한다(클로드 L-1).
    """

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch
    fixed_filing_conn = MainRetryIntegrationTest.fixed_filing_conn

    def target(self, corp, age, audit=0, fin=0, need_audit=True,
               need_fin=True, low=False, total=None):
        return {"corp_code": corp, "year": 2026, "age_days": age,
                "stale_only": low, "low_priority": low,
                "need_audit": need_audit, "need_fin": need_fin,
                "attempt_count": (max(audit, fin)
                                  if total is None else total),
                "audit_attempt_count": audit,
                "fin_attempt_count": fin,
                "last_attempt_on": TODAY}

    def test_endpoint_counts_not_masked_by_total(self):
        # 둘 다 결측: (감사의견 0, 재무 23)은 재무만 불려
        # 감사의견이 굶은 대상이라 전체 횟수가 같은 (23, 23)
        # 보다 먼저다(최솟값이 가른다). 다만 완전 미시도
        # (0, 0)보다는 뒤다. 예전 -max 우대(굶은 쪽이
        # 미시도보다 먼저)는 시간 예산과 결합해 완전 미시도
        # 기업을 굶겼다(챗지피티 v7 H1). 키는 (완전 미시도,
        # 최솟값, 합계, 마지막 시도일)이다.
        starved = self.target("00000003", 3, audit=0, fin=23,
                              total=23)
        fresh = self.target("00000004", 3, audit=0, fin=0,
                            total=0)
        tried = self.target("00000000", 3, audit=23, fin=23,
                            total=23)
        ordered = sorted([tried, fresh, starved],
                         key=di._attempt_order_key)
        self.assertEqual([t["corp_code"] for t in ordered],
                         ["00000004", "00000003", "00000000"])
        # 하나만 필요하면 필요 없는 쪽 횟수는 키에 넣지 않는다.
        audit_only_many_fin = self.target(
            "00000001", 3, audit=1, fin=100, need_fin=False)
        audit_only_few = self.target(
            "00000002", 3, audit=5, fin=0, need_fin=False)
        ordered = sorted([audit_only_few, audit_only_many_fin],
                         key=di._attempt_order_key)
        self.assertEqual(ordered[0]["corp_code"], "00000001")
        # 옛 초안 행(전체 5, 엔드포인트 0/0)은 미시도로
        # 둔갑하지 않고 전체 횟수를 대리값으로 쓴다.
        legacy = self.target("00000005", 3, audit=0, fin=0,
                             total=5)
        self.assertEqual(di._endpoint_attempt_count(legacy, "audit"),
                         5)
        self.assertEqual(di._endpoint_attempt_count(legacy, "fin"),
                         5)

    def test_starved_endpoint_selected_in_capped_cohort(self):
        # 상한이 걸리는 집단(60개, 하루 50개)에서도 입력
        # 마지막의 엔드포인트 굶은 대상이 먼저 선택·실행된다.
        due = [self.target(f"{i:08d}", 3, audit=23, fin=23,
                           total=23) for i in range(59)]
        due.append(self.target("00000059", 3, audit=0, fin=23,
                               total=23))
        selected, deferred = di.select_due_targets(due, TODAY)
        self.assertEqual(len(selected), 50)
        self.assertEqual(selected[0]["corp_code"], "00000059")
        self.assertNotIn("00000059",
                         [t["corp_code"] for t in deferred])

    def test_execution_order_tier_before_attempt_counts(self):
        # 클로드 M-2: 만료 임박(나이 90일, 약 20회 시도)이
        # 나이 3일 미시도 뒤로 밀리면 만료된다. 층 먼저,
        # 층 안에서 횟수 정렬이다.
        urgent = self.target("00000000", 90, audit=20, fin=20)
        young = self.target("00000001", 3, audit=0, fin=0)
        low_urgent = self.target("00000002", 90, audit=0, fin=0,
                                 low=True)
        low_young = self.target("00000003", 3, audit=0, fin=0,
                                low=True)
        selected, deferred = di.select_due_targets(
            [low_young, young, low_urgent, urgent], TODAY)
        self.assertEqual(deferred, [])
        self.assertEqual([t["corp_code"] for t in selected],
                         ["00000000", "00000001",
                          "00000002", "00000003"])
        # 같은 층 안에서는 덜 시도한 쪽이 먼저다.
        urgent_tried = self.target("00000004", 90, audit=20,
                                   fin=20)
        urgent_fresh = self.target("00000005", 91, audit=0,
                                   fin=0)
        selected, _ = di.select_due_targets(
            [urgent_tried, urgent_fresh], TODAY)
        self.assertEqual(selected[0]["corp_code"], "00000005")

    def both_missing_23_days(self, down_endpoint):
        """동일 접수일 4개 양쪽 결측, 앞 3개 한쪽 반복 장애·
        다른 쪽 013. 날짜를 진행시키며 예정일 23일 전부
        실행한다. 반환: (호출 기록, 전체 이력, 엔드포인트 이력)"""
        corps = [f"{i:08d}" for i in range(4)]
        filed = date(2027, 3, 10)
        year = 2026
        attempts, endpoint_attempts = {}, {}
        calls_by_day = []
        for age in di.RETRY_DUE_DAYS:
            conn = self.fixed_filing_conn(
                corps, filed, year, attempts=attempts,
                endpoint_attempts=endpoint_attempts)

            def fetch(ep, params):
                corp = params["corp_code"]
                endpoint = "audit" if ep.startswith("accnut") \
                    else "fin"
                if endpoint == down_endpoint and corp in corps[:3]:
                    raise RuntimeError(f"{endpoint} api down")
                return {"status": "013"}

            code, calls, _saved, _ = self.run_db_main(
                conn, fetch, today=filed + timedelta(days=age))
            self.assertEqual(code, 10)
            attempts = conn.attempts
            endpoint_attempts = conn.endpoint_attempts
            calls_by_day.append([
                ("audit" if ep.startswith("accnut") else "fin",
                 p["corp_code"]) for ep, p in calls
                if not ep.startswith("list")])
        return corps, filed, year, calls_by_day, attempts, \
            endpoint_attempts

    def test_both_missing_audit_down_23_days(self):
        # 공통 반례(감사의견 장애): 예전에는 전체 횟수가
        # 넷 다 23회 동률이라 4번째 감사의견 호출이 23일
        # 내내 0회였다. 이제 2일째부터 4번째가 먼저다.
        (corps, filed, year, calls_by_day, attempts,
         endpoint_attempts) = self.both_missing_23_days("audit")
        day1_audit = [c for ep, c in calls_by_day[0]
                      if ep == "audit"]
        self.assertEqual(day1_audit, corps[:3])
        for day in calls_by_day[1:]:
            audit_calls = [c for ep, c in day if ep == "audit"]
            self.assertEqual(audit_calls[0], corps[3])
        total_fourth = sum(
            1 for day in calls_by_day for ep, c in day
            if ep == "audit" and c == corps[3])
        self.assertEqual(total_fourth, 22)
        # 전체 횟수는 넷 다 23회로 같지만(가려짐의 원인),
        # 엔드포인트 횟수는 4번째 감사의견만 22회다.
        for corp in corps:
            key = (corp, year, f"{filed:%Y%m%d}{int(corp):06d}")
            self.assertEqual(attempts[key][0], 23, corp)
            self.assertEqual(attempts[key][1],
                             filed + timedelta(days=92), corp)
        key3 = (corps[3], year, f"{filed:%Y%m%d}000003")
        self.assertEqual(endpoint_attempts[key3], (22, 23))

    def test_both_missing_fin_down_23_days(self):
        # 공통 반례 반대 방향(재무 장애·감사의견 013).
        (corps, filed, year, calls_by_day, attempts,
         endpoint_attempts) = self.both_missing_23_days("fin")
        day1_fin = [c for ep, c in calls_by_day[0] if ep == "fin"]
        self.assertEqual(day1_fin, corps[:3])
        for day in calls_by_day[1:]:
            fin_calls = [c for ep, c in day if ep == "fin"]
            self.assertEqual(fin_calls[0], corps[3])
        total_fourth = sum(
            1 for day in calls_by_day for ep, c in day
            if ep == "fin" and c == corps[3])
        self.assertEqual(total_fourth, 22)
        for corp in corps:
            key = (corp, year, f"{filed:%Y%m%d}{int(corp):06d}")
            self.assertEqual(attempts[key][0], 23, corp)
        key3 = (corps[3], year, f"{filed:%Y%m%d}000003")
        self.assertEqual(endpoint_attempts[key3], (23, 22))

    def test_load_reads_endpoint_counts_into_target(self):
        # load가 엔드포인트 횟수를 읽어 대상에 붙여야 정렬이
        # 전체 횟수에 가려지지 않는다.
        conn = FakeConn(
            [disclosure(age=3)],
            attempts={("00843900", 2026, LATEST_RCEPT):
                      (23, TODAY)})
        conn.endpoint_attempts = {
            ("00843900", 2026, LATEST_RCEPT): (0, 23)}
        due, *_ = di.find_retry_targets(conn, TODAY, set(), True)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["attempt_count"], 23)
        self.assertEqual(due[0]["audit_attempt_count"], 0)
        self.assertEqual(due[0]["fin_attempt_count"], 23)
        load_sql = next(sql for sql, _ in conn.queries
                        if "FROM retry_attempts" in sql)
        self.assertIn("audit_attempt_count", load_sql)
        self.assertIn("fin_attempt_count", load_sql)

    def test_record_failure_recovered_no_unrecorded_alarm(self):
        # 챗지피티 L1: 기록 실패+복구 성공이 겹치면 미기록
        # 잔여 경보가 남지 않는다. 기록 실패 자체는
        # retry_attempt_record_failed partial로 남는다.
        conn, year, rcept = self.retry_conn(age=8)
        with mock.patch.object(
                di, "record_retry_attempt",
                side_effect=RuntimeError("record down")):
            code, _calls, saved, _ = self.run_db_main(
                conn, self.ok_fetch(year, rcept))
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed", saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])
        # 일부만 복구되면(재무 013) 결측이 남아 경보를
        # 유지한다.
        conn, year, rcept = self.retry_conn(age=8)

        def fetch(ep, params):
            if ep.startswith("accnut"):
                return {"status": "000", "list": [
                    {"bsns_year": "당기", "adt_opinion": "적정",
                     "adtor": "a", "rcept_no": rcept}]}
            return {"status": "013"}

        with mock.patch.object(
                di, "record_retry_attempt",
                side_effect=RuntimeError("record down")):
            code, _calls, saved, _ = self.run_db_main(conn, fetch)
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed", saved["error"])
        self.assertIn("retry_attempt_unrecorded_old", saved["error"])

    def test_022_alter_adds_endpoint_columns(self):
        # 클로드 L-2: 옛 초안 표가 있으면 CREATE TABLE IF
        # NOT EXISTS만으로 새 컬럼이 생기지 않는다.
        sql = (ROOT / "pending_migrations"
               / "022_retry_attempts.sql").read_text(
                   encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS "
                      "audit_attempt_count", sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS "
                      "fin_attempt_count", sql)


class V7RereviewTest(unittest.TestCase):
    """클로드·챗지피티 v7 재검수 지적 반영 회귀 테스트.

    챗지피티 H1(-max+시간 예산 완전 미시도 기아), 클로드
    L-1(층 끝 실패가 다음 층 차단), 클로드 L-2(옛 초안
    대리값 전이 왜곡), 챗지피티 L1(한쪽 기록 실패 시 잔여
    경보 생략)을 실제 호출 기준으로 검증한다. v6 양방향
    22회 테스트는 그대로 유지된다.
    """

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch
    fixed_filing_conn = MainRetryIntegrationTest.fixed_filing_conn

    def target(self, corp, age=3, audit=0, fin=0, need_audit=True,
               need_fin=True, total=None, legacy=0):
        return {"corp_code": corp, "year": 2026, "age_days": age,
                "stale_only": False, "low_priority": False,
                "need_audit": need_audit, "need_fin": need_fin,
                "attempt_count": (max(audit, fin)
                                  if total is None else total),
                "audit_attempt_count": audit,
                "fin_attempt_count": fin,
                "legacy_attempt_count": legacy,
                "last_attempt_on": TODAY}

    def stale_low_conn(self, tier1_corps, low_corps, filed, year,
                       attempts=None, endpoint_attempts=None,
                       legacy_attempts=None):
        """tier1 양쪽 결측 + 후순위 재무 stale-only 집단."""
        audits, fins = [], []
        for corp in low_corps:
            rcept = f"{filed:%Y%m%d}{int(corp):06d}"
            audits.append((corp, year, "clean", rcept))
            fins += full_fin(corp=corp, year=year,
                             rcept=f"20270101{int(corp):06d}")
        return self.fixed_filing_conn(
            list(tier1_corps) + list(low_corps), filed, year,
            attempts=attempts, endpoint_attempts=endpoint_attempts,
            audits=audits, fins=fins,
            legacy_attempts=legacy_attempts)

    def test_order_key_unattempted_and_internal_order(self):
        # H1: A(감사 10·재무 0)는 완전 미시도 B(0, 0)보다
        # 뒤다. 예전 -max 키에서는 A가 항상 먼저였다. 양쪽
        # 다 받은 C(1, 1)보다는 A가 먼저다(재무가 굶었다).
        a = self.target("00000000", audit=10, fin=0)
        b = self.target("00000001", audit=0, fin=0)
        c = self.target("00000002", audit=1, fin=1)
        ordered = sorted([a, c, b], key=di._attempt_order_key)
        self.assertEqual([t["corp_code"] for t in ordered],
                         ["00000001", "00000000", "00000002"])
        # 기업 내부에서는 덜 부른 엔드포인트를 먼저 부른다.
        self.assertEqual(di._retry_endpoint_order(a),
                         ["fin", "audit"])
        self.assertEqual(
            di._retry_endpoint_order(
                self.target("00000003", audit=0, fin=10)),
            ["audit", "fin"])
        self.assertEqual(di._retry_endpoint_order(b),
                         ["audit", "fin"])
        self.assertEqual(
            di._retry_endpoint_order(
                self.target("00000004", audit=5, fin=0,
                            need_audit=False)),
            ["fin"])

    def test_budget_starvation_repro_23_days(self):
        # 챗지피티 H1 재현: 양쪽 결측 2개, 예정일 23일, 예산
        # 600초에 진입 시점 경과 500초, A 감사 호출 121초
        # 실패, B는 1초 정상. 첫날 입력 A→B, 이후 B→A다.
        # 예전에는 A가 -max 키로 항상 먼저라 B 호출이 23일
        # 내내 0회였다. 이제 첫날만 A 감사로 예산이 소진되고
        # 2일째부터 B가 먼저, A는 재무부터 부른다.
        a_corp, b_corp = "00000000", "00000001"
        filed, year = date(2027, 3, 10), 2026
        attempts, endpoint_attempts, legacy_attempts = {}, {}, {}
        calls_by_day = []
        for day_index, age in enumerate(di.RETRY_DUE_DAYS):
            order = [a_corp, b_corp] if day_index == 0 \
                else [b_corp, a_corp]
            conn = self.fixed_filing_conn(
                order, filed, year, attempts=attempts,
                endpoint_attempts=endpoint_attempts,
                legacy_attempts=legacy_attempts)
            spent = {"seconds": 0.0, "started": False}

            def monotonic(spent=spent):
                if not spent["started"]:
                    spent["started"] = True
                    return 0.0
                return 500.0 + spent["seconds"]

            def fetch(ep, params, spent=spent):
                endpoint = "audit" if ep.startswith("accnut") \
                    else "fin"
                if endpoint == "audit" \
                        and params["corp_code"] == a_corp:
                    spent["seconds"] += 121.0
                    raise RuntimeError("audit slow down")
                spent["seconds"] += 1.0
                return {"status": "013"}

            code, calls, saved, _ = self.run_db_main(
                conn, fetch, today=filed + timedelta(days=age),
                monotonic=monotonic)
            self.assertEqual(code, 10)
            if day_index == 0:
                self.assertIn(
                    "retry_time_budget_exceeded_before_fin",
                    saved["error"])
            attempts = conn.attempts
            endpoint_attempts = conn.endpoint_attempts
            legacy_attempts = conn.legacy_attempts
            calls_by_day.append([
                ("audit" if ep.startswith("accnut") else "fin",
                 p["corp_code"]) for ep, p in calls
                if not ep.startswith("list")])
        self.assertEqual(calls_by_day[0], [("audit", a_corp)])
        for day in calls_by_day[1:]:
            self.assertEqual(day, [("audit", b_corp),
                                   ("fin", b_corp),
                                   ("fin", a_corp),
                                   ("audit", a_corp)])
        self.assertEqual(
            sum(1 for day in calls_by_day for ep, c in day
                if ep == "audit" and c == b_corp), 22)
        self.assertEqual(
            sum(1 for day in calls_by_day for ep, c in day
                if ep == "fin" and c == b_corp), 22)
        self.assertEqual(
            sum(1 for day in calls_by_day for ep, c in day
                if ep == "fin" and c == a_corp), 22)
        key_a = (a_corp, year, f"{filed:%Y%m%d}000000")
        key_b = (b_corp, year, f"{filed:%Y%m%d}000001")
        self.assertEqual(endpoint_attempts[key_a], (23, 22))
        self.assertEqual(endpoint_attempts[key_b], (22, 22))

    def test_tier_change_resets_retry_circuit_20_days(self):
        # 클로드 L-1 재현: 층1 3개 재무 매번 예외, 후순위
        # stale-only 2개. 예전에는 층1 끝에서 열린 재무
        # 차단기가 후순위를 막아 20일 내내 후순위 재무
        # 호출이 0회였다. 층이 바뀌면 재시도 카운터를
        # 초기화해 후순위가 매일 기회를 받는다.
        tier1 = [f"{i:08d}" for i in range(3)]
        low = ["00000010", "00000011"]
        filed, year = date(2027, 3, 10), 2026
        attempts, endpoint_attempts, legacy_attempts = {}, {}, {}
        low_fin_calls = {corp: 0 for corp in low}
        for age in di.RETRY_DUE_DAYS[:20]:
            conn = self.stale_low_conn(
                tier1, low, filed, year, attempts=attempts,
                endpoint_attempts=endpoint_attempts,
                legacy_attempts=legacy_attempts)

            def fetch(ep, params):
                if not ep.startswith("accnut") \
                        and params["corp_code"] in tier1:
                    raise RuntimeError("fin api down")
                return {"status": "013"}

            code, calls, saved, _ = self.run_db_main(
                conn, fetch, today=filed + timedelta(days=age))
            self.assertEqual(code, 10)
            self.assertNotIn("retry_skipped_circuit_open",
                             saved["error"])
            attempts = conn.attempts
            endpoint_attempts = conn.endpoint_attempts
            legacy_attempts = conn.legacy_attempts
            for ep, p in calls:
                if ep == "fnlttSinglAcnt.json" \
                        and p["corp_code"] in low:
                    low_fin_calls[p["corp_code"]] += 1
        self.assertEqual(low_fin_calls,
                         {"00000010": 20, "00000011": 20})

    def test_circuit_skipped_list_and_both_open_same_tier(self):
        filed, year = date(2027, 3, 10), 2026
        tier1 = [f"{i:08d}" for i in range(4)]
        low = ["00000010"]
        # 한쪽(재무)만 열리면 건너뛴 기업 목록이 partial에
        # 남고, 후순위는 초기화 뒤 호출된다.
        conn = self.stale_low_conn(tier1, low, filed, year)

        def fin_down(ep, params):
            if not ep.startswith("accnut") \
                    and params["corp_code"] in tier1:
                raise RuntimeError("fin api down")
            return {"status": "013"}

        code, calls, saved, _ = self.run_db_main(
            conn, fin_down, today=filed + timedelta(days=3))
        self.assertEqual(code, 10)
        fin_corps = [p["corp_code"] for ep, p in calls
                     if ep == "fnlttSinglAcnt.json"]
        self.assertEqual(fin_corps, tier1[:3] + low)
        entries = [e for e in json.loads(saved["error"])
                   if e and e[0] == "retry_skipped_circuit_open"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1], 1)
        self.assertEqual(entries[0][3],
                         [["00000003", year, "fin"]])
        # 기업 목록은 4000자 절단에서도 살아남는다.
        crowded = [[f"{i:08d}", year, "fin_fetch", "x" * 200]
                   for i in range(50)] + [entries[0]]
        parsed = json.loads(di.truncate_failed_json(crowded))
        self.assertIn(entries[0], parsed)
        # 두 엔드포인트 모두 열리면 같은 층 남은 대상은
        # 전체 중단하고(조건 유지), 다음 층은 초기화 뒤
        # 호출된다. 창 안 차단기는 별도 카운터라 건드리지
        # 않는다.
        conn = self.stale_low_conn(tier1, low, filed, year)

        def both_down(ep, params):
            if params["corp_code"] in tier1:
                raise RuntimeError("api down")
            return {"status": "013"}

        code, calls, saved, _ = self.run_db_main(
            conn, both_down, today=filed + timedelta(days=3))
        self.assertEqual(code, 10)
        audit_corps = [p["corp_code"] for ep, p in calls
                       if ep.startswith("accnut")]
        fin_corps = [p["corp_code"] for ep, p in calls
                     if ep == "fnlttSinglAcnt.json"]
        self.assertEqual(audit_corps, tier1[:3])
        self.assertEqual(fin_corps, tier1[:3] + low)
        entries = [e for e in json.loads(saved["error"])
                   if e and e[0] == "retry_circuit_open"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1], 1)
        self.assertEqual(entries[0][2], [["00000003", year]])

    def test_legacy_proxy_preserved_after_first_record(self):
        # 클로드 L-2: 전체 10·엔드포인트 0/0에 재무 기록이
        # 붙어도 감사가 미시도(0)로 둔갑하지 않는다.
        legacy = self.target("00000000", audit=0, fin=0,
                             total=10)
        self.assertEqual(
            di._endpoint_attempt_count(legacy, "audit"), 10)
        self.assertEqual(
            di._endpoint_attempt_count(legacy, "fin"), 10)
        transitioned = self.target("00000000", audit=0, fin=1,
                                   total=11, legacy=10)
        self.assertEqual(
            di._endpoint_attempt_count(transitioned, "audit"), 10)
        self.assertEqual(
            di._endpoint_attempt_count(transitioned, "fin"), 11)
        # 기록 SQL 전이: 첫 실제 기록 시점에 대리값이
        # legacy_attempt_count로 확정돼 조회에 구분돼 나온다.
        conn = FakeConn(
            attempts={("00000000", 2026, "20270310000000"):
                      (10, TODAY - timedelta(days=1))})
        target = {"corp_code": "00000000", "year": 2026,
                  "row": {"rcept_no": "20270310000000"}}
        di.record_retry_attempt(conn, target, TODAY, "fin")
        key = ("00000000", 2026, "20270310000000")
        self.assertEqual(conn.legacy_attempts[key], 10)
        self.assertEqual(conn.endpoint_attempts[key], (0, 1))
        record_sql = conn.queries[-1][0]
        self.assertIn("legacy_attempt_count", record_sql)
        state, attempts = di.load_retry_attempts(
            conn, ["00000000"], [2026])
        self.assertEqual(state, "ok")
        self.assertEqual(attempts[key][4], 10)
        load_sql = next(sql for sql, _ in conn.queries
                        if "FROM retry_attempts" in sql)
        self.assertIn("legacy_attempt_count", load_sql)
        # 022 초안: 컬럼 추가와 조건부 백필이 있다.
        sql = (ROOT / "pending_migrations"
               / "022_retry_attempts.sql").read_text(
                   encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS "
                      "legacy_attempt_count", sql)
        self.assertIn("UPDATE retry_attempts", sql)
        self.assertIn("SET legacy_attempt_count = attempt_count",
                      sql)

    def test_record_failure_one_side_residual_alarm(self):
        # 챗지피티 L1: 한쪽 기록만 실패하고 그쪽이 미복구면
        # 다른 쪽 기록 성공·복구가 있어도 잔여 경보가 남는다.
        original = di.record_retry_attempt

        def fail_audit_record(conn, target, today, endpoint=None):
            if endpoint == "audit":
                raise RuntimeError("record down")
            return original(conn, target, today, endpoint)

        conn, year, rcept = self.retry_conn(age=8)

        def audit_missing_fin_ok(ep, params):
            if ep.startswith("accnut"):
                return {"status": "013"}
            return self.ok_fetch(year, rcept)(ep, params)

        with mock.patch.object(di, "record_retry_attempt",
                               fail_audit_record):
            code, _calls, saved, _ = self.run_db_main(
                conn, audit_missing_fin_ok)
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed", saved["error"])
        self.assertIn("retry_attempt_unrecorded_old", saved["error"])
        # 기록 실패한 쪽이 복구되고 남은 쪽이 기록됐으면
        # 경보를 남기지 않는다(과잉 경보 방지).
        conn, year, rcept = self.retry_conn(age=8)

        def audit_ok_fin_missing(ep, params):
            if ep.startswith("accnut"):
                return self.ok_fetch(year, rcept)(ep, params)
            return {"status": "013"}

        with mock.patch.object(di, "record_retry_attempt",
                               fail_audit_record):
            code, _calls, saved, _ = self.run_db_main(
                conn, audit_ok_fin_missing)
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed", saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])


class V8RereviewTest(unittest.TestCase):
    """챗지피티 v8 재검수 낮음 2건 반영 회귀 테스트.

    L1(이전 실행 한쪽 기록 존재 시 다음 실행 미기록 잔여
    경보 생략)과 L2(legacy 대리값 상한 설명의 하루 1회
    전제)를 검증한다. 클로드 v8은 통과(높음 0·중간 0·
    낮음 0)였고, 챗지피티 M1(advisory lock)은 단일 실행
    전제 유지로 코드 변경이 없다.
    """

    run_db_main = MainRetryIntegrationTest.run_db_main
    retry_conn = MainRetryIntegrationTest.retry_conn
    ok_fetch = MainRetryIntegrationTest.ok_fetch

    def seed_attempts(self, conn, year, rcept, total, endpoints,
                      legacy=0):
        key = ("00843900", year, rcept)
        conn.attempts[key] = (
            total, di.kst_today() - timedelta(days=1))
        conn.endpoint_attempts[key] = endpoints
        if legacy:
            conn.legacy_attempts[key] = legacy
        return key

    def fail_record_for(self, failing):
        original = di.record_retry_attempt

        def record(conn, target, today, endpoint=None):
            if endpoint == failing:
                raise RuntimeError("record down")
            return original(conn, target, today, endpoint)

        return record

    def test_unrecorded_old_previous_one_side_recorded(self):
        # 챗지피티 v8 L1 재현: 나이 8일, 이전 전체 1·한쪽 0·
        # 다른 쪽 1, 이번 실행에서 0인 쪽 기록 실패·013,
        # 다른 쪽 기록 성공·013이면 0인 쪽이 그대로 남아
        # unrecorded_old 경보가 있어야 한다. 예전에는 전체
        # 횟수만 봐서 후보에서 빠져 경보가 생략됐다.
        for zero_side, endpoints in (("audit", (0, 1)),
                                     ("fin", (1, 0))):
            with self.subTest(zero_side=zero_side):
                conn, year, rcept = self.retry_conn(age=8)
                key = self.seed_attempts(
                    conn, year, rcept, total=1,
                    endpoints=endpoints)
                with mock.patch.object(
                        di, "record_retry_attempt",
                        self.fail_record_for(zero_side)):
                    code, _calls, saved, _ = self.run_db_main(
                        conn, lambda ep, params: {"status": "013"})
                self.assertEqual(code, 10)
                self.assertIn("retry_attempt_record_failed",
                              saved["error"])
                self.assertIn("retry_attempt_unrecorded_old",
                              saved["error"])
                expected = (0, 2) if zero_side == "audit" \
                    else (2, 0)
                self.assertEqual(conn.endpoint_attempts[key],
                                 expected)

    def test_unrecorded_old_no_over_alarm(self):
        # 과잉 경보 방지 1: 실행 전 0이던 쪽이 이번 실행에서
        # 기록됐고, 기록 실패는 실행 전부터 기록이 있던
        # 쪽이면 미기록 잔여가 아니다.
        conn, year, rcept = self.retry_conn(age=8)
        self.seed_attempts(conn, year, rcept, total=1,
                           endpoints=(1, 0))
        with mock.patch.object(
                di, "record_retry_attempt",
                self.fail_record_for("audit")):
            code, _calls, saved, _ = self.run_db_main(
                conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed",
                      saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])
        # 과잉 경보 방지 2: 양쪽 다 실행 전 기록이 있으면
        # 한쪽 기록이 실패해도 후보 자체가 아니다.
        conn, year, rcept = self.retry_conn(age=8)
        self.seed_attempts(conn, year, rcept, total=1,
                           endpoints=(1, 1))
        with mock.patch.object(
                di, "record_retry_attempt",
                self.fail_record_for("audit")):
            code, _calls, saved, _ = self.run_db_main(
                conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_record_failed",
                      saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])
        # 과잉 경보 방지 3: 필요 없는 엔드포인트의 0은 후보
        # 사유가 아니다. 감사의견이 이미 최신 clean이라
        # 재무만 필요하고 재무는 실행 전 기록이 있다.
        conn, year, rcept = self.retry_conn(age=8)
        conn.audits = [("00843900", year, "clean", rcept)]
        self.seed_attempts(conn, year, rcept, total=1,
                           endpoints=(0, 1))
        with mock.patch.object(
                di, "record_retry_attempt",
                self.fail_record_for("fin")):
            code, calls, saved, _ = self.run_db_main(
                conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertEqual(
            [ep for ep, _ in calls if ep.startswith("accnut")],
            [])
        self.assertIn("retry_attempt_record_failed",
                      saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])
        # 과잉 경보 방지 4: legacy 대리값이 있으면 유효
        # 횟수가 양쪽 다 0보다 커서 후보가 아니다.
        conn, year, rcept = self.retry_conn(age=8)
        self.seed_attempts(conn, year, rcept, total=11,
                           endpoints=(0, 1), legacy=10)
        with mock.patch.object(
                di, "record_retry_attempt",
                self.fail_record_for("audit")):
            code, _calls, saved, _ = self.run_db_main(
                conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])

    def test_unrecorded_old_waiting_one_side_expired_excluded(self):
        # 대기 중(나이 11일, 예정 구간 밖)이라도 필요한 쪽
        # 유효 횟수가 0이면 후보이고, 만료는 기존대로
        # 경보에서 제외한다.
        conn, year, rcept = self.retry_conn(age=11)
        self.seed_attempts(conn, year, rcept, total=1,
                           endpoints=(0, 1))
        code, _calls, saved, _ = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_attempt_unrecorded_old",
                      saved["error"])
        conn, year, rcept = self.retry_conn(age=100)
        self.seed_attempts(conn, year, rcept, total=1,
                           endpoints=(0, 1))
        code, _calls, saved, _ = self.run_db_main(
            conn, lambda ep, params: {"status": "013"})
        self.assertEqual(code, 10)
        self.assertIn("retry_expired", saved["error"])
        self.assertNotIn("retry_attempt_unrecorded_old",
                         saved["error"])

    def test_unrecorded_needed_endpoints_and_legacy_wording(self):
        # 후보 헬퍼: 필요한 쪽만, 유효 횟수 0인 쪽만 고른다.
        base = {"need_audit": True, "need_fin": True,
                "attempt_count": 1, "audit_attempt_count": 0,
                "fin_attempt_count": 1,
                "legacy_attempt_count": 0}
        self.assertEqual(
            di._unrecorded_needed_endpoints(base), ("audit",))
        self.assertEqual(
            di._unrecorded_needed_endpoints(
                {**base, "need_audit": False}), ())
        self.assertEqual(
            di._unrecorded_needed_endpoints(
                {**base, "legacy_attempt_count": 10}), ())
        # L2 문서 정정: legacy 상한 설명이 하루 1회 전제
        # 조건부로 적혀 있고 무조건 상한으로 읽히지 않는다.
        self.assertIn("하루에 엔드포인트당 최대 1회만",
                      di._endpoint_attempt_count.__doc__)
        self.assertIn("같은 날 중복 호출",
                      " ".join(di._endpoint_attempt_count.__doc__.split()))
        sql = (ROOT / "pending_migrations"
               / "022_retry_attempts.sql").read_text(
                   encoding="utf-8")
        self.assertIn("하루 엔드포인트당 최대 1회 호출 전제",
                      sql)
        self.assertNotIn("대리값은 실제 옛 횟수의 상한이라",
                         sql)


if __name__ == "__main__":
    unittest.main()
