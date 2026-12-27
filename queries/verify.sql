-- 검증용 SQL 5개. 적재가 끝난 뒤 Supabase SQL Editor에서 하나씩 실행한다.
-- 재무 쿼리는 fin_primary 뷰를 쓴다: 기업·연도 단위로 연결(CFS) 우선,
-- 자회사가 없어 별도(OFS)만 있는 기업도 빠지지 않는다.

-- 1) 기업 × 공시 조인: 최근 공시가 많은 기업 순
--    쓰는 기능: JOIN, GROUP BY, COUNT, ORDER BY
SELECT c.corp_name, c.stock_code, COUNT(*) AS disclosure_count
FROM companies c
JOIN disclosures d ON d.corp_code = c.corp_code
GROUP BY c.corp_code, c.corp_name, c.stock_code
ORDER BY disclosure_count DESC
LIMIT 20;

-- 2) 재무 세로 형태를 가로로 펴서 부채비율 계산 (사업보고서, 대표 재무제표)
--    쓰는 기능: CASE WHEN 피벗, GROUP BY, NULLIF로 0 나눗셈 방지
--    자본이 음수인 기업은 부채비율이 음수가 되어 정렬이 왜곡되므로 따로 본다.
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
FROM fin_primary f
JOIN companies c ON c.corp_code = f.corp_code
WHERE f.reprt_code = '11011' AND f.sj_div = 'BS'
GROUP BY c.corp_code, c.corp_name, f.bsns_year
HAVING MAX(CASE WHEN f.account_nm = '자본총계' THEN f.amount END) > 0
ORDER BY debt_ratio_pct DESC NULLS LAST
LIMIT 20;

-- 3) 전년 대비 매출액 변화율. 같은 보고서의 재작성 전기(prev_amount)를 기준으로
--    계산하므로 보고서끼리 비교할 때 생기는 부호 뒤집힘이 없다.
--    쓰는 기능: 같은 행 안의 두 컬럼 비교
SELECT
    c.corp_name,
    f.bsns_year,
    f.amount AS revenue,
    f.prev_amount AS prev_revenue_restated,
    ROUND(100.0 * (f.amount - f.prev_amount) / NULLIF(ABS(f.prev_amount), 0), 1) AS yoy_pct
FROM fin_primary f
JOIN companies c ON c.corp_code = f.corp_code
WHERE f.reprt_code = '11011' AND f.sj_div = 'IS' AND f.account_nm = '매출액'
ORDER BY c.corp_name, f.bsns_year
LIMIT 50;

-- 4) 같은 해 부채비율 순위
--    쓰는 기능: RANK 윈도우함수, CTE, FILTER 피벗
WITH debt AS (
    SELECT
        corp_code,
        bsns_year,
        MAX(amount) FILTER (WHERE account_nm = '부채총계') AS liabilities,
        MAX(amount) FILTER (WHERE account_nm = '자본총계') AS equity
    FROM fin_primary
    WHERE reprt_code = '11011' AND sj_div = 'BS'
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
    COUNT(*) FILTER (WHERE status = 'partial') AS partial_runs,
    SUM(rows_upserted) AS total_upserted
FROM collection_runs
GROUP BY month, job_type
ORDER BY month DESC, job_type;
