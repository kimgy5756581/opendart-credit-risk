import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from candidates import (  # noqa: E402
    build_candidates, normalize_prior_new_selections, normalize_stock_code)


def base(n=20, snap="2027-01-01"):
    rows, market, disc, short = {}, {}, {}, {}
    for i in range(n):
        c = f"{i + 1:06d}"
        rows[c] = {"stock_code": c, "corp_name": c, "band": "safe",
                   "z2": 20 - i * .1, "prev_z2": 19 - i * .1,
                   "snapshot_date": snap, "operating_profit": 100,
                   "prev_operating_profit": 90, "revenue": 1000,
                   "operating_margin_pct": 10, "debt_ratio_pct": 50}
        market[c] = {"price": 10000, "avg_trading_value_20d_krw": 10**9,
                     "surge_ratio": 1, "volatility_20d_pct": 1}
        disc[c] = {"warning": 0}
        short[c] = {"decision": "PASS"}
    return rows, market, disc, short


def selected_codes(**kw):
    r, m, d, s = base()
    for k, v in kw.pop("mutate", {}).items():
        target, code = k.split(":")
        {"r": r, "m": m, "d": d, "s": s}[target][code] = v
    res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                           run_date="2027-01-01", **kw)
    return [x["stock_code"] for x in res["selected"]], res


