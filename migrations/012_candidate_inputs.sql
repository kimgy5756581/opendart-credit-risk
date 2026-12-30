-- 후보 깔때기 입력: 최신 위험 점수에 영업이익 2개년과 품질 점수 재료를 붙인다.
-- 원본 financial_accounts는 anon에 열지 않고, 공개 공시에서 파생한
-- 종목별 최신 연간 요약만 이 테이블로 공개한다.
-- 뷰로 두면 REST statement timeout에 걸려, 점수 계산 뒤
-- refresh_candidate_inputs()로 굳히는 물질화 테이블로 둔다.
-- apply_migration.py가 전체 마이그레이션을 다시 적용하므로 멱등하게 쓴다.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_class
        WHERE relname = 'candidate_inputs' AND relkind = 'v'
    ) THEN
        DROP VIEW candidate_inputs;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS candidate_inputs (
    stock_code            CHAR(6) PRIMARY KEY,
    corp_name             TEXT,
    corp_code             CHAR(8) NOT NULL,
    snapshot_date         DATE NOT NULL,
    bsns_year             INT NOT NULL,
    band                  TEXT NOT NULL,
    z2                    NUMERIC,
    prev_z2               NUMERIC,
    z2_change             NUMERIC,
    impairment_pct        NUMERIC,
    current_ratio_pct     NUMERIC,
    debt_ratio_pct        NUMERIC,
    operating_profit      BIGINT,
    prev_operating_profit BIGINT,
    revenue               BIGINT,
    operating_margin_pct  NUMERIC
);

CREATE OR REPLACE FUNCTION refresh_candidate_inputs()
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    refreshed INTEGER;
BEGIN
    DELETE FROM candidate_inputs;
    INSERT INTO candidate_inputs
    WITH latest_snapshot AS (
        SELECT MAX(snapshot_date) AS snapshot_date FROM risk_scores
    ),
    latest_risk AS (
        SELECT r.*
        FROM risk_scores r
        JOIN latest_snapshot ls ON ls.snapshot_date = r.snapshot_date
    ),
    annual AS (
        SELECT
            f.corp_code,
            f.bsns_year,
            MAX(f.amount) FILTER (
                WHERE f.account_nm IN ('영업이익', '영업이익(손실)'))
                AS operating_profit,
            MAX(f.prev_amount) FILTER (
                WHERE f.account_nm IN ('영업이익', '영업이익(손실)'))
                AS prev_operating_profit,
            MAX(f.amount) FILTER (
                WHERE f.account_nm IN ('매출액', '수익(매출액)', '영업수익'))
                AS revenue,
            MAX(f.amount) FILTER (WHERE f.account_nm = '자산총계') AS ta,
            MAX(f.amount) FILTER (WHERE f.account_nm = '유동자산') AS ca,
            MAX(f.amount) FILTER (WHERE f.account_nm = '유동부채') AS cl,
            MAX(f.amount) FILTER (
                WHERE f.account_nm IN ('이익잉여금', '이익잉여금(결손금)'))
                AS re,
            MAX(f.amount) FILTER (WHERE f.account_nm = '자본총계') AS te,
            MAX(f.amount) FILTER (WHERE f.account_nm = '부채총계') AS tl
        FROM financial_accounts f
        JOIN latest_risk r
          ON r.corp_code = f.corp_code
         AND f.bsns_year IN (r.bsns_year, r.bsns_year - 1)
        JOIN (
            SELECT f2.corp_code, f2.bsns_year, f2.reprt_code,
                   CASE WHEN bool_or(f2.fs_div = 'CFS')
                        THEN 'CFS' ELSE 'OFS' END AS fs_div
            FROM financial_accounts f2
            JOIN latest_risk r2
              ON r2.corp_code = f2.corp_code
             AND f2.bsns_year IN (r2.bsns_year, r2.bsns_year - 1)
            WHERE f2.reprt_code = '11011'
            GROUP BY f2.corp_code, f2.bsns_year, f2.reprt_code
        ) pick
          ON pick.corp_code = f.corp_code
         AND pick.bsns_year = f.bsns_year
         AND pick.reprt_code = f.reprt_code
         AND pick.fs_div = f.fs_div
        WHERE f.reprt_code = '11011' AND f.currency = 'KRW'
          AND f.account_nm IN (
              '영업이익', '영업이익(손실)', '매출액', '수익(매출액)',
              '영업수익', '자산총계', '유동자산', '유동부채',
              '이익잉여금', '이익잉여금(결손금)', '자본총계', '부채총계')
        GROUP BY f.corp_code, f.bsns_year
    ),
    with_prev AS (
        SELECT
            c.stock_code,
            c.corp_name,
            r.corp_code,
            r.snapshot_date,
            r.bsns_year,
            r.band,
            r.z2,
            CASE
                WHEN p.ta IS NULL OR p.ta = 0 OR p.tl IS NULL OR p.tl = 0
                    THEN NULL
                ELSE ROUND(
                    6.56 * clip((p.ca - p.cl)::numeric / p.ta, -1, 1)
                    + 3.26 * clip(p.re::numeric / p.ta, -1, 1)
                    + 6.72 * clip(
                        p.operating_profit::numeric / p.ta, -1, 1)
                    + 1.05 * clip(p.te::numeric / p.tl, -1, 5), 2)
            END AS prev_z2,
            r.impairment_pct,
            r.current_ratio_pct,
            r.debt_ratio_pct,
            a.operating_profit,
            a.prev_operating_profit,
            a.revenue,
            CASE WHEN a.revenue > 0 AND a.operating_profit IS NOT NULL
                 THEN ROUND(100.0 * a.operating_profit / a.revenue, 4)
            END AS operating_margin_pct
        FROM latest_risk r
        JOIN companies c USING (corp_code)
        LEFT JOIN annual a
          ON a.corp_code = r.corp_code AND a.bsns_year = r.bsns_year
        LEFT JOIN annual p
          ON p.corp_code = r.corp_code AND p.bsns_year = r.bsns_year - 1
        WHERE c.stock_code IS NOT NULL
    )
    SELECT
        stock_code, corp_name, corp_code, snapshot_date, bsns_year,
        band, z2, prev_z2,
        CASE WHEN z2 IS NOT NULL AND prev_z2 IS NOT NULL
             THEN ROUND(z2 - prev_z2, 4) END,
        impairment_pct, current_ratio_pct, debt_ratio_pct,
        operating_profit, prev_operating_profit, revenue,
        operating_margin_pct
    FROM with_prev;
    GET DIAGNOSTICS refreshed = ROW_COUNT;
    RETURN refreshed;
END;
$$;

REVOKE ALL ON FUNCTION refresh_candidate_inputs() FROM PUBLIC;
REVOKE ALL ON FUNCTION refresh_candidate_inputs() FROM anon;

ALTER TABLE candidate_inputs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS candidate_inputs_anon_select ON candidate_inputs;
CREATE POLICY candidate_inputs_anon_select ON candidate_inputs
    FOR SELECT TO anon USING (true);
GRANT SELECT ON candidate_inputs TO anon;

SELECT refresh_candidate_inputs();
NOTIFY pgrst, 'reload schema';
