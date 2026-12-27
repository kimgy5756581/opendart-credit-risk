-- 2단계 신용 리스크 신호와 검증
-- 신호 기준일은 회계연도 말이 아니라 사업보고서 접수일(signal_dt)이다.
-- 2025년 재무는 2026년 3월에야 공개되므로 그 전 시점에 쓰면 미래 정보가 된다.

-- 신호 계산: 자본잠식률, Altman Z″(장부가), 유동비율, 부채비율
CREATE OR REPLACE VIEW credit_signals AS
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
)
SELECT corp_code, bsns_year,
    ROUND(100.0 * (cap - te) / NULLIF(cap, 0), 1) AS impairment_pct,
    ROUND((6.56 * (ca - cl) + 3.26 * re + 6.72 * ebit) / NULLIF(ta, 0)
          + 1.05 * te::numeric / NULLIF(tl, 0), 2) AS z2,
    ROUND(100.0 * ca / NULLIF(cl, 0), 1) AS current_ratio_pct,
    ROUND(100.0 * tl / NULLIF(te, 0), 1) AS debt_ratio_pct
FROM p;

-- 검증 1: Z″ 구간별 이벤트율. 구간이 나빠질수록 이벤트율이
-- 단조 증가하면 신호가 방향을 잡고 있는 것이다.
SELECT
    CASE WHEN s.z2 < 1.1 THEN '1. z2 < 1.1 (부실 구간)'
         WHEN s.z2 < 2.6 THEN '2. 1.1 <= z2 < 2.6'
         ELSE '3. z2 >= 2.6' END AS z2_band,
    COUNT(*) AS n,
    SUM(l.y) AS events,
    ROUND(100.0 * AVG(l.y), 2) AS event_rate_pct
FROM credit_signals s
JOIN labels l USING (corp_code, bsns_year)
WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
GROUP BY 1
ORDER BY 1;

-- 검증 2: lift. 전체 이벤트율 대비 신호 하위 집단의 이벤트율 배수.
-- 예: 전체 3%, Z″ 하위 10% 집단 15%면 lift는 5다.
WITH joined AS (
    SELECT s.z2, l.y,
           NTILE(10) OVER (ORDER BY s.z2) AS decile
    FROM credit_signals s
    JOIN labels l USING (corp_code, bsns_year)
    WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
)
SELECT
    ROUND(100.0 * AVG(y), 2) AS base_rate_pct,
    ROUND(100.0 * AVG(y) FILTER (WHERE decile = 1), 2) AS bottom_decile_rate_pct,
    ROUND(AVG(y) FILTER (WHERE decile = 1) / NULLIF(AVG(y), 0), 2) AS lift
FROM joined;

-- 검증 3: 자본잠식 구간별 이벤트율
SELECT
    CASE WHEN s.impairment_pct >= 50 THEN '1. 잠식 50% 이상'
         WHEN s.impairment_pct > 0 THEN '2. 잠식 0~50%'
         ELSE '3. 잠식 없음' END AS impairment_band,
    COUNT(*) AS n,
    SUM(l.y) AS events,
    ROUND(100.0 * AVG(l.y), 2) AS event_rate_pct
FROM credit_signals s
JOIN labels l USING (corp_code, bsns_year)
WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.impairment_pct IS NOT NULL
GROUP BY 1
ORDER BY 1;

-- 검증 4: 기준선 비교. 영업손실 단일 플래그의 lift와 나란히 놓는다.
WITH joined AS (
    SELECT s.z2, l.y, (p.ebit < 0) AS op_loss
    FROM credit_signals s
    JOIN labels l USING (corp_code, bsns_year)
    LEFT JOIN LATERAL (
        SELECT MAX(amount) AS ebit FROM fin_primary f
        WHERE f.corp_code = s.corp_code AND f.bsns_year = s.bsns_year
          AND f.reprt_code = '11011'
          AND f.account_nm IN ('영업이익', '영업이익(손실)')
    ) p ON true
    WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
)
SELECT
    ROUND(100.0 * AVG(y), 2) AS base_rate_pct,
    ROUND(100.0 * AVG(y) FILTER (WHERE op_loss), 2) AS op_loss_rate_pct,
    ROUND(AVG(y) FILTER (WHERE op_loss) / NULLIF(AVG(y), 0), 2) AS op_loss_lift
FROM joined;

-- 검증 5: z2가 NULL이라 빠지는 표본과 그 안의 이벤트 수
SELECT COUNT(*) AS labeled,
       COUNT(s.z2) AS with_z2,
       COUNT(*) FILTER (WHERE s.z2 IS NULL AND l.y = 1) AS events_lost
FROM labels l
LEFT JOIN credit_signals s USING (corp_code, bsns_year)
WHERE l.y IS NOT NULL AND NOT l.already_distressed;