class TestCandidatesBoundary(unittest.TestCase):
    def test_warning_float_not_truncated_to_zero(self):
        codes, _ = selected_codes(mutate={"d:000001": {"warning": 0.9}})
        self.assertNotIn("000001", codes)

    def test_warning_bad_shapes_block_not_crash(self):
        for bad in ({"warning": "abc"}, 0, {"warning": True}):
            codes, _ = selected_codes(mutate={"d:000001": bad})
            self.assertNotIn("000001", codes)

    def test_short_bad_shape_blocks_not_crash(self):
        codes, _ = selected_codes(mutate={"s:000001": "PASS"})
        self.assertNotIn("000001", codes)

    def test_negative_price_not_abs(self):
        r, m, d, s = base()
        m["000001"]["price"] = -10000
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_stale_row_not_masked_by_fresh_row(self):
        r, m, d, s = base(snap="2026-12-01")
        r["000020"]["snapshot_date"] = "2027-01-01"
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertEqual([x["stock_code"] for x in res["selected"]],
                         ["000020"])

    def test_future_snapshot_row_blocked(self):
        codes, _ = selected_codes()
        r, m, d, s = base(snap="2027-02-01")
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertEqual(res["selected"], [])
        self.assertTrue(codes)

    def test_prior_string_is_one_code(self):
        out = normalize_prior_new_selections("005930")
        self.assertEqual([x["stock_code"] for x in out], ["005930"])

    def test_occupies_seat_non_bool_occupies(self):
        out = normalize_prior_new_selections(
            [{"stock_code": "005930", "occupies_seat": "false"}])
        self.assertTrue(out[0]["occupies_seat"])

    def test_held_string_is_one_code(self):
        _, res = selected_codes(held_codes="000001")
        self.assertEqual(res["stage_counts"]["held_count"], 1)

    def test_bad_capital_selects_nothing(self):
        for bad in (float("nan"), float("inf"), 0, -1, "x"):
            codes, _ = selected_codes(capital_krw=bad)
            self.assertEqual(codes, [])

    def test_code_normalization(self):
        self.assertEqual(normalize_stock_code("A005930"), "005930")
        self.assertEqual(normalize_stock_code("AA005930"), "AA005930")
        self.assertEqual(normalize_stock_code(True), "")
        self.assertNotEqual(normalize_stock_code("００５９３０"), "005930")

    def test_duplicate_worse_band_wins(self):
        r, m, d, s = base()
        rows = list(r.values())
        rows.append(dict(rows[0], band="critical", z2=-9))
        res = build_candidates(rows, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertEqual(res["rows_by_code"]["000001"]["band"], "critical")

    def test_market_key_prefix_normalized(self):
        r, m, d, s = base()
        m2 = {"A" + k: v for k, v in m.items()}
        res = build_candidates(r, market=m2, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertTrue(res["selected"])




class TestReviewFixes(unittest.TestCase):
    def test_single_dict_prior(self):
        codes, res = selected_codes(prior_new_selections={
            "stock_code": "000001", "candidate_source": "hidden_gem"})
        self.assertNotIn("000001", codes)
        self.assertEqual(len(codes), 5)

    def test_invalid_exclusion_inputs_close_new(self):
        for kw in ({"prior_new_selections": [{"code": "000001"}] * 6},
                   {"held_codes": ["000001.0"]},
                   {"held_codes": [1.0]}):
            codes, res = selected_codes(**kw)
            self.assertEqual(codes, [])
            self.assertTrue(
                res["stage_counts"]["invalid_exclusion_inputs"])

    def test_key_collision_keeps_worse_warning(self):
        r, m, d, s = base()
        d["A000001"] = {"warning": 2}
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])
        r, m, d, s = base()
        s["A000001"] = {"decision": "EXCLUDE"}
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_duplicate_reverse_order(self):
        r, m, d, s = base()
        rows = [dict(r["000001"], band="critical", z2=-9)] + list(r.values())
        res = build_candidates(rows, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertEqual(res["rows_by_code"]["000001"]["band"], "critical")

    def test_max_holdings_capped(self):
        held = {f"800{i:03d}" for i in range(20)}
        codes, _ = selected_codes(held_codes=held, max_holdings=21)
        self.assertEqual(codes, [])

    def test_record_shaped_held_excluded(self):
        for held in ([{"stock_code": "000001"}], [("000001", 10)],
                     {"stock_code": "000001", "qty": 10}):
            codes, _ = selected_codes(held_codes=held)
            self.assertNotIn("000001", codes)

    def test_iterator_prior_not_consumed_by_validation(self):
        codes, _ = selected_codes(prior_new_selections=iter(
            [str(800000 + i) for i in range(6)]))
        self.assertEqual(codes, [])

    def test_warning_collision_type_strict(self):
        for bad in (False, 0.0, -1):
            r, m, d, s = base()
            d["A000001"] = {"warning": bad}
            res = build_candidates(r, market=m, disclosures=d,
                                   short_terms=s, run_date="2027-01-01")
            self.assertNotIn("000001",
                             [x["stock_code"] for x in res["selected"]])



class TestCandidatesBoundary20270102(unittest.TestCase):
    def test_missing_snapshot_row_not_selected(self):
        r, m, d, s = base()
        del r["000001"]["snapshot_date"]
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_contaminated_snapshot_string_blocked(self):
        codes, _ = selected_codes(
            mutate={"r:000001": dict(base()[0]["000001"],
                                     snapshot_date="2027-01-01xyz")})
        self.assertNotIn("000001", codes)

    def test_z2_missing_not_core_candidate(self):
        r, m, d, s = base()
        r["000001"]["z2"] = None
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01",
                               liquidity_seed_codes=["000001"])
        self.assertEqual(res["queues"]["liquidity_core"], [])
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_critical_impairment_not_queued(self):
        r, m, d, s = base()
        r["000001"]["impairment_pct"] = 90
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        for queue in res["queues"].values():
            self.assertNotIn("000001", [x["stock_code"] for x in queue])

    def test_duplicate_seeds_do_not_fill_queue(self):
        r, m, d, s = base()
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01",
                               liquidity_seed_codes=["000001"] * 15)
        self.assertEqual(
            [x["stock_code"] for x in res["queues"]["liquidity_core"]],
            ["000001"])

    def test_fractional_price_not_truncated(self):
        r, m, d, s = base()
        m["000001"]["price"] = 250000.9
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_broken_shapes_close_new_not_crash(self):
        r, m, d, s = base()
        self.assertEqual(build_candidates(
            None, run_date="2027-01-01")["selected"], [])
        res = build_candidates([None] + list(r.values()), market=m,
                               disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertEqual(res["selected"], [])
        for kw in ({"held_codes": 123}, {"prior_new_selections": 123}):
            codes, _ = selected_codes(**kw)
            self.assertEqual(codes, [])

    def test_duplicate_worse_snapshot_and_impairment_win_any_order(self):
        r, m, d, s = base()
        for extra in (dict(r["000001"], snapshot_date="2026-12-01"),
                      dict(r["000001"], impairment_pct=90)):
            for rows in ([extra] + list(r.values()),
                         list(r.values()) + [extra]):
                res = build_candidates(rows, market=m, disclosures=d,
                                       short_terms=s,
                                       run_date="2027-01-01")
                self.assertNotIn(
                    "000001", [x["stock_code"] for x in res["selected"]])

    def test_future_bsns_year_blocked(self):
        r, m, d, s = base()
        r["000001"]["bsns_year"] = 2099
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])


