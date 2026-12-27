-- 검증용 SQL 5개. 적재가 끝난 뒤 Supabase SQL Editor에서 하나씩 실행한다.

-- 1) 기업 × 공시 조인: 최근 공시가 많은 기업 순
--    쓰는 기능: JOIN, GROUP BY, COUNT, ORDER BY
SELECT c.corp_name, c.stock_code, COUNT(*) AS disclosure_count
FROM companies c
JOIN disclosures d ON d.corp_code = c.corp_code
GROUP BY c.corp_name, c.stock_code
ORDER BY disclosure_count DESC
LIMIT 20;

-- 2) 재무 세로 형태를 가로로 펴서 부채비율 계산 (연결, 사업보고서)
--    쓰는 기능: CASE WHEN 피벗, GROUP BY, NULLIF로 0 나눗셈 방지
SELECT
    c.corp_name,
    f.bsns_year,
    MAX(CASE WHEN f.account_nm = '부채총계' THEN f.amount END) AS total_liabilities,
    MAX(CASE WHEN f.account_nm = '자본총계' THEN f.amount END) AS total_equity,
    ROUND(
        100.0 * MAX(CASE WHEN f.account_nm = '부채총계' THEN f.amount END)
        / NULLIF(MAX(CASE WHEN f.account_nm = '자본총계' THEN f.amount END), 0),
        1
    ) AS debt_ratio_pct
FROM financial_accounts f
JOIN companies c ON c.corp_code = f.corp_code
WHERE f.reprt_code = '11011' AND f.fs_div = 'CFS' AND f.sj_div = 'BS'
GROUP BY c.corp_name, f.bsns_year
ORDER BY debt_ratio_pct DESC NULLS LAST
LIMIT 20;

-- 3) 전년 대비 매출액 변화율
--    쓰는 기능: LAG 윈도우함수, PARTITION BY
WITH revenue AS (
    SELECT corp_code, bsns_year, amount
    FROM financial_accounts
    WHERE reprt_code = '11011' AND fs_div = 'CFS'
      AND sj_div = 'IS' AND account_nm = '매출액'
)
SELECT
    c.corp_name,
    r.bsns_year,
    r.amount AS revenue,
    LAG(r.amount) OVER (PARTITION BY r.corp_code ORDER BY r.bsns_year) AS prev_revenue,
    ROUND(
        100.0 * (r.amount - LAG(r.amount) OVER (PARTITION BY r.corp_code ORDER BY r.bsns_year))
        / NULLIF(LAG(r.amount) OVER (PARTITION BY r.corp_code ORDER BY r.bsns_year), 0),
        1
    ) AS yoy_pct
FROM revenue r
JOIN companies c ON c.corp_code = r.corp_code
ORDER BY c.corp_name, r.bsns_year
LIMIT 50;

-- 4) 같은 해 부채비율 순위
--    쓰는 기능: RANK 윈도우함수, CTE
WITH debt AS (
    SELECT
        corp_code,
        bsns_year,
        MAX(CASE WHEN account_nm = '부채총계' THEN amount END) AS liabilities,
        MAX(CASE WHEN account_nm = '자본총계' THEN amount END) AS equity
    FROM financial_accounts
    WHERE reprt_code = '11011' AND fs_div = 'CFS' AND sj_div = 'BS'
    GROUP BY corp_code, bsns_year
)
SELECT
    c.corp_name,
    d.bsns_year,
    ROUND(100.0 * d.liabilities / NULLIF(d.equity, 0), 1) AS debt_ratio_pct,
    RANK() OVER (
        PARTITION BY d.bsns_year
        ORDER BY d.liabilities::numeric / NULLIF(d.equity, 0) DESC
    ) AS debt_rank
FROM debt d
JOIN companies c ON c.corp_code = d.corp_code
WHERE d.equity > 0
ORDER BY d.bsns_year DESC, debt_rank
LIMIT 50;

-- 5) 월별 수집 실행 집계: 파이프라인이 실제로 돌았는지 확인
--    쓰는 기능: DATE_TRUNC, GROUP BY, SUM, FILTER
SELECT
    DATE_TRUNC('month', started_at) AS month,
    job_type,
    COUNT(*) AS runs,
    COUNT(*) FILTER (WHERE status = 'success') AS success_runs,
    SUM(rows_upserted) AS total_upserted
FROM collection_runs
GROUP BY month, job_type
ORDER BY month DESC, job_type;
