"""guardrail/risk_budget 경계 감사 테스트 (2027-01-02).

기존 문제: 감사의견 표기 변형·NaN 자본 지표·깨진 스냅샷 날짜가
safe를 통과시켰고, 깨진 행 하나가 decide/allocate 전체를
크래시시켜 다른 종목 판정까지 죽였으며, 중복 종목이 상한을 두 번
받고 음수 상수가 음수 비중을 만들었다. 탐침 기록은
hidden_files/guardrail_risk_budget_boundary_20270102/probe.py.
"""
import os
import sys
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import guardrail  # noqa: E402
from candidates import normalize_row  # noqa: E402
from guardrail import decide  # noqa: E402
from risk_budget import (allocate, base_risk_units,  # noqa: E402
                         conviction_multiplier, normalize_warning)
from shadow import initial_state, run_shadow  # noqa: E402

TODAY = date(2027, 1, 4)
NAN, INF = float("nan"), float("inf")


def row(**kw):
    base = {"band": "safe", "z2": 3.0, "impairment_pct": 0.0,
            "equity": 100.0, "bsns_year": 2025,
            "snapshot_date": "2027-01-04",
            "audit_opinion_class": "unqualified",
            "companies": {"corp_name": "테스트", "stock_code": "000001"}}
    base.update(kw)
    return base


def one(r, code="000001"):
    out = decide([code], {code: r}, today=TODAY)
    return (out["pass"] + out["block"])[0]


