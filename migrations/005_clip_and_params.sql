-- 4차 검수 반영: z2 극단값 clip, 데이터 품질 플래그, 모델 기준값 고정

CREATE OR REPLACE FUNCTION clip(v numeric, lo numeric, hi numeric)
RETURNS numeric LANGUAGE sql IMMUTABLE AS
$$ SELECT CASE WHEN v IS NULL THEN NULL ELSE GREATEST(lo, LEAST(hi, v)) END $$;

DROP VIEW IF EXISTS credit_signals CASCADE;
CREATE VIEW credit_signals AS
WITH p AS (
    SELECT corp_code, bsns_year,
        MAX(amount) FILTER (WHERE account_nm = '자산총계')   AS ta,
        MAX(amount) FILTER (WHERE account_nm = '유동자산')   AS ca,
        MAX(amount) FILTER (WHERE account_nm = '유동부채')   AS cl,
        MAX(amount) FILTER (WHERE account_nm IN ('이익잉여금', '이익잉여금(결손금)')) AS re,
        MAX(amount) FILTER (WHERE account_nm IN ('영업이익', '영업이익(손실)')) AS ebit,
        MAX(amount) FILTER (WHERE account_nm = '자본총계')   AS te,
        MAX(amount) FILTER (WHERE account_nm = '부채총계')   AS tl,
        MAX(amount) FILTER (WHERE account_nm = '자본금')     AS cap
    FROM fin_primary
    WHERE reprt_code = '11011' AND currency = 'KRW'
    GROUP BY corp_code, bsns_year
),
x AS (
    SELECT p.*,
        (ca - cl)::numeric / NULLIF(ta, 0) AS x1,
        re::numeric        / NULLIF(ta, 0) AS x2,
        ebit::numeric      / NULLIF(ta, 0) AS x3,
        te::numeric        / NULLIF(tl, 0) AS x4
    FROM p
)
SELECT corp_code, bsns_year, x1, x2, x3, x4,
    ROUND(6.56*clip(x1,-1,1) + 3.26*clip(x2,-1,1)
        + 6.72*clip(x3,-1,1) + 1.05*clip(x4,-1,5), 2) AS z2,
    (x1 < -1 OR ABS(x2) > 1 OR ABS(x3) > 1) AS dq_flag,
    ROUND(100.0 * (cap - te) / NULLIF(cap, 0), 1) AS impairment_pct,
    ROUND(100.0 * ca / NULLIF(cl, 0), 1) AS current_ratio_pct,
    ROUND(100.0 * tl / NULLIF(te, 0), 1) AS debt_ratio_pct,
    te AS equity
FROM x;

ALTER VIEW credit_signals SET (security_invoker = on);

-- 구간 기준값은 백테스트 분포에서 한 번 계산해 버전과 함께 고정한다.
-- 매일 다시 계산하면 다른 기업 때문에 같은 기업의 구간이 흔들린다.
CREATE TABLE IF NOT EXISTS model_params (
    model_version TEXT PRIMARY KEY,
    distress_cut  NUMERIC NOT NULL,
    grey_cut      NUMERIC NOT NULL,
    note          TEXT,
    created_at    TIMESTAMPTZ DEFAULT now()
);

DROP VIEW IF EXISTS watchlist;
CREATE VIEW watchlist AS
SELECT c.corp_name, c.stock_code, r.band, r.bsns_year, r.z2,
       r.impairment_pct, r.current_ratio_pct, r.debt_ratio_pct, r.snapshot_date
FROM risk_scores r
JOIN companies c USING (corp_code)
WHERE r.snapshot_date = (SELECT MAX(snapshot_date) FROM risk_scores)
  AND r.band IN ('critical', 'distress')
ORDER BY CASE r.band WHEN 'critical' THEN 0 ELSE 1 END, r.z2 ASC NULLS LAST;

ALTER VIEW watchlist SET (security_invoker = on);
