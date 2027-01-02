import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
from audit_opinions import (  # noqa: E402
    classify_opinion,
    is_clean_label,
    load_collection_jsonl_with_stats,
    parse_audit_rows,
    upsert_audit_opinion,
)


def _row(period, opinion):
    return {"bsns_year": period, "adt_opinion": opinion}


class ParseBoundaryTest(unittest.TestCase):
    def test_prior_period_only_is_none(self):
        self.assertIsNone(parse_audit_rows([_row("제56기 (전기)", "적정")]))
        self.assertIsNone(
            parse_audit_rows([_row("제55기 (전전기)", "의견거절")]))

    def test_unmarked_rows_not_mixed_with_explicit_period(self):
        # 명확한 기간 행이 있으면 기간 불명 행을 당기로 섞지 않는다.
        self.assertIsNone(parse_audit_rows([
            _row("제56기 (전기)", "의견거절"), _row("", "적정")]))
        parsed = parse_audit_rows([_row("", "적정")])
        self.assertEqual(parsed["opinion_class"], "clean")

    def test_non_dict_and_non_string_period_do_not_crash(self):
        self.assertIsNone(parse_audit_rows(["x"]))
        self.assertIsNone(parse_audit_rows("x"))
        parsed = parse_audit_rows([{"bsns_year": 2025,
                                    "adt_opinion": "적정"}])
        self.assertEqual(parsed["opinion_class"], "clean")


class ClassifyBoundaryTest(unittest.TestCase):
    def test_negated_mentions(self):
        self.assertEqual(
            classify_opinion(["의견거절은 아니나 한정의견"]), "qualified")
        self.assertEqual(classify_opinion(["한정이 아닌 적정의견"]), "clean")

    def test_negated_clean_sentences(self):
        self.assertEqual(
            classify_opinion(
                ["재무제표는 공정하게 표시하고 있지 않습니다"]), "adverse")
        self.assertEqual(classify_opinion(["적정하지 않다"]), "other")


class LoadJsonlBoundaryTest(unittest.TestCase):
    def _write(self, records):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8")
        for record in records:
            if isinstance(record, str):
                handle.write(record + "\n")
            else:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _record(self, corp, year, opinion, status="000"):
        return {"status": status, "corp_code": corp, "req_year": year,
                "rows": [_row("제1기 (당기)", opinion)]}

    def test_later_other_does_not_erase_block(self):
        path = self._write([
            self._record("00000001", 2025, "의견거절"),
            self._record("00000001", 2025, ""),
            self._record("00000002", 2025, "적정", status="013"),
        ])
        opinions, stats = load_collection_jsonl_with_stats(path)
        self.assertEqual(
            opinions[("00000001", 2025)]["opinion_class"], "disclaimer")
        self.assertEqual(stats["block_kept_over_other"], 1)
        self.assertEqual(stats["skipped_status"], 1)

    def test_bad_line_and_bad_key_name_the_line(self):
        path = self._write([self._record("00000001", 2025, "적정"),
                            "{broken"])
        with self.assertRaisesRegex(ValueError, ":2 "):
            load_collection_jsonl_with_stats(path)
        path = self._write([self._record("00000001", 2025.9, "적정")])
        with self.assertRaisesRegex(ValueError, ":1 "):
            load_collection_jsonl_with_stats(path)
        path = self._write([self._record("", True, "적정")])
        with self.assertRaises(ValueError):
            load_collection_jsonl_with_stats(path)


class ClaudeReviewBoundaryTest(unittest.TestCase):
    def test_adverse_and_disclaimer_sentence_variants(self):
        for raw in ("공정하게 표시하고 있지 아니합니다",
                    "공정하게 표시되어 있지 않습니다",
                    "공정하게 표시되지 않았습니다"):
            self.assertEqual(classify_opinion([raw]), "adverse", raw)
        self.assertEqual(
            classify_opinion(["의견을 표명하지 않습니다"]), "disclaimer")
        # 못 잡은 부정 변형은 clean으로 새지 않는다.
        self.assertEqual(
            classify_opinion(["공정하다고 볼 수 없지 않으나"]), "other")

    def test_numeric_year_rows_take_latest_only(self):
        parsed = parse_audit_rows([
            _row("2025", "적정"), _row("2023", "의견거절")])
        self.assertEqual(parsed["opinion_class"], "clean")

    def test_spaced_period_and_non_dict_row_mixed(self):
        parsed = parse_audit_rows([
            _row("제57기 (당 기)", "의견거절"), None,
            _row("제56기 (전기)", "적정")])
        self.assertEqual(parsed["opinion_class"], "disclaimer")


class ChatGptReviewBoundaryTest(unittest.TestCase):
    def test_negation_and_disclaimer_variants(self):
        self.assertEqual(classify_opinion(["의견거절이 아닙니다"]), "other")
        self.assertEqual(
            classify_opinion(["의견을 표명할 수 없습니다"]), "disclaimer")
        self.assertEqual(
            classify_opinion(
                ["공정하게 표시하고 있다고 볼 수 없습니다"]), "adverse")
        # 행 경계를 넘어 부정문이 만들어지지 않는다.
        self.assertEqual(classify_opinion(["의견거절", "아니오"]),
                         "disclaimer")

    def test_numeric_year_mismatch_is_none(self):
        self.assertIsNone(parse_audit_rows(
            [_row(2024, "의견거절")], expected_year=2025))