class AuditClassVariantTest(unittest.TestCase):
    def test_case_and_space_variants_block(self):
        for v in ("Disclaimer", " disclaimer ", "ADVERSE", "adverse "):
            item = one(row(audit_opinion_class=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"],
                             "critical_audit_opinion", v)


class BrokenNumericTest(unittest.TestCase):
    def test_nan_and_unreadable_block_safe(self):
        for field, v in [("impairment_pct", NAN), ("impairment_pct", "abc"),
                         ("impairment_pct", True), ("impairment_pct", []),
                         ("impairment_pct", -INF), ("equity", NAN),
                         ("equity", "abc"), ("equity", False),
                         ("equity", INF), ("equity", {})]:
            item = one(row(**{field: v}))
            self.assertEqual(item["decision"], "BLOCK", (field, v))
            self.assertEqual(item["reason_code"], "unknown", (field, v))

    def test_numeric_strings_still_read(self):
        self.assertEqual(one(row(impairment_pct="80"))["reason_code"],
                         "critical_impairment")
        self.assertEqual(one(row(equity="-5"))["reason_code"],
                         "critical_negative_equity")
        self.assertEqual(one(row(impairment_pct="10"))["decision"], "PASS")

    def test_missing_numeric_still_passes(self):
        item = one(row(impairment_pct=None, equity=None))
        self.assertEqual(item["decision"], "PASS")


class SnapshotDateTest(unittest.TestCase):
    def test_broken_and_future_block(self):
        for v in ("garbage", "2027-13-01", "2027-01-05", "2099-01-01",
                  20270104, ["2027-01-04"]):
            item = one(row(snapshot_date=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"], "snapshot_invalid", v)

    def test_missing_date_keeps_existing_contract(self):
        # 날짜 없는 행 통과는 기존 테스트가 고정한 계약이라 유지한다.
        r = row()
        del r["snapshot_date"]
        self.assertEqual(one(r)["decision"], "PASS")


class RowIsolationTest(unittest.TestCase):
    def test_broken_row_does_not_kill_others(self):
        out = decide(["000001", "000002"],
                     {"000001": "safe", "000002": row()}, today=TODAY)
        self.assertEqual([p["stock_code"] for p in out["pass"]], ["000002"])
        self.assertEqual(out["block"][0]["reason_code"], "unknown")

    def test_broken_companies_only_loses_name(self):
        for companies in ("x", ["x"], None):
            item = one(row(companies=companies))
            self.assertEqual(item["decision"], "PASS", companies)
            self.assertIsNone(item["corp_name"])

    def test_scores_not_dict_blocks_all_as_no_score(self):
        out = decide(["000001"], [], today=TODAY)
        self.assertEqual(out["block"][0]["reason_code"], "no_score")

    def test_duplicate_code_decided_once(self):
        out = decide(["000001", "000001"], {"000001": row()}, today=TODAY)
        self.assertEqual(len(out["pass"]), 1)

    def test_string_codes_is_single_code(self):
        out = decide("000001", {"000001": row()}, today=TODAY)
        self.assertEqual([p["stock_code"] for p in out["pass"]], ["000001"])


class BandVariantTest(unittest.TestCase):
    def test_pass_variants_not_promoted(self):
        for v in ("SAFE", " safe", "grey "):
            item = one(row(band=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"], "unknown", v)

    def test_block_variants_read_as_block(self):
        self.assertEqual(one(row(band="CRITICAL"))["reason_code"],
                         "critical_score")
        self.assertEqual(one(row(band="Distress"))["reason_code"],
                         "distress_score")


class FetchScoresBoundaryTest(unittest.TestCase):
    def _fetch(self, codes, rows, latest=None):
        calls = []

        def fake_get(path, base_url, key):
            calls.append(path)
            if "snapshot_date&order" in path:
                return ([{"snapshot_date": "2027-01-04"}]
                        if latest is None else latest)
            return rows

        with mock.patch.dict(os.environ, {"SUPABASE_ANON_KEY": "test-key"}), \
                mock.patch.object(guardrail, "_get", fake_get):
            return calls, guardrail.fetch_scores(codes)

    def test_empty_and_injection_codes_never_query(self):
        for codes in ([], ['000001","000002'],
                      ["000001)&snapshot_date=eq.2020-01-01"], [None, 1]):
            calls, out = self._fetch(codes, [row()])
            self.assertEqual(calls, [], codes)
            self.assertEqual(out, {}, codes)

    def test_rows_not_list_raises_runtime(self):
        with self.assertRaises(RuntimeError):
            self._fetch(["000001"], {"code": "42P01"})

    def test_broken_entries_isolated(self):
        calls, out = self._fetch(
            ["000001", "000002"],
            ["junk", row(), {"band": "safe"},
             row(companies={"corp_name": "B", "stock_code": "000002"}),
             row(companies={"corp_name": "C", "stock_code": "999999"})])
        self.assertEqual(sorted(out), ["000001", "000002"])

    def test_duplicate_rows_worse_wins(self):
        for rows in ([row(band="critical"), row(band="safe")],
                     [row(band="safe"), row(band="critical")]):
            _, out = self._fetch(["000001"], rows)
            self.assertEqual(out["000001"]["band"], "critical")
        _, out = self._fetch(
            ["000001"], [row(), row(audit_opinion_class="Disclaimer")])
        self.assertEqual(out["000001"]["audit_opinion_class"], "Disclaimer")

    def test_latest_shape_validated(self):
        for latest in ({"x": 1}, [{"foo": 1}],
                       [{"snapshot_date": "not-a-date"}]):
            with self.assertRaises(RuntimeError, msg=repr(latest)):
                self._fetch(["000001"], [row()], latest=latest)

    def test_latest_date_normalized_in_query(self):
        calls, _ = self._fetch(["000001"], [row()],
                               latest=[{"snapshot_date": "2027-01-04&x=1"}])
        self.assertIn("snapshot_date=eq.2027-01-04&", calls[1])
        self.assertNotIn("x=1", calls[1])

    def test_large_code_list_chunked(self):
        calls, _ = self._fetch([f"{i:06d}" for i in range(1500)], [row()])
        # 최신 날짜 1회 + 200개씩 8청크
        self.assertEqual(len(calls), 9)


class AllocateConstantTest(unittest.TestCase):
    item = {"stock_code": "A", "band": "safe", "z2": 8.0}

    def test_negative_constants_rejected(self):
        for kw in ({"total_budget": -100}, {"cap_pct": -5},
                   {"risk_cap": -5}, {"base_pct": -5},
                   {"cap_pct": "5"}, {"cap_pct": True},
                   {"cap_pct": NAN}, {"cap_pct": INF}):
            with self.assertRaises(ValueError, msg=str(kw)):
                allocate([dict(self.item)], **kw)

    def test_zero_constants_give_zero_weight(self):
        for kw in ({"total_budget": 0}, {"cap_pct": 0},
                   {"risk_cap": 0}, {"base_pct": 0}):
            out = allocate([dict(self.item)], **kw)
            self.assertEqual(out[0]["weight_pct"], 0.0, kw)


class AllocateIsolationTest(unittest.TestCase):
    def test_invalid_band_isolated_not_crash(self):
        out = allocate([{"stock_code": "A", "band": "SAFE", "z2": 8.0},
                        {"stock_code": "B", "band": "safe", "z2": 8.0}])
        self.assertEqual([a["weight_pct"] for a in out], [0.0, 5.0])
        self.assertIn("allocate_blocked_reason", out[0])

    def test_non_dict_item_isolated(self):
        out = allocate(["junk", {"stock_code": "A", "band": "safe",
                                 "z2": 8.0}])
        self.assertEqual([a["weight_pct"] for a in out], [0.0, 5.0])

    def test_duplicate_gets_cap_once_and_merges_warning(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0},
                        {"stock_code": "A", "band": "safe", "z2": 8.0,
                         "llm_warning": 2}])
        self.assertEqual(out[0]["weight_pct"], 1.67)
        self.assertEqual(out[0]["llm_warning"], 2)
        self.assertEqual(out[1]["weight_pct"], 0.0)
        self.assertTrue(out[0]["duplicate_merged"])

    def test_duplicate_grey_and_low_quality_merge(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "quality_score": 100},
                        {"stock_code": "A", "band": "grey", "z2": 8.0,
                         "quality_score": 0}])
        self.assertEqual(out[0]["band"], "grey")
        self.assertEqual(out[0]["weight_pct"], 0.0)


class WarningAndScoreBoundaryTest(unittest.TestCase):
    def test_huge_int_warning_clamps_to_strong(self):
        self.assertEqual(normalize_warning(10 ** 400), 2)
        self.assertEqual(normalize_warning(-10 ** 400), 0)

    def test_documented_warning_contract_unchanged(self):
        # True/"high" -> 0은 기존 테스트가 고정한 설계라 유지한다.
        self.assertEqual(normalize_warning(True), 0)
        self.assertEqual(normalize_warning("high"), 0)

    def test_z2_bool_is_missing(self):
        for v in (True, False):
            self.assertEqual(
                base_risk_units({"band": "safe", "z2": v}), 2.0)

    def test_huge_int_scores_do_not_crash(self):
        self.assertEqual(base_risk_units({"band": "safe", "z2": 10 ** 400}),
                         2.0)
        self.assertEqual(conviction_multiplier(
            {"band": "safe", "quality_score": 10 ** 400}), 4.0)
        self.assertEqual(conviction_multiplier(
            {"band": "safe", "quality_score": -10 ** 400}), 0.0)

    def test_quality_bool_only_reduces(self):
        # bool 품질은 배수가 1 이하라 키우는 방향이 아니다(유지).
        self.assertLessEqual(conviction_multiplier(
            {"band": "safe", "quality_score": True}), 1.0)


class RoundingCapTest(unittest.TestCase):
    def test_rounded_weight_never_exceeds_cap_pct(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0}],
                       cap_pct=4.996, risk_cap=100)
        self.assertLessEqual(out[0]["weight_pct"], 4.996)
        self.assertLessEqual(out[0]["desired_weight_pct"], 4.996)


