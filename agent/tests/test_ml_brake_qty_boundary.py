"""ml_brake·qty_parse 단독 경계 감사 테스트 (2027-01-02).

깨진 입력이 ML 브레이크를 우회해 비중을 늘리거나(경고 하락,
종목코드 표기 차이, 순위-플래그 불일치, 조회 오류 삼킴, 중복
행 덮어쓰기), 수량 파싱이 비ASCII 숫자를 정상 수량으로 만들지
않는지 고정한다. 모델 상수·정책은 바꾸지 않는다.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ml_brake  # noqa: E402
import shadow  # noqa: E402
from ml_brake import (  # noqa: E402
    annotate_ml_brake,
    apply_ml_brake,
    fetch_ml_scores,
    ml_fields,
    normalize_score_entry,
)
from qty_parse import parse_holding_qty, parse_tradeable_qty  # noqa: E402


def item(**kw):
    base = {"stock_code": "000001", "band": "safe",
            "snapshot_date": "2027-01-02", "llm_warning": 0}
    base.update(kw)
    return base


def score(**kw):
    base = {"stock_code": "000001", "snapshot_date": "2027-01-02",
            "ml_score": 0.99, "ml_percentile": 99.0, "ml_rank": 1,
            "ml_pass_count": 100, "ml_top_decile": True,
            "ml_model_version": "vX", "ml_model_hash": "h"}
    base.update(kw)
    return base


class WarningNotLoweredTest(unittest.TestCase):
    def test_broken_disclosure_keeps_llm_warning(self):
        for broken in (None, "garbage", True, float("nan")):
            out = apply_ml_brake(
                [item(llm_warning=2, disclosure_warning=broken)],
                {"000001": score()})[0]
            self.assertEqual(out["warning_before_ml"], 2, broken)
            self.assertEqual(out["llm_warning"], 2, broken)

    def test_external_raise_after_first_apply_not_lowered(self):
        first = apply_ml_brake([item()], {"000001": score()})[0]
        self.assertEqual(first["llm_warning"], 1)
        raised = dict(first, llm_warning=2)
        out = apply_ml_brake([raised], {"000001": score()})[0]
        self.assertEqual(out["llm_warning"], 2)

    def test_reapply_no_double_uplift(self):
        first = apply_ml_brake([item()], {"000001": score()})[0]
        again = apply_ml_brake([first], {"000001": score()})[0]
        self.assertEqual(again["warning_before_ml"], 0)
        self.assertEqual(again["llm_warning"], 1)
        off = apply_ml_brake([first], {"000001": score()},
                             enabled=False)[0]
        self.assertEqual(off["llm_warning"], 0)


class BrakeNotEvadedTest(unittest.TestCase):
    def test_code_spelling_variants_find_score(self):
        for code in ("A000001", "a000001", " 000001 ", 1, "1"):
            out = apply_ml_brake([item(stock_code=code)],
                                 {"000001": score()})[0]
            self.assertTrue(out["ml_brake"], code)
        out = apply_ml_brake([item()], {"A000001": score()})[0]
        self.assertTrue(out["ml_brake"])

    def test_band_spelling_variants(self):
        for band in ("Safe", " safe ", "SAFE", "Grey"):
            out = apply_ml_brake([item(band=band)],
                                 {"000001": score()})[0]
            self.assertTrue(out["ml_brake"], band)

    def test_rank_implies_top_when_flag_broken(self):
        for flag in (False, "false", "0", 0, None, float("nan")):
            out = apply_ml_brake(
                [item()], {"000001": score(ml_top_decile=flag)})[0]
            self.assertTrue(out["ml_brake"], flag)
        # 순위가 상위 밖이고 플래그도 거짓이면 브레이크 없음
        out = apply_ml_brake(
            [item()],
            {"000001": score(ml_top_decile=False, ml_rank=50,
                             ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "scored")

    def test_other_stock_entry_closes_brake(self):
        out = apply_ml_brake(
            [item()],
            {"000001": score(stock_code="000002",
                             ml_top_decile=False, ml_rank=50)})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "code_mismatch")

    def test_rejected_embedded_not_revived(self):
        for status in ("snapshot_mismatch", "missing",
                       "not_rule_pass"):
            out = apply_ml_brake([item(
                ml_score_status=status, ml_percentile=99.0,
                ml_top_decile=True, ml_rank=1, ml_pass_count=100,
                ml_snapshot_date="2027-01-02")])[0]
            self.assertFalse(out["ml_brake"], status)
            self.assertEqual(out["ml_score_status"], status)

    def test_enabled_false_string(self):
        out = apply_ml_brake([item()], {"000001": score()},
                             enabled="false")[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "disabled")


class NormalizeEntryTest(unittest.TestCase):
    def test_out_of_range_percentile_falls_back_to_score(self):
        entry = normalize_score_entry(score(ml_percentile=200.0))
        self.assertEqual(entry["ml_percentile"], 99.0)
        entry = normalize_score_entry(
            score(ml_percentile=None, ml_score=2.0))
        self.assertIsNone(entry["ml_percentile"])
        self.assertIsNone(entry["ml_score"])

    def test_rank_pass_sanitized(self):
        entry = normalize_score_entry(
            score(ml_rank="1", ml_pass_count=True))
        self.assertEqual(entry["ml_rank"], 1)
        self.assertIsNone(entry["ml_pass_count"])
        entry = normalize_score_entry(score(ml_rank=200))
        self.assertIsNone(entry["ml_rank"])

    def test_ml_fields_sanitized(self):
        fields = ml_fields({"ml_brake": "false",
                            "ml_top_decile": "false",
                            "ml_warning_uplift": float("nan"),
                            "ml_percentile": 200.0})
        self.assertFalse(fields["ml_brake"])
        self.assertFalse(fields["ml_top_decile"])
        self.assertEqual(fields["ml_warning_uplift"], 0)
        self.assertIsNone(fields["ml_percentile"])


class FetchBoundaryTest(unittest.TestCase):
    def _fetch(self, page, page_size=1000):
        with mock.patch.dict(os.environ,
                             {"SUPABASE_ANON_KEY": "x"}), \
                mock.patch.object(ml_brake, "_get",
                                  return_value=page):
            return fetch_ml_scores(page_size=page_size)

    def test_non_list_page_raises(self):
        for page in ({"code": "PGRST", "message": "err"}, "error",
                     None, 42):
            with self.assertRaises(RuntimeError, msg=repr(page)):
                self._fetch(page)

    def test_duplicate_rows_keep_top(self):
        # fetch는 전 행을 반환하고(N1/M2 재검수), 같은 날짜면
        # annotate 선택에서 브레이크 쪽이 남는다.
        for page in ([score(),
                      score(ml_top_decile=False, ml_rank=50,
                            ml_percentile=1.0, ml_score=0.01)],
                     [score(ml_top_decile=False, ml_rank=50,
                            ml_percentile=1.0, ml_score=0.01),
                      score()]):
            rows = self._fetch(page)
            self.assertEqual(len(rows["000001"]), 2)
            out = apply_ml_brake([item()], rows)[0]
            self.assertTrue(out["ml_brake"])

    def test_bad_page_size_raises(self):
        for size in (0, -1, True, "1000", 1.5):
            with self.assertRaises(ValueError, msg=repr(size)):
                self._fetch([], page_size=size)


class QtyAsciiTest(unittest.TestCase):
    def test_non_ascii_digits_rejected(self):
        for text in ("١٢٣", "１２３", "१२३"):
            with self.assertRaises(ValueError, msg=text):
                parse_holding_qty(text)
            self.assertIsNone(parse_tradeable_qty(text))

    def test_non_ascii_space_rejected(self):
        with self.assertRaises(ValueError):
            parse_holding_qty("\u00a0100")
        self.assertIsNone(parse_tradeable_qty("\u00a04"))

    def test_ascii_still_accepted(self):
        self.assertEqual(parse_holding_qty(" 1,000 "), 1000)
        self.assertEqual(parse_holding_qty("1e2"), 100)
        self.assertEqual(parse_tradeable_qty(" 4 "), 4)
        self.assertEqual(parse_tradeable_qty("+4"), 4)


class ReviewFix20270102Test(unittest.TestCase):
    """클로드·챗지피티 검수 지적 반영(2027-01-02).

    손상된 이전 가산분 차감(H1), 재적용 브레이크 해제(H2),
    _strict_bool 자료형, 중복 행·키 충돌·순위 파싱."""

    def test_corrupt_uplift_not_subtracted(self):
        # 정책 최대(1)를 넘는 가산분은 실제 경고를 지우지 않는다.
        for kw in ({"llm_warning": 2, "disclosure_warning": 0,
                    "ml_warning_uplift": 2},
                   {"llm_warning": 2, "ml_warning_uplift": 2}):
            out = apply_ml_brake([item(**kw)], {"000001": score()})[0]
            self.assertEqual(out["warning_before_ml"], 2, kw)
            self.assertEqual(out["llm_warning"], 2, kw)
        # 점수·브레이크 증거 없는 가산분도 차감하지 않는다.
        out = apply_ml_brake(
            [item(llm_warning=2, ml_warning_uplift=1)], {})[0]
        self.assertEqual(out["llm_warning"], 2)
        # before/after 기록 없는 가산분도 입증 불가다.
        out = apply_ml_brake(
            [item(llm_warning=1, disclosure_warning=0,
                  ml_warning_uplift=1)], {"000001": score()})[0]
        self.assertEqual(out["warning_before_ml"], 1)
        self.assertEqual(out["llm_warning"], 2)
        # 기록이 서로 어긋나면(after-before != uplift) 차감 금지.
        first = apply_ml_brake([item()], {"000001": score()})[0]
        broken = dict(first, warning_after_ml=2, llm_warning=2)
        out = apply_ml_brake([broken], {"000001": score()})[0]
        self.assertEqual(out["llm_warning"], 2)
        self.assertEqual(out["warning_before_ml"], 2)

    def test_proven_uplift_reapply_and_shadow_reset(self):
        first = apply_ml_brake([item()], {"000001": score()})[0]
        again = apply_ml_brake([first], {"000001": score()})[0]
        self.assertEqual((again["warning_before_ml"],
                          again["llm_warning"]), (0, 1))
        off = apply_ml_brake([first], {"000001": score()},
                             enabled=False)[0]
        self.assertEqual(off["llm_warning"], 0)
        # 그림자 프로필처럼 llm/disclosure를 기준값으로 되돌린
        # 입력은 차감 없이도 기준값에서 다시 계산된다.
        reset = dict(first, llm_warning=0, disclosure_warning=0)
        out = apply_ml_brake([reset], {"000001": score()})[0]
        self.assertEqual((out["warning_before_ml"],
                          out["llm_warning"]), (0, 1))
        out = apply_ml_brake([reset], {"000001": score()},
                             enabled=False)[0]
        self.assertEqual(out["llm_warning"], 0)
        # 새 점수가 정상이면 입증된 가산분만 빠지고 풀린다.
        calm = score(ml_top_decile=False, ml_rank=50,
                     ml_percentile=50.0, ml_score=0.5)
        out = apply_ml_brake([first], {"000001": calm})[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["llm_warning"], 0)

    def test_code_mismatch_inherited_on_reapply(self):
        first = apply_ml_brake(
            [item()], {"000001": score(
                stock_code="000002", ml_top_decile=False,
                ml_rank=50, ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertEqual(first["ml_score_status"], "code_mismatch")
        self.assertEqual(first["ml_brake_reason"], "code_mismatch")
        self.assertEqual(first["ml_score_stock_code"], "000002")
        again = apply_ml_brake([first])[0]
        self.assertTrue(again["ml_brake"])
        self.assertEqual(again["ml_score_status"], "code_mismatch")
        self.assertEqual(again["llm_warning"], 1)
        # 비활성 프로필에서는 풀리고, 다시 켜면 상속이 돌아온다.
        off = apply_ml_brake([first], enabled=False)[0]
        self.assertFalse(off["ml_brake"])
        self.assertEqual(off["llm_warning"], 0)
        back = apply_ml_brake([off])[0]
        self.assertTrue(back["ml_brake"])
        self.assertEqual(back["ml_score_status"], "code_mismatch")

    def test_rank_and_flag_only_brake_inherited(self):
        rank_only = apply_ml_brake(
            [item()], {"000001": score(
                ml_top_decile=False, ml_score=None,
                ml_percentile=None)})[0]
        self.assertTrue(rank_only["ml_brake"])
        self.assertEqual(rank_only["ml_top_source"], "rank")
        again = apply_ml_brake([rank_only])[0]
        self.assertTrue(again["ml_brake"])
        self.assertEqual(again["ml_score_status"], "top_decile")
        self.assertEqual(again["ml_top_source"], "rank")
        self.assertEqual(again["llm_warning"], 1)
        flag_only = apply_ml_brake(
            [item()], {"000001": score(
                ml_rank=None, ml_pass_count=None, ml_score=None,
                ml_percentile=None)})[0]
        self.assertEqual(flag_only["ml_top_source"], "flag")
        again = apply_ml_brake([flag_only])[0]
        self.assertTrue(again["ml_brake"])
        self.assertEqual(again["llm_warning"], 1)
        # embedded 필드가 다 떨어져도 이전 브레이크 상태는 상속.
        stripped = dict(rank_only, ml_rank=None, ml_pass_count=None,
                        ml_top_decile=False, ml_percentile=None,
                        ml_score=None, ml_top_source=None)
        again = apply_ml_brake([stripped])[0]
        self.assertTrue(again["ml_brake"])
        self.assertEqual(again["ml_top_source"], "inherited")

    def test_top_source_recorded(self):
        both = apply_ml_brake([item()], {"000001": score()})[0]
        self.assertEqual(both["ml_top_source"], "flag+rank")
        self.assertEqual(both["ml_brake_reason"], "top_decile")
        calm = apply_ml_brake(
            [item()], {"000001": score(
                ml_top_decile=False, ml_rank=50,
                ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertIsNone(calm["ml_top_source"])
        self.assertIsNone(calm["ml_brake_reason"])
        fields = ml_fields(both)
        self.assertEqual(fields["ml_top_source"], "flag+rank")
        self.assertEqual(fields["ml_brake_reason"], "top_decile")
        self.assertEqual(fields["ml_score_stock_code"], "000001")

    def test_strict_bool_numeric_types(self):
        from decimal import Decimal
        calm_rank = {"ml_rank": 50, "ml_percentile": 50.0,
                     "ml_score": 0.5}
        for flag in (1.0, Decimal(1), 1, "true"):
            out = apply_ml_brake(
                [item()], {"000001": score(ml_top_decile=flag,
                                           **calm_rank)})[0]
            self.assertTrue(out["ml_brake"], flag)
            self.assertEqual(out["ml_top_source"], "flag", flag)
        for flag in ("false", 0.0, Decimal(0), 2, None):
            out = apply_ml_brake(
                [item()], {"000001": score(ml_top_decile=flag,
                                           **calm_rank)})[0]
            self.assertFalse(out["ml_brake"], flag)
        try:
            import numpy as np
        except ImportError:
            return
        for flag in (np.True_, np.int64(1), np.float64(1.0)):
            out = apply_ml_brake(
                [item()], {"000001": score(ml_top_decile=flag,
                                           **calm_rank)})[0]
            self.assertTrue(out["ml_brake"], flag)
        out = apply_ml_brake(
            [item()], {"000001": score(ml_top_decile=np.False_,
                                       **calm_rank)})[0]
        self.assertFalse(out["ml_brake"])

    def test_duplicate_rows_newest_wins(self):
        fetch = FetchBoundaryTest()._fetch
        old_top = score(snapshot_date="2027-01-01")
        new_calm = score(ml_top_decile=False, ml_rank=50,
                         ml_percentile=50.0, ml_score=0.5)
        for page in ([old_top, new_calm], [new_calm, old_top]):
            rows = fetch(page)
            self.assertEqual(len(rows["000001"]), 2)
            out = apply_ml_brake([item()], rows)[0]
            self.assertFalse(out["ml_brake"])
            self.assertEqual(out["ml_snapshot_date"], "2027-01-02")
        # 날짜까지 같으면 브레이크 쪽이 남는다(순서 무관).
        for page in ([score(), new_calm], [new_calm, score()]):
            rows = fetch(page)
            out = apply_ml_brake([item()], rows)[0]
            self.assertTrue(out["ml_brake"])

    def test_normalized_key_collision_keeps_top(self):
        calm = score(ml_top_decile=False, ml_rank=50,
                     ml_percentile=50.0, ml_score=0.5)
        for scores in ({"000001": calm, "A000001": score()},
                       {" 000001 ": score(), "000001": calm},
                       {1: calm, "000001": score()}):
            out = apply_ml_brake([item()], scores)[0]
            self.assertTrue(out["ml_brake"], scores.keys())
            self.assertEqual(out["ml_score_status"], "top_decile")

    def test_rank_parsing_strict(self):
        for rank in ("1,0", "1.0000000000000001", "1e2", "1_0",
                     "１", 1.5, True, " 1 0 "):
            entry = normalize_score_entry(
                score(ml_rank=rank, ml_top_decile=False,
                      ml_percentile=50.0, ml_score=0.5))
            self.assertIsNone(entry["ml_rank"], rank)
            self.assertFalse(entry["ml_top_decile"], rank)
        entry = normalize_score_entry(
            score(ml_rank="1,000", ml_pass_count="10,000",
                  ml_top_decile=False))
        self.assertEqual(entry["ml_rank"], 1000)
        self.assertEqual(entry["ml_pass_count"], 10000)
        self.assertTrue(entry["ml_top_decile"])
        self.assertEqual(entry["ml_top_source"], "rank")
        entry = normalize_score_entry(score(ml_rank="001"))
        self.assertEqual(entry["ml_rank"], 1)

    def test_ml_fields_policy_cap_and_sanitize(self):
        fields = ml_fields({"ml_warning_uplift": 2,
                            "warning_before_ml": "garbage",
                            "warning_after_ml": 3,
                            "ml_top_source": "bogus",
                            "ml_brake_reason": "bogus",
                            "ml_rank": "1,0"})
        self.assertEqual(fields["ml_warning_uplift"], 0)
        self.assertIsNone(fields["warning_before_ml"])
        self.assertIsNone(fields["warning_after_ml"])
        self.assertIsNone(fields["ml_top_source"])
        self.assertIsNone(fields["ml_brake_reason"])
        self.assertIsNone(fields["ml_rank"])
        fields = ml_fields({"ml_warning_uplift": 1.0,
                            "warning_before_ml": 0,
                            "warning_after_ml": 1})
        self.assertEqual(fields["ml_warning_uplift"], 1)


class Review2Fix20270102Test(unittest.TestCase):
    """2차 재검수 지적 반영(2027-01-02, 클로드·챗지피티).

    H3 불완전 새 행의 브레이크 해제, N1/M2 fetch 최신 행 축소,
    N2/M1 numpy bool, M3 code_mismatch 영구 상속, M4
    ml_top_source 잔존, M5 shadow._base_warning 입증 없는 차감."""

    def _calm(self, **kw):
        base = {"ml_top_decile": False, "ml_rank": 50,
                "ml_percentile": 50.0, "ml_score": 0.5}
        base.update(kw)
        return score(**base)

    def _first_brake(self):
        return apply_ml_brake([item()], {"000001": score()})[0]

    def test_h3_incomplete_new_row_keeps_brake(self):
        first = self._first_brake()
        incomplete = [
            {"stock_code": "000001", "snapshot_date": "2027-01-02"},
            self._calm(snapshot_date="2027-01-03"),
            self._calm(snapshot_date="garbage"),
            self._calm(snapshot_date=None),
            score(ml_top_decile=False, ml_rank=None,
                  ml_pass_count=None, ml_percentile=None,
                  ml_score=None),
            # 백분위만 있고 명시 플래그·순위가 없는 행
            {"stock_code": "000001", "snapshot_date": "2027-01-02",
             "ml_percentile": 50.0},
            # 순위 정상인데 백분위가 상위 구간인 행(파생값은
            # 해제 근거로 쓰지 않음)
            self._calm(ml_percentile=99.0),
        ]
        for new in incomplete:
            out = apply_ml_brake([first], {"000001": new})[0]
            self.assertTrue(out["ml_brake"], new)
            self.assertEqual(out["ml_score_status"], "top_decile", new)
            self.assertEqual(out["llm_warning"], 1, new)
            # 이전 기록이 불완전 행으로 덮이지 않는다.
            self.assertEqual(out["ml_rank"], 1, new)
            self.assertEqual(out["ml_top_source"], "flag+rank", new)
        # 유효한 비브레이크 입증이면 풀린다.
        out = apply_ml_brake([first], {"000001": self._calm()})[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "scored")
        self.assertEqual(out["llm_warning"], 0)
        # 명시 플래그 거짓+백분위 정상도 입증이다.
        out = apply_ml_brake([first], {"000001": score(
            ml_top_decile=False, ml_rank=None, ml_pass_count=None,
            ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertFalse(out["ml_brake"])
        # 비활성을 거친 뒤 불완전 행이 와도 embedded 증거로 유지.
        off = apply_ml_brake([first], enabled=False)[0]
        out = apply_ml_brake(
            [off], {"000001": {"stock_code": "000001",
                               "snapshot_date": "2027-01-02"}})[0]
        self.assertTrue(out["ml_brake"])
        # 날짜가 바뀌면 이전 브레이크는 만료된다(영구 상속 방지).
        next_day = dict(first, snapshot_date="2027-01-03")
        out = apply_ml_brake([next_day])[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "snapshot_mismatch")

    def test_n1_fetch_keeps_item_date_row(self):
        fetch = FetchBoundaryTest()._fetch
        page = [score(), self._calm(snapshot_date="2027-01-03")]
        for rows_page in (page, list(reversed(page))):
            rows = fetch(rows_page)
            self.assertEqual(len(rows["000001"]), 2)
            out = apply_ml_brake([item()], rows)[0]
            self.assertTrue(out["ml_brake"])
            self.assertEqual(out["ml_score_status"], "top_decile")
            out = apply_ml_brake(
                [item(snapshot_date="2027-01-03")], rows)[0]
            self.assertFalse(out["ml_brake"])
            self.assertEqual(out["ml_score_status"], "scored")
        # dict 값으로 행 목록을 직접 줘도 같은 선택을 한다.
        out = apply_ml_brake(
            [item()], {"000001": [self._calm(
                snapshot_date="2027-01-03"), score()]})[0]
        self.assertTrue(out["ml_brake"])

    def test_n2_numpy_bool_type_names(self):
        # numpy 2.x 타입명 "bool"도 모듈 확인과 함께 인정한다.
        bool_type = type("bool", (), {
            "__module__": "numpy", "__bool__": lambda self: True})
        flag = bool_type()
        self.assertTrue(ml_brake._is_bool_like(flag))
        out = apply_ml_brake(
            [item()], {"000001": score(
                ml_top_decile=flag, ml_rank=50,
                ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_top_source"], "flag")
        # 모듈이 numpy가 아닌 동명 타입은 받지 않는다.
        fake_type = type("bool", (), {
            "__module__": "elsewhere",
            "__bool__": lambda self: True})
        self.assertFalse(ml_brake._is_bool_like(fake_type()))
        out = apply_ml_brake(
            [item()], {"000001": score(
                ml_top_decile=fake_type(), ml_rank=50,
                ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertFalse(out["ml_brake"])
        # bool-like 값은 숫자로도 받지 않는다.
        self.assertIsNone(ml_brake._num(flag))
        self.assertIsNone(ml_brake._exact_int(flag, 0, 2))

    def test_m3_code_mismatch_expires_next_day(self):
        cm = apply_ml_brake([item()], {"000001": score(
            stock_code="000002", ml_top_decile=False, ml_rank=50,
            ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertEqual(cm["ml_score_status"], "code_mismatch")
        same = apply_ml_brake([cm])[0]
        self.assertTrue(same["ml_brake"])
        self.assertEqual(same["ml_score_status"], "code_mismatch")
        # 불완전 새 행으로는 같은 날 풀리지 않는다(H3와 함께).
        out = apply_ml_brake([cm], {"000001": {
            "stock_code": "000001",
            "snapshot_date": "2027-01-02"}})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "code_mismatch")
        # 날짜가 바뀌면 상속 종료.
        next_day = dict(cm, snapshot_date="2027-01-03")
        out = apply_ml_brake([next_day])[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "snapshot_mismatch")
        self.assertEqual(out["llm_warning"], 0)
        out = apply_ml_brake(
            [next_day],
            {"000001": self._calm(snapshot_date="2027-01-03")})[0]
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "scored")
        # 다음 날에도 다른 종목 행이 새로 오면 그날 브레이크다.
        out = apply_ml_brake([next_day], {"000001": score(
            stock_code="000002", snapshot_date="2027-01-03",
            ml_top_decile=False, ml_rank=50,
            ml_percentile=50.0, ml_score=0.5)})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "code_mismatch")

    def test_m4_top_source_only_when_brake(self):
        first = self._first_brake()
        self.assertEqual(first["ml_top_source"], "flag+rank")
        off = apply_ml_brake([first], {"000001": score()},
                             enabled=False)[0]
        self.assertEqual(off["ml_score_status"], "disabled")
        self.assertIsNone(off["ml_top_source"])
        mismatch = apply_ml_brake(
            [item()],
            {"000001": score(snapshot_date="2027-01-03")})[0]
        self.assertEqual(mismatch["ml_score_status"],
                         "snapshot_mismatch")
        self.assertIsNone(mismatch["ml_top_source"])
        calm = apply_ml_brake([first], {"000001": self._calm()})[0]
        self.assertIsNone(calm["ml_top_source"])
        # ml_fields 기록도 같은 규칙이다.
        self.assertIsNone(ml_fields(
            {"ml_score_status": "scored", "ml_top_source": "flag",
             "ml_brake": False})["ml_top_source"])
        self.assertEqual(ml_fields(
            {"ml_score_status": "top_decile",
             "ml_top_source": "flag",
             "ml_brake": True})["ml_top_source"], "flag")
        self.assertIsNone(ml_fields(
            {"ml_score_status": "disabled",
             "ml_top_source": "rank",
             "ml_brake": False,
             "ml_brake_reason": "top_decile"})["ml_brake_reason"])

    def test_m5_shadow_base_warning_proven_only(self):
        import shadow
        # 입증 없는 가산분은 차감하지 않는다.
        self.assertEqual(shadow._base_warning(
            {"llm_warning": 2, "disclosure_warning": 0,
             "ml_warning_uplift": 2}), 2)
        self.assertEqual(shadow._base_warning(
            {"llm_warning": 2, "ml_warning_uplift": 1}), 2)
        self.assertEqual(shadow._base_warning(
            {"llm_warning": 2, "warning_before_ml": "garbage",
             "ml_warning_uplift": 1}), 2)
        # warning_before_ml만으로 외부 상승 경고를 지우지 않는다.
        self.assertEqual(shadow._base_warning(
            {"llm_warning": 2, "warning_before_ml": 0}), 2)
        # 입증된 가산분만 빠진다(정상 본체 항목).
        first = self._first_brake()
        self.assertEqual(shadow._base_warning(first), 0)
        raised = dict(first, llm_warning=2)
        self.assertEqual(shadow._base_warning(raised), 1)
        # 프로필 재판정: ml_no_brake는 가산이 빠지고, 켠
        # 프로필은 한 번만 가산된다.
        off = shadow._apply_profile_ml(first, enabled=False)
        self.assertEqual(off["llm_warning"], 0)
        self.assertFalse(off["ml_brake"])
        on = shadow._apply_profile_ml(first, enabled=True)
        self.assertEqual(on["llm_warning"], 1)
        self.assertTrue(on["ml_brake"])


class Review3Fix20270102Test(unittest.TestCase):
    """2차 재검수(v3) 지적 반영(2027-01-02, 클로드·챗지피티).

    H4 다른 날짜 code_mismatch 기록 덮기, F1 fetch 정렬 보조키,
    F2 날짜 없는 행 영구 상속, 공통1 불완전 행 scored 집계,
    공통2 파생 백분위 증거, 공통3 존재하지 않는 날짜,
    공통4 이중 정규화 출처 변질."""

    def _calm(self, **kw):
        base = {"ml_top_decile": False, "ml_rank": 50,
                "ml_percentile": 50.0, "ml_score": 0.5}
        base.update(kw)
        return score(**base)

    def _first_brake(self):
        return apply_ml_brake([item()], {"000001": score()})[0]

    def test_h4_other_date_code_mismatch_keeps_prior_brake(self):
        first = self._first_brake()
        for other_date in ("2027-01-01", "2027-01-03", None,
                           "garbage"):
            cm = apply_ml_brake([first], {"000001": self._calm(
                stock_code="000002",
                snapshot_date=other_date)})[0]
            self.assertTrue(cm["ml_brake"], other_date)
            self.assertEqual(cm["ml_score_status"], "top_decile",
                             other_date)
            self.assertEqual(cm["ml_snapshot_date"], "2027-01-02")
            self.assertEqual(cm["ml_rank"], 1)
            self.assertTrue(cm["ml_code_mismatch_error"])
            self.assertEqual(cm["ml_mismatch_snapshot_date"],
                             other_date)
            again = apply_ml_brake([cm])[0]
            self.assertTrue(again["ml_brake"], other_date)
            self.assertEqual(again["llm_warning"], 1)
        # 기존 브레이크가 없으면 다른 날짜 mismatch도 그날
        # 브레이크이고, 재적용에서 풀리지 않으며 다음 날 만료.
        cm = apply_ml_brake([item()], {"000001": self._calm(
            stock_code="000002", snapshot_date="2027-01-01")})[0]
        self.assertEqual(cm["ml_score_status"], "code_mismatch")
        self.assertEqual(cm["ml_snapshot_date"], "2027-01-02")
        self.assertTrue(cm["ml_snapshot_date_inferred"])
        self.assertTrue(apply_ml_brake([cm])[0]["ml_brake"])
        out = apply_ml_brake(
            [dict(cm, snapshot_date="2027-01-03")])[0]
        self.assertFalse(out["ml_brake"])

    def test_f1_fetch_order_has_tiebreakers(self):
        paths = []

        def fake_get(path, base_url, key):
            paths.append(path)
            return []

        with mock.patch.dict(os.environ,
                             {"SUPABASE_ANON_KEY": "x"}), \
                mock.patch.object(ml_brake, "_get",
                                  side_effect=fake_get):
            fetch_ml_scores()
        self.assertIn(
            "order=stock_code.asc,snapshot_date.asc,"
            "generated_at.asc,corp_code.asc", paths[0])

    def test_f2_dateless_brake_expires_when_item_date_moves(self):
        dateless = apply_ml_brake(
            [item()], {"000001": score(snapshot_date=None)})[0]
        self.assertTrue(dateless["ml_brake"])
        self.assertEqual(dateless["ml_snapshot_date"], "2027-01-02")
        self.assertTrue(dateless["ml_snapshot_date_inferred"])
        self.assertTrue(apply_ml_brake([dateless])[0]["ml_brake"])
        for day in ("2027-01-03", "2028-01-02"):
            out = apply_ml_brake(
                [dict(dateless, snapshot_date=day)])[0]
            self.assertFalse(out["ml_brake"], day)
            self.assertEqual(out["ml_score_status"],
                             "snapshot_mismatch", day)
        cm = apply_ml_brake([item()], {"000001": self._calm(
            stock_code="000002", snapshot_date=None)})[0]
        self.assertTrue(cm["ml_brake"])
        out = apply_ml_brake(
            [dict(cm, snapshot_date="2028-01-02")])[0]
        self.assertFalse(out["ml_brake"])
        # 날짜 없는 이전 상태만 있는 항목도 첫 관측일에
        # 스탬프되고 그 뒤 날짜 이동에서 만료된다.
        bare = item(ml_score_status="top_decile", ml_brake=True,
                    ml_top_decile=True)
        stamped = apply_ml_brake([bare])[0]
        self.assertTrue(stamped["ml_brake"])
        self.assertEqual(stamped["ml_snapshot_date"], "2027-01-02")
        out = apply_ml_brake(
            [dict(stamped, snapshot_date="2028-01-02")])[0]
        self.assertFalse(out["ml_brake"])

    def test_common1_incomplete_fresh_row_is_missing(self):
        rows = [
            {"stock_code": "000001",
             "snapshot_date": "2027-01-02"},
            score(ml_top_decile=False, ml_rank=None,
                  ml_pass_count=None, ml_percentile=None,
                  ml_score=None),
            {"stock_code": "000001",
             "snapshot_date": "2027-01-02", "ml_percentile": 50.0},
            score(ml_top_decile=False, ml_pass_count=None,
                  ml_percentile=None, ml_score=None),
        ]
        for row in rows:
            out = apply_ml_brake([item()], {"000001": row})[0]
            self.assertEqual(out["ml_score_status"], "missing", row)
            self.assertFalse(out["ml_brake"], row)
            self.assertFalse(out["ml_evidence_complete"], row)
        # 증거 완전한 정상 행은 여전히 scored다.
        out = apply_ml_brake([item()],
                             {"000001": self._calm()})[0]
        self.assertEqual(out["ml_score_status"], "scored")

    def test_common2_derived_percentile_not_release_evidence(self):
        derived = {"stock_code": "000001",
                   "snapshot_date": "2027-01-02",
                   "ml_top_decile": False, "ml_score": 0.5}
        entry = normalize_score_entry(derived)
        self.assertTrue(entry["ml_percentile_derived"])
        self.assertFalse(entry["ml_evidence_complete"])
        # 재 정규화에서도 파생 표기가 유지된다.
        self.assertTrue(normalize_score_entry(
            entry)["ml_percentile_derived"])
        first = self._first_brake()
        out = apply_ml_brake([first], {"000001": derived})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "top_decile")
        out = apply_ml_brake([item()], {"000001": derived})[0]
        self.assertEqual(out["ml_score_status"], "missing")

    def test_common3_nonexistent_dates_rejected(self):
        for bad in ("2027-02-31", "2027-02-29", "2027-04-31",
                    "2027-00-10", "2027-01-00", "0000-01-01"):
            self.assertEqual(ml_brake._valid_date(bad), "", bad)
        self.assertEqual(ml_brake._valid_date("2028-02-29"),
                         "2028-02-29")
        for row in (score(snapshot_date="2027-02-31"),
                    self._calm(snapshot_date="2027-02-31")):
            out = apply_ml_brake(
                [item(snapshot_date="2027-02-31")],
                {"000001": row})[0]
            self.assertEqual(out["ml_score_status"],
                             "snapshot_mismatch", row)
            self.assertFalse(out["ml_brake"], row)
        first = self._first_brake()
        out = apply_ml_brake([first], {"000001": self._calm(
            snapshot_date="2027-02-31")})[0]
        self.assertTrue(out["ml_brake"])

    def test_common4_normalize_idempotent_top_source(self):
        rank_only_raw = score(ml_top_decile=False, ml_score=None,
                              ml_percentile=None)
        once = normalize_score_entry(rank_only_raw)
        twice = normalize_score_entry(once)
        self.assertEqual(once["ml_top_source"], "rank")
        self.assertEqual(twice["ml_top_source"], "rank")
        self.assertEqual(once, twice)
        fetch = FetchBoundaryTest()._fetch
        rows = fetch([rank_only_raw])
        out = apply_ml_brake([item()], rows)[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_top_source"], "rank")
        flag_raw = score(ml_rank=50, ml_percentile=50.0,
                         ml_score=0.5)
        self.assertEqual(
            normalize_score_entry(flag_raw)["ml_top_source"],
            "flag")
        self.assertEqual(
            normalize_score_entry(normalize_score_entry(
                flag_raw))["ml_top_source"], "flag")


class Review4Fix20270102Test(unittest.TestCase):
    """3차 재검수(v4) 지적 반영(2027-01-02, 클로드·챗지피티).

    클로드 N3 비ISO 날짜, N4/챗지피티 M1 ml_top_flag 손상,
    N5/L1 ml_fields·오류 표기 보존, 챗지피티 M2 날짜 등급
    선택, L2 inferred 갱신."""

    def _calm(self, **kw):
        base = {"ml_top_decile": False, "ml_rank": 50,
                "ml_percentile": 50.0, "ml_score": 0.5}
        base.update(kw)
        return score(**base)

    def _first_brake(self):
        return apply_ml_brake([item()], {"000001": score()})[0]

    def test_n3_non_iso_dates_normalized_calendar_still_checked(self):
        for text in ("20270102", "2027/01/02", "2027.01.02",
                     "2027-1-2", "2027-01-02T09:00:00"):
            self.assertEqual(ml_brake._valid_date(text),
                             "2027-01-02", text)
        self.assertEqual(ml_brake._valid_date(20270102),
                         "2027-01-02")
        for bad in ("20270231", "2027/02/31", "2027.02.31",
                    "2027-02-31", "00000101"):
            self.assertEqual(ml_brake._valid_date(bad), "", bad)
        # 항목만 비ISO여도 같은 날짜 점수가 적용된다.
        out = apply_ml_brake([item(snapshot_date="20270102")],
                             {"000001": score()})[0]
        self.assertEqual(out["ml_score_status"], "top_decile")
        self.assertEqual(out["ml_snapshot_date"], "2027-01-02")
        # 점수 날짜 없음 + 항목 비ISO: 브레이크 유지+스탬프.
        out = apply_ml_brake(
            [item(snapshot_date="20270102")],
            {"000001": score(snapshot_date=None)})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_snapshot_date"], "2027-01-02")
        self.assertTrue(out["ml_snapshot_date_inferred"])
        # 비ISO 정상 행은 해제 입증이 된다.
        first = self._first_brake()
        out = apply_ml_brake(
            [first], {"000001": self._calm(
                snapshot_date="20270102")})[0]
        self.assertEqual(out["ml_score_status"], "scored")
        self.assertFalse(out["ml_brake"])
        # 다른 날짜 비ISO는 여전히 mismatch, 달력 없는 날짜는
        # 표기가 같아도 적용 증거가 아니다.
        out = apply_ml_brake(
            [item()], {"000001": score(snapshot_date="20270103")})[0]
        self.assertEqual(out["ml_score_status"], "snapshot_mismatch")
        self.assertEqual(out["ml_snapshot_date"], "2027-01-03")
        out = apply_ml_brake(
            [item(snapshot_date="20270231")],
            {"000001": score(snapshot_date="20270231")})[0]
        self.assertEqual(out["ml_score_status"], "snapshot_mismatch")
        self.assertFalse(out["ml_brake"])
        out = apply_ml_brake(
            [first], {"000001": self._calm(
                snapshot_date="20270231")})[0]
        self.assertTrue(out["ml_brake"])

    def test_n4_corrupted_top_flag_not_release_evidence(self):
        flag_only = score(ml_rank=50, ml_percentile=50.0,
                          ml_score=0.5)
        flag_first = apply_ml_brake(
            [item()], {"000001": flag_only})[0]
        self.assertEqual(flag_first["ml_top_source"], "flag")
        for corrupted in (None, False, "garbage"):
            row = dict(flag_only, ml_top_flag=corrupted)
            entry = normalize_score_entry(row)
            self.assertTrue(entry["ml_top_decile"], corrupted)
            # 재 정규화 멱등성도 유지된다.
            self.assertEqual(normalize_score_entry(entry), entry)
            out = apply_ml_brake([flag_first],
                                 {"000001": row})[0]
            self.assertTrue(out["ml_brake"], corrupted)
            self.assertEqual(out["ml_score_status"], "top_decile")
            out = apply_ml_brake([item()], {"000001": row})[0]
            self.assertTrue(out["ml_brake"], corrupted)
            damaged = dict(flag_first, ml_top_flag=corrupted)
            out = apply_ml_brake([damaged])[0]
            self.assertTrue(out["ml_brake"], corrupted)
            self.assertEqual(out["ml_top_source"], "flag")
        # 정상 조합 flag=False+rank_top=True는 rank 출처다.
        rank_row = score(ml_top_flag=False, ml_score=None,
                         ml_percentile=None)
        entry = normalize_score_entry(rank_row)
        self.assertTrue(entry["ml_top_decile"])
        self.assertEqual(entry["ml_top_source"], "rank")
        # 정상 calm(flag=False+순위 정상+top False)은 해제된다.
        first = self._first_brake()
        out = apply_ml_brake(
            [first],
            {"000001": dict(self._calm(), ml_top_flag=False)})[0]
        self.assertEqual(out["ml_score_status"], "scored")
        self.assertFalse(out["ml_brake"])

    def test_n5_ml_fields_and_mismatch_error_preserved(self):
        first = self._first_brake()
        cm = apply_ml_brake([first], {"000001": self._calm(
            stock_code="000002", snapshot_date="2027-01-01")})[0]
        self.assertTrue(cm["ml_code_mismatch_error"])
        fields = ml_fields(cm)
        self.assertEqual(fields["ml_mismatch_snapshot_date"],
                         "2027-01-01")
        self.assertIn("ml_score_derived", fields)
        self.assertFalse(fields["ml_score_derived"])
        self.assertTrue(ml_fields(
            {"ml_score_derived": True})["ml_score_derived"])
        # 비ISO mismatch 날짜는 ISO로, 손상 날짜는 None으로
        # 기록하되 오류 표기는 남는다.
        self.assertEqual(ml_fields(
            {"ml_mismatch_snapshot_date": "20270101"})
            ["ml_mismatch_snapshot_date"], "2027-01-01")
        self.assertIsNone(ml_fields(
            {"ml_mismatch_snapshot_date": "garbage"})
            ["ml_mismatch_snapshot_date"])
        # 같은 날 정상 재적용에서 오류 표기가 사라지지 않는다.
        for rows in (None, {"000001": score()},
                     {"000001": self._calm()}):
            out = apply_ml_brake([cm], rows)[0]
            self.assertTrue(out["ml_code_mismatch_error"], rows)
            self.assertEqual(out["ml_mismatch_snapshot_date"],
                             "2027-01-01", rows)
        # 날짜가 바뀌면 그날 오류로 보지 않고 지운다.
        out = apply_ml_brake(
            [dict(cm, snapshot_date="2027-01-03")],
            {"000001": self._calm(snapshot_date="2027-01-03")})[0]
        self.assertFalse(out["ml_code_mismatch_error"])
        self.assertIsNone(out["ml_mismatch_snapshot_date"])

    def test_m2_date_class_selection_deterministic(self):
        dateless_top = score(snapshot_date=None)
        invalid_top = score(snapshot_date="2027-02-31")
        for rows in ([dateless_top, invalid_top],
                     [invalid_top, dateless_top]):
            out = apply_ml_brake([item()], {"000001": rows})[0]
            self.assertTrue(out["ml_brake"], rows)
            self.assertEqual(out["ml_score_status"], "top_decile")
        # 날짜 없음 > 다른 정상 날짜 > 손상 날짜.
        dateless_calm = self._calm(snapshot_date=None)
        other_top = score(snapshot_date="2027-01-03")
        for rows in ([dateless_calm, other_top],
                     [other_top, dateless_calm]):
            out = apply_ml_brake([item()], {"000001": rows})[0]
            self.assertEqual(out["ml_score_status"], "scored", rows)
            self.assertIsNone(out["ml_snapshot_date"], rows)
        invalid_calm = self._calm(snapshot_date="2027-02-31")
        for rows in ([other_top, invalid_calm],
                     [invalid_calm, other_top]):
            out = apply_ml_brake([item()], {"000001": rows})[0]
            self.assertEqual(out["ml_score_status"],
                             "snapshot_mismatch", rows)
            self.assertEqual(out["ml_snapshot_date"], "2027-01-03",
                             rows)
        # 항목 날짜 일치 정상 행이 날짜 없음 상위 행보다 먼저다.
        for rows in ([self._calm(), dateless_top],
                     [dateless_top, self._calm()]):
            out = apply_ml_brake([item()], {"000001": rows})[0]
            self.assertEqual(out["ml_score_status"], "scored", rows)

    def test_l2_inferred_cleared_by_real_date_score(self):
        dateless = apply_ml_brake(
            [item()], {"000001": score(snapshot_date=None)})[0]
        self.assertTrue(dateless["ml_snapshot_date_inferred"])
        out = apply_ml_brake([dateless], {"000001": score()})[0]
        self.assertTrue(out["ml_brake"])
        self.assertFalse(out["ml_snapshot_date_inferred"])
        out = apply_ml_brake([dateless],
                             {"000001": self._calm()})[0]
        self.assertFalse(out["ml_snapshot_date_inferred"])
        # 외부 행 없는 재적용에서는 inferred가 유지된다.
        out = apply_ml_brake([dateless])[0]
        self.assertTrue(out["ml_brake"])
        self.assertTrue(out["ml_snapshot_date_inferred"])


class Review5Fix20270102Test(unittest.TestCase):
    """v5 재검수 반영: H5 손상 날짜, M1 shadow 날짜 정규화,
    R1 상충 출처, R2 레거시 code_mismatch, R3/M3 오류 표기
    경계, M2 상충 표시. 클로드 높음 0·필수 0, 챗지피티
    높음 H5 1건·개장 전 필수 1건이었다."""

    def _calm(self, **kw):
        base = {"ml_top_decile": False, "ml_rank": 50,
                "ml_percentile": 50.0, "ml_score": 0.5}
        base.update(kw)
        return score(**base)

    def _first_brake(self):
        return apply_ml_brake([item()], {"000001": score()})[0]

    def test_h5_corrupted_dates_not_converted_to_valid(self):
        first = self._first_brake()
        for bad in ("2027-01-02X", "2027-01-02Tgarbage",
                    "2027-01-02 rubbish", "2027-01-02T25:65",
                    "2027-01-02T09:00:00garbage",
                    "2027-01-02T09:99",
                    "2027-01-02T09:00:00+99:99"):
            self.assertEqual(ml_brake._valid_date(bad), "", bad)
            entry = normalize_score_entry(
                self._calm(snapshot_date=bad))
            # 절단 없이 전체를 남겨 재정규화에서도 손상 날짜다.
            self.assertEqual(entry["snapshot_date"], bad, bad)
            self.assertEqual(
                normalize_score_entry(entry)["snapshot_date"],
                bad, bad)
            # 기존 브레이크는 손상 날짜 calm 행으로 풀리지 않는다.
            out = apply_ml_brake(
                [first], {"000001": self._calm(
                    snapshot_date=bad)})[0]
            self.assertTrue(out["ml_brake"], bad)
            self.assertEqual(out["ml_score_status"], "top_decile",
                             bad)
            # 신선 항목에서는 snapshot_mismatch다.
            fresh = apply_ml_brake(
                [item()], {"000001": self._calm(
                    snapshot_date=bad)})[0]
            self.assertEqual(fresh["ml_score_status"],
                             "snapshot_mismatch", bad)
            self.assertFalse(fresh["ml_brake"], bad)
        # 정상 표기는 계속 허용되고 해제 입증이 된다.
        for good in ("20270102", "2027/01/02", "2027.01.02",
                     "2027-1-2", "2027-01-02T09:00:00",
                     "2027-01-02T09:00:00+09:00",
                     "2027-01-02 09:00:00",
                     "2027-01-02T09:00:00.123Z"):
            self.assertEqual(ml_brake._valid_date(good),
                             "2027-01-02", good)
            out = apply_ml_brake(
                [first], {"000001": self._calm(
                    snapshot_date=good)})[0]
            self.assertEqual(out["ml_score_status"], "scored",
                             good)
            self.assertFalse(out["ml_brake"], good)

    def test_m1_shadow_date_normalization_unified(self):
        cases = [
            ({"ml_snapshot_date": "20270102",
              "snapshot_date": "2027-01-02"}, None),
            ({"ml_snapshot_date": "2027/01/02",
              "snapshot_date": "2027-01-02"}, None),
            ({"ml_snapshot_date": "2027-01-02X",
              "snapshot_date": "2027-01-02"},
             "snapshot_mismatch"),
            ({"ml_snapshot_date": "2027-01-02",
              "snapshot_date": "2027-01-02Tgarbage"},
             "snapshot_mismatch"),
            ({"ml_snapshot_date": "2027/01/03",
              "snapshot_date": "2027-01-02"},
             "snapshot_mismatch"),
            ({"ml_snapshot_date": None,
              "snapshot_date": "2027-01-02"}, None),
        ]
        for given, expected in cases:
            self.assertEqual(shadow._ml_score_rejected(given),
                             expected, given)
        # 프로필 재판정에서도 같은 정규화가 적용된다.
        first = self._first_brake()
        compact = dict(first, ml_snapshot_date="20270102")
        out = shadow._apply_profile_ml(compact, enabled=True)
        self.assertTrue(out["ml_brake"])
        corrupted = dict(first, ml_snapshot_date="2027-01-02X")
        out = shadow._apply_profile_ml(corrupted, enabled=True)
        self.assertFalse(out["ml_brake"])
        self.assertEqual(out["ml_score_status"],
                         "snapshot_mismatch")

    def test_r1_m2_conflict_source_inherited_and_marked(self):
        for declared_source in ("rank", "flag", "flag+rank"):
            row = self._calm(ml_top_decile=True,
                             ml_top_flag=False,
                             ml_top_source=declared_source)
            entry = normalize_score_entry(row)
            self.assertTrue(entry["ml_top_decile"],
                            declared_source)
            # 상충 행 출처는 항상 inherited다(순위 복원 통계
            # 오염 방지). 멱등성도 유지된다.
            self.assertEqual(entry["ml_top_source"], "inherited",
                             declared_source)
            self.assertTrue(entry["ml_top_conflict"],
                            declared_source)
            self.assertEqual(normalize_score_entry(entry), entry)
            out = apply_ml_brake([item()], {"000001": row})[0]
            self.assertTrue(out["ml_brake"], declared_source)
            self.assertEqual(out["ml_top_source"], "inherited",
                             declared_source)
            self.assertTrue(out["ml_top_conflict"],
                            declared_source)
            self.assertTrue(
                ml_fields(out)["ml_top_conflict"],
                declared_source)
            # 재적용에서도 상충 표시가 유지되고, 입증된 calm
            # 으로 풀리면 사라진다.
            again = apply_ml_brake([out])[0]
            self.assertTrue(again["ml_top_conflict"],
                            declared_source)
            released = apply_ml_brake(
                [out], {"000001": self._calm()})[0]
            self.assertFalse(released["ml_brake"],
                             declared_source)
            self.assertFalse(released["ml_top_conflict"],
                             declared_source)
            self.assertFalse(
                ml_fields(released)["ml_top_conflict"],
                declared_source)
        # 순위 전용 정상 행은 rank 출처를 유지하고 상충이 아니다.
        rank_only = score(ml_top_flag=False, ml_score=None,
                          ml_percentile=None)
        entry = normalize_score_entry(rank_only)
        self.assertEqual(entry["ml_top_source"], "rank")
        self.assertFalse(entry["ml_top_conflict"])
        self.assertEqual(normalize_score_entry(entry), entry)
        # 플래그 정상 행도 상충이 아니다.
        entry = normalize_score_entry(score())
        self.assertFalse(entry["ml_top_conflict"])

    def test_r2_legacy_embedded_other_code_is_code_mismatch(self):
        legacy = item(
            ml_brake=True, ml_top_decile=True, ml_percentile=99.0,
            ml_score=0.99, ml_rank=1, ml_pass_count=100,
            ml_score_stock_code="000002",
            ml_snapshot_date="2027-01-02")
        out = apply_ml_brake([legacy])[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_score_status"], "code_mismatch")
        self.assertEqual(out["ml_brake_reason"], "code_mismatch")
        self.assertEqual(out["ml_score_stock_code"], "000002")
        self.assertTrue(out["ml_code_mismatch_error"])
        self.assertEqual(out["ml_code_mismatch_error_date"],
                         "2027-01-02")
        # 다음 날에는 상속이 만료되고 오류 표기도 지워진다.
        next_day = apply_ml_brake(
            [dict(out, snapshot_date="2027-01-03")])[0]
        self.assertFalse(next_day["ml_brake"])
        self.assertEqual(next_day["ml_score_status"],
                         "snapshot_mismatch")
        self.assertFalse(next_day["ml_code_mismatch_error"])
        # 같은 종목 레거시는 top_decile 그대로다.
        same = apply_ml_brake([dict(
            legacy, ml_score_stock_code="000001")])[0]
        self.assertEqual(same["ml_score_status"], "top_decile")

    def test_r3_m3_error_mark_expires_by_error_date(self):
        first = self._first_brake()
        cm = apply_ml_brake([first], {"000001": self._calm(
            stock_code="000002", snapshot_date="2027-01-01")})[0]
        self.assertTrue(cm["ml_code_mismatch_error"])
        self.assertEqual(cm["ml_code_mismatch_error_date"],
                         "2027-01-02")
        self.assertEqual(
            ml_fields(cm)["ml_code_mismatch_error_date"],
            "2027-01-02")
        # 같은 날 정상 재적용에서는 보존된다.
        same_day = apply_ml_brake([cm])[0]
        self.assertTrue(same_day["ml_code_mismatch_error"])
        released = apply_ml_brake(
            [cm], {"000001": self._calm()})[0]
        self.assertTrue(released["ml_code_mismatch_error"])
        # 날짜 없는 행 경유로 ml_snapshot_date가 지워져도
        # 오류 날짜가 남아 다음 날 소거된다.
        via_dateless = apply_ml_brake(
            [released],
            {"000001": self._calm(snapshot_date=None)})[0]
        self.assertTrue(via_dateless["ml_code_mismatch_error"])
        self.assertIsNone(via_dateless["ml_snapshot_date"])
        next_day = apply_ml_brake(
            [dict(via_dateless, snapshot_date="2027-01-03")],
            {"000001": self._calm(
                snapshot_date="2027-01-03")})[0]
        self.assertFalse(next_day["ml_code_mismatch_error"])
        self.assertIsNone(
            next_day["ml_code_mismatch_error_date"])
        self.assertIsNone(next_day["ml_mismatch_snapshot_date"])
        # 달력에 없는 항목 날짜를 거치면 같은 날로 입증할 수
        # 없어 소거되고, 다음 날에도 남지 않는다.
        via_invalid = apply_ml_brake(
            [dict(released, snapshot_date="2027-02-31")],
            {"000001": self._calm(
                snapshot_date="2027-02-31")})[0]
        self.assertFalse(via_invalid["ml_code_mismatch_error"])
        next_day2 = apply_ml_brake(
            [dict(via_invalid, snapshot_date="2027-01-03")],
            {"000001": self._calm(
                snapshot_date="2027-01-03")})[0]
        self.assertFalse(next_day2["ml_code_mismatch_error"])
        # 오류 날짜 필드 없는 레거시: 이전 점수 날짜가 항목
        # 날짜와 같을 때만 이어받고, 아니면 소거된다.
        legacy = dict(released)
        legacy.pop("ml_code_mismatch_error_date", None)
        out = apply_ml_brake([legacy])[0]
        self.assertTrue(out["ml_code_mismatch_error"])
        self.assertEqual(out["ml_code_mismatch_error_date"],
                         "2027-01-02")
        legacy_dateless = dict(legacy, ml_snapshot_date=None,
                               snapshot_date="2027-01-03")
        out = apply_ml_brake(
            [legacy_dateless],
            {"000001": self._calm(
                snapshot_date="2027-01-03")})[0]
        self.assertFalse(out["ml_code_mismatch_error"])


class Review6Fix20270102Test(unittest.TestCase):
    """v6 재검수 반영: H5 잔여 개행 우회, D1 datetime64,
    D2 NaT/NaN, D3 오류 표기 유지, D5/M2 레거시 분리,
    M1 비활성 경유 상충 보존, D6 기록 길이 제한.
    클로드 높음 0·필수 0(조건부), 챗지피티 높음 H5 잔여
    1건·필수 1건이었다."""

    def _calm(self, **kw):
        base = {"ml_top_decile": False, "ml_rank": 50,
                "ml_percentile": 50.0, "ml_score": 0.5}
        base.update(kw)
        return score(**base)

    def _first_brake(self):
        return apply_ml_brake([item()], {"000001": score()})[0]

    def test_h5_residual_internal_whitespace_rejected(self):
        first = self._first_brake()
        for bad in ("2027-01-02\nT09:00", "2027-01-02\n 09:00",
                    "2027-01-02\rT09:00", "2027-01-02\tT09:00",
                    "2027-01-02\n09:00", "20270102\nT09:00",
                    "2027-01-02 T09:00", "2027-01-02  09:00",
                    "2027-01-02T09:00\t+09:00",
                    "2027-01-02T09:00\n+09:00"):
            self.assertEqual(ml_brake._valid_date(bad), "", bad)
            out = apply_ml_brake(
                [first], {"000001": self._calm(
                    snapshot_date=bad)})[0]
            self.assertTrue(out["ml_brake"], bad)
            self.assertEqual(out["ml_score_status"], "top_decile",
                             bad)
            fresh = apply_ml_brake(
                [item()], {"000001": self._calm(
                    snapshot_date=bad)})[0]
            self.assertEqual(fresh["ml_score_status"],
                             "snapshot_mismatch", bad)
        # 앞뒤 공백은 기존 정규화대로 벗긴다(내부 공백만 거부).
        self.assertEqual(ml_brake._valid_date(" 2027-01-02 "),
                         "2027-01-02")
        self.assertEqual(
            ml_brake._valid_date("2027-01-02T09:00:00+09:00"),
            "2027-01-02")

    def test_d1_numpy_datetime64_dates(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy 없음")
        for val in (np.datetime64("2027-01-02"),
                    np.datetime64("2027-01-02T09:00"),
                    np.datetime64(
                        "2027-01-02T09:00:00.123456789")):
            self.assertEqual(ml_brake._valid_date(val),
                             "2027-01-02", val)
            self.assertTrue(ml_brake._date_present(val), val)
            self.assertEqual(ml_brake._record_date(val),
                             "2027-01-02", val)
            out = apply_ml_brake([item(snapshot_date=val)],
                                 {"000001": score()})[0]
            self.assertEqual(out["ml_score_status"], "top_decile",
                             val)
            self.assertTrue(out["ml_brake"], val)
        # 점수 날짜 datetime64도 정규화되고, 정상 calm이면
        # 해제 입증이 된다.
        out = apply_ml_brake([item()], {"000001": score(
            snapshot_date=np.datetime64("2027-01-02"))})[0]
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_snapshot_date"], "2027-01-02")
        out = apply_ml_brake([self._first_brake()],
                             {"000001": self._calm(
                                 snapshot_date=np.datetime64(
                                     "2027-01-02"))})[0]
        self.assertEqual(out["ml_score_status"], "scored")
        # 다른 날짜는 mismatch, 월 단위 정밀도는 손상 날짜다.
        out = apply_ml_brake(
            [item(snapshot_date=np.datetime64("2027-01-03"))],
            {"000001": score()})[0]
        self.assertEqual(out["ml_score_status"],
                         "snapshot_mismatch")
        self.assertEqual(
            ml_brake._valid_date(np.datetime64("2027-01")), "")
        # numpy import 없이 타입명/모듈로 판정한다. 동명 가짜
        # 타입(다른 모듈)은 받지 않는다.
        fake = type("datetime64", (), {
            "__module__": "numpy",
            "__str__": lambda self: "2027-01-02"})()
        self.assertEqual(ml_brake._valid_date(fake), "2027-01-02")
        fake_other = type("datetime64", (), {
            "__module__": "not_numpy",
            "__str__": lambda self: "2027-01-02"})()
        self.assertEqual(ml_brake._valid_date(fake_other), "")

    def test_d2_nat_nan_are_missing_not_valid(self):
        from decimal import Decimal
        missing = [float("nan"), Decimal("NaN")]
        try:
            import numpy as np
            missing.append(np.datetime64("NaT"))
            missing.append(np.float64("nan"))
        except ImportError:
            pass
        try:
            import pandas as pd
            missing.extend([pd.NaT, pd.NA])
        except ImportError:
            pass
        for val in missing:
            self.assertEqual(ml_brake._valid_date(val), "", val)
            self.assertFalse(ml_brake._date_present(val), val)
            self.assertIsNone(ml_brake._record_date(val), val)
            # 항목 날짜 결측은 한쪽 누락 허용 규칙을 따라
            # 브레이크가 풀리지 않는다.
            out = apply_ml_brake([item(snapshot_date=val)],
                                 {"000001": score()})[0]
            self.assertTrue(out["ml_brake"], val)
        # 문자열 "NaT"/"nan"은 결측이 아니라 손상 표기다.
        for text in ("NaT", "nan"):
            self.assertEqual(ml_brake._valid_date(text), "", text)
            self.assertTrue(ml_brake._date_present(text), text)
            out = apply_ml_brake(
                [self._first_brake()],
                {"000001": self._calm(snapshot_date=text)})[0]
            self.assertTrue(out["ml_brake"], text)

    def test_d3_error_mark_kept_while_code_mismatch_kept(self):
        cm = apply_ml_brake([item()], {"000001": self._calm(
            stock_code="000002")})[0]
        self.assertEqual(cm["ml_score_status"], "code_mismatch")
        self.assertTrue(cm["ml_code_mismatch_error"])
        for bad_item_date in ("2027-02-31", "2027-01-02X", None):
            out = apply_ml_brake(
                [dict(cm, snapshot_date=bad_item_date)])[0]
            self.assertEqual(out["ml_score_status"],
                             "code_mismatch", bad_item_date)
            self.assertTrue(out["ml_brake"], bad_item_date)
            self.assertTrue(out["ml_code_mismatch_error"],
                            bad_item_date)
            self.assertEqual(
                out["ml_code_mismatch_error_date"], "2027-01-02",
                bad_item_date)
            self.assertEqual(out["ml_mismatch_snapshot_date"],
                             "2027-01-02", bad_item_date)
        # 날짜가 실제로 바뀌어 상속이 만료되면 표기도 지워진다.
        next_day = apply_ml_brake(
            [dict(cm, snapshot_date="2027-01-03")])[0]
        self.assertEqual(next_day["ml_score_status"],
                         "snapshot_mismatch")
        self.assertFalse(next_day["ml_code_mismatch_error"])

    def test_d5_m2_legacy_other_code_separated(self):
        top_fields = {"ml_top_decile": True, "ml_percentile": 99.0,
                      "ml_score": 0.99, "ml_rank": 1,
                      "ml_pass_count": 100}
        calm_fields = {"ml_top_decile": False,
                       "ml_percentile": 50.0, "ml_score": 0.5,
                       "ml_rank": 50, "ml_pass_count": 100}
        for declared in (True, False, None, "absent"):
            legacy = item(ml_score_stock_code="000002",
                          ml_snapshot_date="2027-01-02",
                          **top_fields)
            if declared != "absent":
                legacy["ml_brake"] = declared
            out = apply_ml_brake([legacy])[0]
            # 상위 근거면 선언 유무와 무관하게 code_mismatch다.
            self.assertEqual(out["ml_score_status"],
                             "code_mismatch", declared)
            self.assertTrue(out["ml_brake"], declared)
            self.assertTrue(out["ml_code_mismatch_error"],
                            declared)
            legacy = item(ml_score_stock_code="000002",
                          ml_snapshot_date="2027-01-02",
                          **calm_fields)
            if declared != "absent":
                legacy["ml_brake"] = declared
            out = apply_ml_brake([legacy])[0]
            if declared is True:
                self.assertEqual(out["ml_score_status"],
                                 "code_mismatch", declared)
                self.assertTrue(out["ml_brake"], declared)
            else:
                # 다른 종목 점수 필드를 버리고 missing이다.
                self.assertEqual(out["ml_score_status"],
                                 "missing", declared)
                self.assertFalse(out["ml_brake"], declared)
                self.assertIsNone(out["ml_score"], declared)
                self.assertIsNone(out["ml_percentile"], declared)
                self.assertIsNone(out["ml_rank"], declared)
                self.assertIsNone(out["ml_pass_count"], declared)
                self.assertFalse(out["ml_top_decile"], declared)
                self.assertIsNone(out["ml_score_stock_code"],
                                  declared)
                self.assertIsNone(out["ml_snapshot_date"],
                                  declared)
                self.assertTrue(out["ml_code_mismatch_error"],
                                declared)
        # 외부 행이 있으면 외부 행이 판정한다.
        legacy = item(ml_brake=False, ml_score_stock_code="000002",
                      ml_snapshot_date="2027-01-02", **calm_fields)
        out = apply_ml_brake([legacy],
                             {"000001": self._calm()})[0]
        self.assertEqual(out["ml_score_status"], "scored")
        self.assertEqual(out["ml_score"], 0.5)
        legacy = item(ml_score_stock_code="000002",
                      ml_snapshot_date="2027-01-02", **top_fields)
        out = apply_ml_brake([legacy],
                             {"000001": self._calm()})[0]
        self.assertEqual(out["ml_score_status"], "scored")
        self.assertFalse(out["ml_brake"])
        # 날짜가 바뀐 레거시 상위 행은 브레이크를 다시 세우지
        # 않고 버려진다.
        legacy = item(snapshot_date="2027-01-03",
                      ml_score_stock_code="000002",
                      ml_snapshot_date="2027-01-02", **top_fields)
        out = apply_ml_brake([legacy])[0]
        self.assertEqual(out["ml_score_status"], "missing")
        self.assertFalse(out["ml_brake"])
        self.assertIsNone(out["ml_score"])

    def test_m1_conflict_kept_through_disabled_profile(self):
        conflict_row = self._calm(ml_top_decile=True,
                                  ml_top_flag=False,
                                  ml_top_source="rank")
        conf = apply_ml_brake([item()],
                              {"000001": conflict_row})[0]
        self.assertTrue(conf["ml_top_conflict"])
        off = apply_ml_brake([conf], enabled=False)[0]
        self.assertEqual(off["ml_score_status"], "disabled")
        self.assertFalse(off["ml_brake"])
        self.assertTrue(off["ml_top_conflict"])
        self.assertTrue(ml_fields(off)["ml_top_conflict"])
        on = apply_ml_brake([off], enabled=True)[0]
        self.assertEqual(on["ml_score_status"], "top_decile")
        self.assertTrue(on["ml_brake"])
        self.assertTrue(on["ml_top_conflict"])
        # ml_fields 기록을 거쳐도 보존된다.
        recorded = dict(off)
        recorded.update(ml_fields(off))
        on = apply_ml_brake([recorded], enabled=True)[0]
        self.assertTrue(on["ml_top_conflict"])
        # shadow 프로필 경유도 같다.
        shadow_off = shadow._apply_profile_ml(conf, enabled=False)
        self.assertTrue(shadow_off["ml_top_conflict"])
        shadow_on = shadow._apply_profile_ml(shadow_off,
                                             enabled=True)
        self.assertTrue(shadow_on["ml_brake"])
        self.assertTrue(shadow_on["ml_top_conflict"])
        # 입증된 calm으로 풀리면 상충 표시도 사라진다.
        released = apply_ml_brake(
            [conf], {"000001": self._calm()}, enabled=False)[0]
        self.assertFalse(released["ml_top_conflict"])
        # 날짜가 바뀌어 만료된 disabled에서는 보존하지 않는다.
        expired = apply_ml_brake(
            [dict(conf, snapshot_date="2027-01-03")],
            enabled=False)[0]
        self.assertFalse(expired["ml_top_conflict"])
        on = apply_ml_brake([expired], enabled=True)[0]
        self.assertEqual(on["ml_score_status"],
                         "snapshot_mismatch")
        self.assertFalse(on["ml_top_conflict"])

    def test_d6_record_date_length_limit(self):
        for bad in ("2027-01-02X" + "A" * 200,
                    "2027-01-02" + " " * 54 + "X",
                    "X" * 5000,
                    "2027-01-02T09:00:00" + "9" * 100):
            rec = ml_brake._record_date(bad)
            self.assertLessEqual(len(rec), 64, bad[:30])
            # 제한된 기록은 유효 문법과 일치할 수 없다.
            self.assertEqual(ml_brake._valid_date(rec), "", rec)
            entry = normalize_score_entry(
                self._calm(snapshot_date=bad))
            self.assertLessEqual(len(entry["snapshot_date"]), 64)
            self.assertEqual(
                ml_brake._valid_date(entry["snapshot_date"]), "")
        # 짧은 손상 날짜와 정상 날짜는 그대로다.
        self.assertEqual(ml_brake._record_date("2027-01-02X"),
                         "2027-01-02X")
        self.assertEqual(ml_brake._record_date("20270102"),
                         "2027-01-02")


if __name__ == "__main__":
    unittest.main()