class V2ReviewBoundaryTest(unittest.TestCase):
    def test_mixed_period_rows(self):
        self.assertIsNone(parse_audit_rows(
            [_row("2024", "적정"), _row("", "")], expected_year=2025))
        parsed = parse_audit_rows(
            [_row("제57기 (당기)", "적정"), _row("2025", "의견거절")],
            expected_year=2025)
        self.assertEqual(parsed["opinion_class"], "disclaimer")

    def test_mot_negation_variants(self):
        self.assertEqual(
            classify_opinion(["공정하게 표시하고 있지 못합니다"]),
            "adverse")
        self.assertEqual(
            classify_opinion(["의견을 표명하지 못하였습니다"]),
            "disclaimer")

    def test_jsonl_block_conflict_and_corp_mismatch(self):
        loader = LoadJsonlBoundaryTest()
        loader.setUp = lambda: None
        path = loader._write([
            loader._record("00000001", 2025, "의견거절"),
            loader._record("00000001", 2025, "적정"),
        ])
        self.addCleanup(lambda: None)
        opinions, stats = load_collection_jsonl_with_stats(path)
        self.assertEqual(
            opinions[("00000001", 2025)]["opinion_class"], "disclaimer")
        self.assertEqual(stats["block_conflict_kept"], 1)
        bad = loader._record("00000001", 2025, "적정")
        bad["rows"][0]["corp_code"] = "99999999"
        path = loader._write([bad])
        with self.assertRaisesRegex(ValueError, "corp_code 불일치"):
            load_collection_jsonl_with_stats(path)


class V3ReviewBoundaryTest(unittest.TestCase):
    def test_negation_safety_net_variants(self):
        for raw in ("공정하게 표시하지 못하고 있습니다",
                    "공정하게 표시된 것이 아닙니다",
                    "공정한 표시가 아님", "적정하지 못함"):
            self.assertEqual(classify_opinion([raw]), "other", raw)
        self.assertEqual(
            classify_opinion(["공정하다고 볼 수 없습니다"]), "adverse")
        self.assertEqual(
            classify_opinion(["적정(특이사항 없음)"]), "clean")


class V4ReviewBoundaryTest(unittest.TestCase):
    def test_rcept_no_format_and_oldest_wins(self):
        parsed = parse_audit_rows([
            {"bsns_year": "제57기 (당기)", "adt_opinion": "",
             "rcept_no": "20260302000001"},
            {"bsns_year": "제57기 (당기)", "adt_opinion": "적정",
             "rcept_no": "20260301000001"},
        ])
        self.assertEqual(parsed["rcept_no"], "20260301000001")
        parsed = parse_audit_rows([
            {"bsns_year": "제57기 (당기)", "adt_opinion": "적정",
             "rcept_no": "9"}])
        self.assertIsNone(parsed["rcept_no"])
        self.assertEqual(
            classify_opinion(["공정하게 표시할 수 없습니다"]), "adverse")


class CleanLabelTest(unittest.TestCase):
    def test_label_vs_sentence(self):
        for raw in ("적정", "적정의견", "별도 : 적정 | 연결 : 적정",
                    "적정(특이사항 없음)"):
            self.assertTrue(is_clean_label(raw), raw)
        for raw in ("공정하다고 할 수 없습니다",
                    "재무제표는 공정하게 표시하고 있습니다", ""):
            self.assertFalse(is_clean_label(raw), raw)


class DecidingRowRceptTest(unittest.TestCase):
    def test_deciding_rows_only(self):
        parsed = parse_audit_rows([
            {"bsns_year": "당기", "adt_opinion": "의견거절",
             "rcept_no": "20260303000001"},
            {"bsns_year": "당기", "adt_opinion": "",
             "rcept_no": "20260301000001"}])
        self.assertEqual(parsed["rcept_no"], "20260303000001")
        parsed = parse_audit_rows([
            {"bsns_year": "당기", "adt_opinion": "의견거절",
             "rcept_no": "20260303000001"},
            {"bsns_year": "당기", "adt_opinion": "의견거절",
             "rcept_no": "20260501000001"}])
        self.assertEqual(parsed["rcept_no"], "20260501000001")
        parsed = parse_audit_rows([
            {"bsns_year": "당기", "adt_opinion": "",
             "rcept_no": "20260303000001"},
            {"bsns_year": "당기", "adt_opinion": "적정"}])
        self.assertIsNone(parsed["rcept_no"])


class UpsertBoundaryTest(unittest.TestCase):
    def test_invalid_key_or_class_rejected_before_db(self):
        parsed = {"opinion_class": "clean"}
        with self.assertRaises(ValueError):
            upsert_audit_opinion(None, "123", 2025, parsed)
        with self.assertRaises(ValueError):
            upsert_audit_opinion(None, "00000001", True, parsed)
        with self.assertRaises(ValueError):
            upsert_audit_opinion(
                None, "00000001", 2025, {"opinion_class": "bogus"})


if __name__ == "__main__":
    unittest.main()