class TestReviewFixes20270102(unittest.TestCase):
    def test_stale_safe_duplicate_beats_fresh_grey(self):
        r, m, d, s = base()
        grey = dict(r["000001"], band="grey", z2=1.0)
        stale_safe = dict(r["000001"], snapshot_date="2026-12-01")
        for rows in ([stale_safe, grey] + list(r.values())[1:],
                     [grey, stale_safe] + list(r.values())[1:]):
            res = build_candidates(rows, market=m, disclosures=d,
                                   short_terms=s, run_date="2027-01-01")
            self.assertNotIn("000001",
                             [x["stock_code"] for x in res["selected"]])
            self.assertEqual(
                res["rows_by_code"]["000001"]["snapshot_date"],
                "2026-12-01")

    def test_broken_impairment_blocked(self):
        for bad in ("oops", True, float("nan"), float("inf")):
            r, m, d, s = base()
            r["000001"]["impairment_pct"] = bad
            res = build_candidates(r, market=m, disclosures=d,
                                   short_terms=s, run_date="2027-01-01")
            self.assertNotIn("000001",
                             [x["stock_code"] for x in res["selected"]],
                             bad)

    def test_negative_equity_blocked(self):
        r, m, d, s = base()
        r["000001"]["equity"] = -1
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_falsy_scalar_exclusion_closes_new(self):
        for kw in ({"held_codes": 0}, {"held_codes": False}):
            codes, _ = selected_codes(**kw)
            self.assertEqual(codes, [])

    def test_numeric_seed_not_a_code(self):
        r, m, d, s = base()
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01",
                               liquidity_seed_codes=1)
        self.assertEqual(res["queues"]["liquidity_core"], [])

    def test_negative_debt_ratio_blocked(self):
        r, m, d, s = base()
        r["000001"]["debt_ratio_pct"] = -300
        r["000001"]["impairment_pct"] = None
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertNotIn("000001",
                         [x["stock_code"] for x in res["selected"]])

    def test_broken_impairment_empty_and_comma(self):
        for bad in ("", "4,9"):
            r, m, d, s = base()
            r["000001"]["impairment_pct"] = bad
            res = build_candidates(r, market=m, disclosures=d,
                                   short_terms=s, run_date="2027-01-01")
            self.assertNotIn("000001",
                             [x["stock_code"] for x in res["selected"]],
                             bad)

    def test_one_future_row_does_not_block_all(self):
        r, m, d, s = base()
        r["000020"]["snapshot_date"] = "2027-02-01"
        res = build_candidates(r, market=m, disclosures=d, short_terms=s,
                               run_date="2027-01-01")
        self.assertTrue(res["selected"])
        self.assertFalse(res["stage_counts"]["snapshot_blocked"])


if __name__ == "__main__":
    unittest.main()
