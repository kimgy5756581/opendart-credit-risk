"""전 기업의 최신 신호를 계산해 오늘 날짜 스냅샷으로 저장하고,
직전 스냅샷 대비 위험 구간에 새로 들어간 기업을 출력한다.

매일 수집(daily_ingest) 뒤에 실행하는 것을 전제로 한다.
구간: critical(같은 사업연도 감사의견 의견거절/부적정, 또는 자본잠식
50% 이상, 또는 자본총계 음수. stale보다 먼저 판정) / distress / grey /
safe / unknown(z2 없음) / stale(사업보고서 접수 후 456일 경과, 상폐·미제출 추정)

감사의견은 신호일과 같은 날 알려지므로 라벨에는 넣지 않고 차단
신호로만 쓴다(마이그레이션 014). 한정 의견은 저장만 하고 구간을
바꾸지 않는다.

분기 critical(마이그레이션 010 quarterly_critical 뷰): 연간
사업보고서보다 뒤의 사업연도 분기 재무상태표에서 자본잠식 50%
이상/자본 음수가 확인되면 연간 Z″ 구간과 무관하게 critical로
올린다. 같은 사업연도 분기는 연간 결산보다 앞선 시점이라 쓰지
않는다. 분기가 critical이 아니라는 정보는 뷰에 없으므로, 분기
회복으로 연간 critical을 내리지는 않는다(비대칭은 의도된 보수성).
"""

import sys

sys.path.insert(0, "scripts")
from dart_common import connect_db


def ensure_model_params(cur):
    cur.execute("SELECT distress_cut, grey_cut FROM model_params ORDER BY created_at DESC LIMIT 1")
    row = cur.fetchone()
    if row:
        return row
    # 백테스트 표본에서 하위 10% / 25% 지점을 한 번 계산해 고정한다.
    cur.execute(
        """
        SELECT percentile_cont(0.10) WITHIN GROUP (ORDER BY s.z2),
               percentile_cont(0.25) WITHIN GROUP (ORDER BY s.z2)
        FROM credit_signals s
        JOIN labels l USING (corp_code, bsns_year)
        WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
        """
    )
    distress_cut, grey_cut = cur.fetchone()
    cur.execute(
        "INSERT INTO model_params (model_version, distress_cut, grey_cut, note) "
        "VALUES ('z2clip-v1', %s, %s, '백테스트 하위 10%%/25%% 지점, 2026-12-27 고정')",
        (distress_cut, grey_cut),
    )
    print(f"model_params 고정: distress_cut={distress_cut:.2f}, grey_cut={grey_cut:.2f}")
    return distress_cut, grey_cut