class SecondReviewGuardrailTest(unittest.TestCase):
    """클로드·챗지피티 2차 검수 지적 반영 (2027-01-02)."""

    def test_decide_default_today_is_kst(self):
        # 실행 환경이 UTC여도 한국 날짜로 신선도를 판정한다.
        self.assertEqual(guardrail.KST.utcoffset(None).total_seconds(),
                         9 * 3600)
        with mock.patch.object(guardrail, "kst_today",
                               return_value=TODAY) as mocked:
            out = decide(["000001"], {"000001": row()})
        mocked.assert_called_once_with()
        self.assertEqual(out["pass"][0]["snapshot_age_days"], 0)

    def test_audit_korean_and_broken_format_block(self):
        for v in ("의견거절", "부적정", " 의견거절 "):
            item = one(row(audit_opinion_class=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"],
                             "critical_audit_opinion", v)
        for v in (["disclaimer"], {"x": 1}, 123, True):
            item = one(row(audit_opinion_class=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"], "unknown", v)
        # None/결측·빈 문자열은 기존 계약 유지.
        for v in (None, ""):
            self.assertEqual(
                one(row(audit_opinion_class=v))["decision"], "PASS", v)

    def test_snapshot_full_format_validated(self):
        for v in ("2027-01-04xyz", "2027-01-04T99:99:99",
                  "2027-01-04&x=1"):
            item = one(row(snapshot_date=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"],
                             "snapshot_invalid", v)
        # ISO datetime 접미사는 허용한다.
        for v in ("2027-01-04T00:00:00", "2027-01-04T00:00:00+09:00",
                  "2027-01-04 00:00:00Z"):
            self.assertEqual(one(row(snapshot_date=v))["decision"],
                             "PASS", v)

    def test_row_severity_matches_decide(self):
        sev = guardrail._row_severity
        # NaN/깨진 숫자 safe는 정상 grey를 이긴다(차단 행 우선).
        self.assertGreater(sev(row(impairment_pct=NAN), TODAY),
                           sev(row(band="grey"), TODAY))
        self.assertGreater(sev(row(equity=NAN), TODAY),
                           sev(row(band="grey"), TODAY))
        self.assertGreater(sev(row(impairment_pct="abc"), TODAY),
                           sev(row(band="grey"), TODAY))
        # 명시적 critical 근거는 unknown 표지에 밀리지 않는다.
        self.assertGreater(
            sev(row(band="unknown", audit_opinion_class="의견거절"),
                TODAY),
            sev(row(band="unknown"), TODAY))
        self.assertGreater(
            sev(row(band="stale", impairment_pct=80), TODAY),
            sev(row(band="distress"), TODAY))
        # 통과 변형은 unknown으로 본다.
        self.assertGreater(sev(row(band="Grey"), TODAY),
                           sev(row(band="grey"), TODAY))
        # 오래되거나 깨진 날짜 safe는 정상 grey를 이긴다.
        self.assertGreater(
            sev(row(snapshot_date="2026-12-20"), TODAY),
            sev(row(band="grey"), TODAY))
        self.assertGreater(
            sev(row(snapshot_date="garbage"), TODAY),
            sev(row(band="grey"), TODAY))
        self.assertGreater(
            sev(row(snapshot_date="2027-02-01"), TODAY),
            sev(row(band="grey"), TODAY))

    def test_fetch_duplicate_broken_safe_wins_over_grey(self):
        # fetch_scores 중복 병합에서도 깨진 safe가 정상 grey를
        # 이겨 decide에서 차단으로 이어진다.
        fetch = FetchScoresBoundaryTest()
        _, out = fetch._fetch(
            ["000001"],
            [row(band="grey"), row(impairment_pct=NAN)])
        self.assertEqual(out["000001"]["band"], "safe")
        item = one(out["000001"])
        self.assertEqual(item["decision"], "BLOCK")


class SecondReviewAllocateTest(unittest.TestCase):
    def test_block_decision_isolated_and_poisons_same_code(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "decision": "BLOCK"}])
        self.assertEqual(out[0]["weight_pct"], 0.0)
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0},
                        {"stock_code": "A", "band": "safe", "z2": 8.0,
                         "decision": "BLOCK"}])
        self.assertEqual([a["weight_pct"] for a in out], [0.0, 0.0])

    def test_non_orderable_same_code_poisons_safe_grey(self):
        for bad in ("critical", "Distress", " STALE ", "unknown",
                    "Unknown", None, ["critical"]):
            for items in (
                    [{"stock_code": "A", "band": bad, "z2": 8.0},
                     {"stock_code": "A", "band": "safe", "z2": 8.0}],
                    [{"stock_code": "A", "band": "grey", "z2": 8.0},
                     {"stock_code": "A", "band": bad, "z2": 8.0}]):
                out = allocate(items)
                self.assertEqual([a["weight_pct"] for a in out],
                                 [0.0, 0.0], (bad, items))
                # 하류 stock_code dict(나중 항목 승리)에서도 0이다.
                by_code = {a["stock_code"]: a for a in out}
                self.assertEqual(by_code["A"]["weight_pct"], 0.0)

    def test_grey_variant_duplicate_merges_not_escapes(self):
        for items in (
                [{"stock_code": "A", "band": "safe", "z2": 8.0,
                  "quality_score": 100},
                 {"stock_code": "A", "band": "Grey", "z2": 8.0}],
                [{"stock_code": "A", "band": "Grey", "z2": 8.0},
                 {"stock_code": "A", "band": "safe", "z2": 8.0,
                  "quality_score": 100}]):
            out = allocate(items)
            weights = sorted(a["weight_pct"] for a in out)
            self.assertEqual(weights, [0.0, 2.5], items)
            carrier = [a for a in out if a["weight_pct"] > 0][0]
            self.assertEqual(carrier["band"], "grey")
            self.assertTrue(carrier["duplicate_merged"])

    def test_single_grey_variant_not_promoted(self):
        out = allocate([{"stock_code": "A", "band": "Grey", "z2": 8.0}])
        self.assertEqual(out[0]["weight_pct"], 0.0)

    def test_duplicate_z2_conservative_by_merged_risk(self):
        # 낮은 Z″ 중복이 carrier 위험량을 키운다.
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0},
                        {"stock_code": "A", "band": "safe", "z2": -2.0}])
        self.assertEqual(out[0]["z2"], -2.0)
        self.assertEqual(out[0]["base_risk_units"], 3.3)
        # 결측 가산: 결측 중복이 높은 Z″ carrier를 이긴다.
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0},
                        {"stock_code": "A", "band": "safe"}])
        self.assertIsNone(out[0]["z2"])
        self.assertEqual(out[0]["base_risk_units"], 2.0)
        # 단순 min이 아님: 병합 grey 기준 결측(3.0)보다 낮은
        # Z″ grey(3.3)가 크면 낮은 Z″ 쪽을 유지한다.
        out = allocate([{"stock_code": "A", "band": "safe"},
                        {"stock_code": "A", "band": "grey", "z2": 0.0}])
        self.assertEqual(out[0]["band"], "grey")
        self.assertEqual(out[0]["z2"], 0.0)
        self.assertEqual(out[0]["base_risk_units"], 3.3)
        # 반대로 결측이 더 크면 결측을 유지한다.
        out = allocate([{"stock_code": "A", "band": "grey", "z2": 8.0},
                        {"stock_code": "A", "band": "safe"}])
        self.assertIsNone(out[0]["z2"])
        self.assertEqual(out[0]["base_risk_units"], 3.0)

    def test_unhashable_band_isolated_not_crash(self):
        out = allocate([{"stock_code": "A", "band": ["safe"], "z2": 8.0},
                        {"stock_code": "B", "band": "safe", "z2": 8.0}])
        self.assertEqual([a["weight_pct"] for a in out], [0.0, 5.0])
        with self.assertRaises(ValueError):
            base_risk_units({"band": ["safe"], "z2": 8.0})

    def test_merged_quality_separate_from_original_record(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "quality_score": 100},
                        {"stock_code": "A", "band": "safe", "z2": 8.0,
                         "quality_score": 0}])
        self.assertEqual(out[0]["quality_score"], 100)
        self.assertEqual(out[0]["effective_quality_score"], 0.0)
        self.assertEqual(out[0]["weight_pct"], 0.0)


