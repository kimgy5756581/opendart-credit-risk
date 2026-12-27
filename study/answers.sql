-- 정답 모음. 먼저 직접 짜보고 나서 열 것.

-- 1-1
SELECT corp_name, stock_code, z2 FROM watchlist LIMIT 10;
-- 1-2
SELECT * FROM companies WHERE corp_name LIKE '%삼성%';
-- 1-3
SELECT account_nm, amount FROM financial_accounts
WHERE corp_code = '00126380' AND bsns_year = 2025 AND fs_div = 'CFS'
ORDER BY amount DESC;
-- 1-4
SELECT corp_code, report_nm, rcept_dt FROM disclosures
WHERE rcept_dt >= '2026-12-01' AND report_nm LIKE '%회생%'
ORDER BY rcept_dt;
-- 1-5
SELECT corp_code, impairment_pct FROM credit_signals
WHERE bsns_year = 2025 AND impairment_pct >= 50
ORDER BY impairment_pct DESC LIMIT 20;

-- 2-1
SELECT bsns_year, COUNT(*), COUNT(DISTINCT corp_code)
FROM financial_accounts GROUP BY bsns_year ORDER BY bsns_year;
-- 2-2
SELECT event_type, COUNT(*), COUNT(DISTINCT corp_code)
FROM credit_events GROUP BY event_type ORDER BY 2 DESC;
-- 2-3
SELECT bsns_year, COUNT(*), ROUND(100.0 * AVG(y), 2) AS event_rate_pct
FROM labels WHERE y IS NOT NULL GROUP BY bsns_year ORDER BY bsns_year;
-- 2-4
SELECT corp_code, COUNT(*) AS n FROM disclosures
GROUP BY corp_code HAVING COUNT(*) >= 1000 ORDER BY n DESC;
-- 2-5
SELECT band, COUNT(*) FROM risk_scores
WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM risk_scores)
GROUP BY band;

-- 3-1
SELECT c.corp_name, s.debt_ratio_pct
FROM credit_signals s JOIN companies c USING (corp_code)
WHERE s.bsns_year = 2025 AND s.debt_ratio_pct IS NOT NULL
ORDER BY s.debt_ratio_pct DESC LIMIT 10;
-- 3-2
SELECT c.corp_code, c.corp_name
FROM companies c
LEFT JOIN financial_accounts f USING (corp_code)
WHERE f.corp_code IS NULL;
-- 3-3
SELECT c.corp_name, e.event_dt
FROM credit_events e JOIN companies c USING (corp_code)
WHERE e.event_type = 'rehab' ORDER BY e.event_dt;
-- 3-4: queries/signals.sql 검증 1 참조

-- 4-1
SELECT corp_code, bsns_year,
       MAX(amount) FILTER (WHERE account_nm = '자산총계') AS ta,
       MAX(amount) FILTER (WHERE account_nm = '부채총계') AS tl
FROM fin_primary WHERE reprt_code = '11011'
GROUP BY corp_code, bsns_year;
-- 4-2: queries/signals.sql 검증 2 참조
-- 4-3
WITH rev AS (
    SELECT corp_code, bsns_year, MAX(amount) AS revenue
    FROM fin_primary
    WHERE reprt_code = '11011' AND account_nm = '매출액'
    GROUP BY corp_code, bsns_year
)
SELECT corp_code, bsns_year, revenue,
       ROUND(100.0 * (revenue - LAG(revenue) OVER w)
             / NULLIF(LAG(revenue) OVER w, 0), 1) AS yoy_pct
FROM rev
WINDOW w AS (PARTITION BY corp_code ORDER BY bsns_year);