def main():
    conn = connect_db()
    cur = conn.cursor()
    distress_cut, grey_cut = ensure_model_params(cur)
    conn.commit()

    # 마이그레이션 014가 아직 없으면 감사의견 없이 기존 판정만 한다.
    cur.execute(
        "SELECT to_regclass('public.audit_opinions') IS NOT NULL AND EXISTS ("
        " SELECT 1 FROM information_schema.columns"
        " WHERE table_name = 'risk_scores'"
        "   AND column_name = 'audit_opinion_class')")
    has_audit = bool(cur.fetchone()[0])
    audit_join = (
        "LEFT JOIN audit_opinions a USING (corp_code, bsns_year)"
        if has_audit else "")
    audit_column = ", audit_opinion_class" if has_audit else ""
    audit_value = ", a.opinion_class" if has_audit else ""
    audit_update = (
        ", audit_opinion_class = EXCLUDED.audit_opinion_class"
        if has_audit else "")
    audit_critical = (
        "WHEN a.opinion_class IN ('disclaimer', 'adverse') "
        "THEN 'critical' " if has_audit else "")
    # 마이그레이션 010이 아직 없으면 분기 critical 없이 기존 판정만 한다.
    cur.execute(
        "SELECT to_regclass('public.quarterly_critical') IS NOT NULL")
    has_quarterly = bool(cur.fetchone()[0])
    quarterly_join = (
        "LEFT JOIN quarterly_critical q "
        "ON q.corp_code = s.corp_code AND q.bsns_year > s.bsns_year"
        if has_quarterly else "")
    quarterly_critical = (
        "WHEN q.corp_code IS NOT NULL THEN 'critical' "
        if has_quarterly else "")
    impairment_expr = (
        "COALESCE(q.impairment_pct, s.impairment_pct)"
        if has_quarterly else "s.impairment_pct")
    cur.execute(
        f"""
        INSERT INTO risk_scores
            (corp_code, snapshot_date, bsns_year, z2, impairment_pct,
             current_ratio_pct, debt_ratio_pct, band{audit_column})
        SELECT DISTINCT ON (s.corp_code)
               s.corp_code, CURRENT_DATE, s.bsns_year, s.z2,
               {impairment_expr},
               s.current_ratio_pct, s.debt_ratio_pct,
               CASE {audit_critical}{quarterly_critical}
                    WHEN s.impairment_pct >= 50 OR s.equity < 0 THEN 'critical'
                    WHEN l.signal_dt IS NULL OR l.signal_dt < CURRENT_DATE - 456 THEN 'stale'
                    WHEN s.z2 IS NULL THEN 'unknown'
                    WHEN s.z2 < %s THEN 'distress'
                    WHEN s.z2 < %s THEN 'grey'
                    ELSE 'safe' END{audit_value}
        FROM credit_signals s
        JOIN companies c USING (corp_code)
        LEFT JOIN labels l USING (corp_code, bsns_year)
        {audit_join}
        {quarterly_join}
        WHERE c.corp_name NOT LIKE '%%스팩%%'
        ORDER BY s.corp_code, s.bsns_year DESC
        ON CONFLICT (corp_code, snapshot_date) DO UPDATE SET
            bsns_year = EXCLUDED.bsns_year,
            z2 = EXCLUDED.z2,
            impairment_pct = EXCLUDED.impairment_pct,
            current_ratio_pct = EXCLUDED.current_ratio_pct,
            debt_ratio_pct = EXCLUDED.debt_ratio_pct,
            band = EXCLUDED.band{audit_update}
        """,
        (distress_cut, grey_cut),
    )
    print(f"스냅샷 저장: {cur.rowcount}개 기업")
    conn.commit()

    # 후보 깔때기 입력 테이블을 새 스냅샷 기준으로 굳힌다.
    # 마이그레이션 012가 아직 없으면 건너뛴다.
    cur.execute("SELECT to_regprocedure('refresh_candidate_inputs()')")
    if cur.fetchone()[0]:
        cur.execute("SELECT refresh_candidate_inputs()")
        print(f"후보 입력 갱신: {cur.fetchone()[0]}개 기업")
        conn.commit()

    cur.execute(
        """
        SELECT band, COUNT(*) FROM risk_scores
        WHERE snapshot_date = CURRENT_DATE GROUP BY band ORDER BY band
        """
    )
    print("구간별 기업 수:", cur.fetchall())

    cur.execute(
        """
        WITH dates AS (
            SELECT MAX(snapshot_date) AS today,
                   (SELECT MAX(snapshot_date) FROM risk_scores
                    WHERE snapshot_date < CURRENT_DATE) AS prev
            FROM risk_scores
        )
        SELECT c.corp_name, c.stock_code, t.band, t.z2, t.bsns_year
        FROM risk_scores t
        JOIN companies c USING (corp_code)
        CROSS JOIN dates d
        WHERE t.snapshot_date = d.today AND t.band IN ('critical', 'distress')
          AND d.prev IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM risk_scores p
              WHERE p.corp_code = t.corp_code
                AND p.snapshot_date = d.prev AND p.band IN ('critical', 'distress')
          )
        ORDER BY t.z2 ASC
        """
    )
    new_entries = cur.fetchall()
    print(f"위험 구간 신규 진입: {len(new_entries)}개")
    for row in new_entries[:20]:
        print(row)
    conn.close()


if __name__ == "__main__":
    main()