class ThirdReviewAllocateTest(unittest.TestCase):
    """클로드·챗지피티 v2 재검수 후속 지적 반영 (2027-01-02 3차)."""

    def test_stale_derived_fields_stripped_on_input(self):
        # 옛 병합 유효값 100이 현재 품질 0의 감액을 지우면 안 된다.
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "quality_score": 0,
                         "effective_quality_score": 100,
                         "effective_z2": 8.0, "duplicate_merged": True,
                         "allocate_blocked_reason": "옛 사유",
                         "weight_pct": 5.0, "conviction_multiplier": 4.0}])
        self.assertEqual(out[0]["weight_pct"], 0.0)
        self.assertEqual(out[0]["conviction_multiplier"], 0.0)
        self.assertNotIn("effective_quality_score", out[0])
        self.assertNotIn("effective_z2", out[0])
        self.assertNotIn("duplicate_merged", out[0])
        self.assertNotIn("allocate_blocked_reason", out[0])
        # allocate 출력을 재사용해도 옛 유효값이 남지 않는다:
        # 병합으로 유효 품질 0이 된 출력을 단독으로 다시 넣으면
        # 현재 quality_score(100) 기준으로 다시 계산한다.
        merged = allocate(
            [{"stock_code": "A", "band": "safe", "z2": 8.0,
              "quality_score": 100},
             {"stock_code": "A", "band": "safe", "z2": 8.0,
              "quality_score": 0}])
        self.assertEqual(merged[0]["effective_quality_score"], 0.0)
        reused = allocate([dict(merged[0])])
        self.assertEqual(reused[0]["weight_pct"], 5.0)
        self.assertNotIn("effective_quality_score", reused[0])
        # 격리 항목에서도 옛 파생 필드는 새 사유로 교체된다.
        blocked = allocate([{"stock_code": "A", "band": "critical",
                             "z2": -9.0, "effective_quality_score": 100,
                             "allocate_blocked_reason": "옛 사유"}])
        self.assertEqual(blocked[0]["weight_pct"], 0.0)
        self.assertNotIn("effective_quality_score", blocked[0])
        self.assertNotEqual(blocked[0]["allocate_blocked_reason"],
                            "옛 사유")

    def test_invalid_stock_code_isolated_missing_key_allocates(self):
        for code in (123456, 123456.0, "", " ", " A", "A ", "A B",
                     None, True, ["A"], {"code": "A"}):
            out = allocate([{"stock_code": code, "band": "safe",
                             "z2": 8.0}])
            self.assertEqual(out[0]["weight_pct"], 0.0, code)
            self.assertIn("종목코드 형식 깨짐",
                          out[0]["allocate_blocked_reason"], code)
        # 키 자체가 없는 기존 계산용 입력은 그대로 배분한다.
        out = allocate([{"band": "safe", "z2": 8.0}])
        self.assertEqual(out[0]["weight_pct"], 5.0)
        self.assertNotIn("allocate_blocked_reason", out[0])

    def test_code_variant_block_poisons_exact_code(self):
        for items in (
                [{"stock_code": "A ", "band": "critical", "z2": -9.0},
                 {"stock_code": "A", "band": "safe", "z2": 8.0}],
                [{"stock_code": "A", "band": "safe", "z2": 8.0},
                 {"stock_code": " A", "band": "safe", "z2": 8.0,
                  "decision": "BLOCK"}],
                [{"stock_code": 123456, "band": "critical", "z2": -9.0},
                 {"stock_code": "123456", "band": "safe", "z2": 8.0}]):
            out = allocate([dict(i) for i in items])
            self.assertEqual([a["weight_pct"] for a in out],
                             [0.0, 0.0], items)

    def test_code_variant_signals_merge_into_carrier(self):
        # 코드 변형 grey 중복은 carrier에 병합되고 자신은 격리된다.
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "quality_score": 100},
                        {"stock_code": " A", "band": "grey", "z2": 8.0}])
        self.assertEqual([a["weight_pct"] for a in out], [2.5, 0.0])
        self.assertEqual(out[0]["band"], "grey")
        self.assertTrue(out[0]["duplicate_merged"])
        self.assertIn("종목코드 형식 깨짐",
                      out[1]["allocate_blocked_reason"])
        # 정수 코드 중복의 낮은 품질도 carrier에 병합된다.
        out = allocate([{"stock_code": "123456", "band": "safe",
                         "z2": 8.0, "quality_score": 100},
                        {"stock_code": 123456, "band": "safe",
                         "z2": 8.0, "quality_score": 0}])
        self.assertEqual(out[0]["weight_pct"], 0.0)
        self.assertEqual(out[0]["effective_quality_score"], 0.0)
        self.assertEqual(out[1]["weight_pct"], 0.0)

    def test_unidentifiable_code_does_not_poison_others(self):
        # 빈 코드·None은 어느 종목인지 알 수 없어 자신만 격리된다.
        for code in ("", None):
            out = allocate([{"stock_code": code, "band": "critical",
                             "z2": -9.0},
                            {"stock_code": "A", "band": "safe",
                             "z2": 8.0}])
            self.assertEqual([a["weight_pct"] for a in out],
                             [0.0, 5.0], code)


