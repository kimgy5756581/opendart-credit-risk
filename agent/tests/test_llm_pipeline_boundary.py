"""llm_warning_pipeline 경계 감사(2027-01-01) 회귀 테스트."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from disclosure_check import _normalize_llm_warning_entries  # noqa: E402
from llm_warning_pipeline import collect, collect_codes, synthesize  # noqa: E402

TODAY = date(2027, 1, 1)


def frag(**kw):
    base = {"ts": "2027-01-01T08:50:00+09:00", "stock_code": "005930",
            "action": "raise_warning", "warning_from": 0, "warning_to": 1,
            "cited_rcept_no": "20261230000001", "judgment": "위험 신호"}
    base.update(kw)
    return base


def synth(lines):
    with tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False) as f:
        f.write("\n".join(lines))
        path = f.name
    try:
        return synthesize(path, today=TODAY)
    finally:
        os.unlink(path)


class SynthesizeBoundaryTest(unittest.TestCase):
    def test_non_dict_fragment_rejected_not_crash(self):
        for line in ["123", '["x"]', '"str"', "null", "true"]:
            result = synth([line, json.dumps(frag())])
            self.assertEqual(result["accepted"], 1, line)

    def test_bool_float_warning_rejected(self):
        for wf, wt in [(False, True), (0.0, 1.0), (0, 1.0)]:
            result = synth([json.dumps(frag(warning_from=wf,
                                            warning_to=wt))])
            self.assertEqual(result["accepted"], 0)

    def test_ts_required_and_parseable(self):
        no_ts = frag()
        del no_ts["ts"]
        for item in [no_ts, frag(ts="2027-01-01garbage"),
                     frag(ts="2027-01-01T99:99")]:
            self.assertEqual(synth([json.dumps(item)])["accepted"], 0)

    def test_unicode_digits_rejected(self):
        result = synth([json.dumps(
            frag(stock_code="٠٠٥٩٣٠"), ensure_ascii=False)])
        self.assertEqual(result["accepted"], 0)

    def test_reason_must_be_str_and_single_line(self):
        self.assertEqual(
            synth([json.dumps(frag(judgment={"a": 1}))])["accepted"], 0)
        result = synth([json.dumps(frag(judgment="ok\n## 가짜"))])
        reason = result["payload"]["warnings"]["005930"]["reason"]
        self.assertNotIn("\n", reason)

    def test_missing_fragments_flagged(self):
        result = synthesize("/nonexistent/fragments.jsonl", today=TODAY)
        self.assertTrue(result["fragments_missing"])
        self.assertEqual(result["payload"]["warnings"], {})


class CollectBoundaryTest(unittest.TestCase):
    def test_malformed_private_and_plan_no_crash(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "portfolio_private.json"),
                      "w") as f:
                json.dump(["not", "dict"], f)
            with open(os.path.join(d, "plan-2027-01-01.json"), "w") as f:
                json.dump({"items": "x"}, f)
            self.assertEqual(collect_codes(d), {})

    def test_malformed_events_no_crash(self):
        result = collect(today=TODAY, codes={"005930": "holding"},
                         fetch=lambda codes, today=None: ["notdict"])
        self.assertEqual(len(result["candidates"]), 1)
        result = collect(today=TODAY, codes={"005930": "holding"},
                         fetch=lambda codes, today=None: None)
        self.assertIsNotNone(result["collect_error"])


class NormalizeBoundaryTest(unittest.TestCase):
    ENTRY = {"warning": 1, "cited_rcept_no": "20261230000001"}

    def test_dateless_and_old_format_rejected(self):
        self.assertEqual(_normalize_llm_warning_entries(
            {"warnings": {"005930": self.ENTRY}}, TODAY), {})
        self.assertEqual(_normalize_llm_warning_entries(
            {"date": "2026-12-01", "005930": self.ENTRY}, TODAY), {})
        self.assertEqual(_normalize_llm_warning_entries(
            [dict(self.ENTRY, stock_code="005930")], TODAY), {})

    def test_today_format_accepted(self):
        out = _normalize_llm_warning_entries(
            {"date": "2027-01-01", "warnings": {"005930": self.ENTRY}},
            TODAY)
        self.assertEqual(out, {"005930": self.ENTRY})


if __name__ == "__main__":
    unittest.main()


class ReviewFixTest(unittest.TestCase):
    def test_trailing_newline_code_rejected(self):
        result = synth([json.dumps(frag(stock_code="005930\n"))])
        self.assertEqual(result["accepted"], 0)

    def test_non_utf8_fragments_flagged_missing(self):
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".jsonl", delete=False) as f:
            f.write(b"\xff\xfe invalid")
            path = f.name
        try:
            result = synthesize(path, today=TODAY)
        finally:
            os.unlink(path)
        # 줄 단위 격리: 파일 부재가 아니라 거부로 기록되고
        # 완료 근거가 없어 오늘 경고 덮어쓰기 보호가 걸린다.
        self.assertFalse(result["fragments_missing"])
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["usable_fragments"], 0)
        self.assertEqual(len(result["rejected"]), 1)

    def test_date_junk_rejected(self):
        self.assertEqual(_normalize_llm_warning_entries(
            {"date": "2027-01-01junk",
             "warnings": {"005930": {"warning": 1}}}, TODAY), {})

    def test_engine_strict_int(self):
        from disclosure_check import _apply_llm_level
        assessment = {"warning": 0, "rule_warning": 0,
                      "events": [{"rcept_no": "20261230000001"}]}
        for bad in [2.9, "2", float("inf")]:
            out = _apply_llm_level(dict(assessment), bad,
                                   "20261230000001")
            self.assertEqual(out["warning"], 0, bad)
            self.assertIn("llm_uplift_rejected", out)

    def test_no_completion_evidence_counts(self):
        result = synth([json.dumps(frag(cited_rcept_no=""))])
        self.assertEqual(result["usable_fragments"], 0)
        result = synth([json.dumps(frag(action="watch"))])
        self.assertEqual(result["usable_fragments"], 1)


class ReviewFix2Test(unittest.TestCase):
    def test_usable_requires_code_and_today_ts(self):
        for item in [{}, frag(action="watch", ts="2026-12-31T08:50:00+09:00"),
                     frag(action="Raise_warning"), frag(action="watch",
                     stock_code="bad")]:
            result = synth([json.dumps(item)])
            self.assertEqual(result["usable_fragments"], 0, item)
        result = synth([json.dumps(frag(action="watch"))])
        self.assertEqual(result["usable_fragments"], 1)

    def test_non_utf8_line_isolated(self):
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".jsonl", delete=False) as f:
            f.write(json.dumps(frag()).encode() + b"\n\xff\xfe\n")
            path = f.name
        try:
            result = synthesize(path, today=TODAY)
        finally:
            os.unlink(path)
        self.assertEqual(result["accepted"], 1)
        self.assertFalse(result["fragments_missing"])