class ThirdReviewGuardrailTest(unittest.TestCase):
    def test_audit_spacing_variants_block(self):
        for v in ("의견 거절", "의견  거절", "의견\t거절", "부 적정"):
            item = one(row(audit_opinion_class=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"],
                             "critical_audit_opinion", v)

    def test_audit_nan_is_missing_other_non_string_still_blocks(self):
        # float NaN만 결측으로 본다. 다른 비문자열 차단은 유지.
        self.assertEqual(
            one(row(audit_opinion_class=NAN))["decision"], "PASS")
        for v in (["disclaimer"], {"x": 1}, 123, True, 1.5):
            item = one(row(audit_opinion_class=v))
            self.assertEqual(item["decision"], "BLOCK", v)
            self.assertEqual(item["reason_code"], "unknown", v)
        # 생산자 경계에서는 NaN이 None으로 바뀌어 기록에 안 남는다.
        fetch = FetchScoresBoundaryTest()
        _, out = fetch._fetch(["000001"],
                              [row(audit_opinion_class=NAN)])
        self.assertIsNone(out["000001"]["audit_opinion_class"])
        normalized = normalize_row(
            {"stock_code": "000001", "band": "safe",
             "audit_opinion_class": NAN})
        self.assertIsNone(normalized["audit_opinion_class"])

    def test_missing_z2_severity_matches_allocation_risk(self):
        sev = guardrail._row_severity
        missing = row(z2=None)
        # 결측 위험량(safe 2.0)보다 큰 낮은 Z″ 행이 결측을 이긴다.
        self.assertGreater(sev(row(z2=-2.0), TODAY),
                           sev(missing, TODAY))
        self.assertGreater(sev(row(z2=0.0), TODAY),
                           sev(missing, TODAY))
        # 높은 Z″ 행보다는 결측이 나쁘다.
        self.assertGreater(sev(missing, TODAY),
                           sev(row(z2=8.0), TODAY))
        # 동등값 Z″=0.6 행과는 동점이다.
        self.assertEqual(sev(missing, TODAY),
                         sev(row(z2=0.6), TODAY))
        # fetch 중복 병합에서도 낮은 Z″ 행이 결측 행을 이긴다.
        fetch = FetchScoresBoundaryTest()
        _, out = fetch._fetch(["000001"], [row(z2=None), row(z2=-2.0)])
        self.assertEqual(out["000001"]["z2"], -2.0)
        _, out = fetch._fetch(["000001"], [row(z2=8.0), row(z2=None)])
        self.assertIsNone(out["000001"]["z2"])


class ThirdReviewShadowTest(unittest.TestCase):
    def _run(self, items):
        state = initial_state(10_000_000)
        profile = state["ml_brake"]
        profile["cash_krw"] = 10_000_000 - 310_000
        profile["positions"] = {"005930": {
            "qty": 31, "last_price": 10_000, "corp_name": "삼성전자",
            "band": "safe", "purchase_date": "2027-01-04",
            "normal_target_weight_pct": 5.0}}
        records = run_shadow(items, prices={"005930": 10_000},
                             run_date="2027-01-05",
                             capital=10_000_000, log_dir=None,
                             state=state)
        rec = {r["profile"]: r for r in records}["ml_brake"]
        return profile, rec

    def test_zero_weight_normal_target_not_old_fallback(self):
        base = {"stock_code": "005930", "corp_name": "삼성전자",
                "band": "safe", "z2": 7.97, "llm_warning": 2}
        for label, items in (
                ("quality0", [dict(base, quality_score=0)]),
                ("BLOCK중복", [dict(base),
                               dict(base, decision="BLOCK")])):
            profile, rec = self._run(items)
            plan = rec["sell_plans"][0]
            # 옛 목표 5.0으로 축소하지 않고 목표 없음으로 기록한다.
            self.assertEqual(plan["decision"], "HOLD", label)
            self.assertEqual(plan["reason_code"],
                             "hold_no_normal_target_alert", label)
            self.assertEqual(plan["normal_target_weight_pct"], 0.0,
                             label)
            self.assertEqual(
                profile["positions"]["005930"]["qty"], 31, label)
        # allocate 격리 사유가 그림자 목표 기록에 남는다.
        _, rec = self._run([dict(base), dict(base, decision="BLOCK")])
        self.assertTrue(all(t["allocate_blocked_reason"]
                            for t in rec["targets"]))


if __name__ == "__main__":
    unittest.main()
