-- 분기 재무상태표 기준 critical 판정 (자본잠식 50% 이상 또는 자본 음수)
-- Z″ 구간은 연간 모델로 유지하고, 분기는 규칙 기반 critical만 갱신한다.
-- 자본잠식률은 연간 credit_signals(005)와 같은 정의다:
-- (자본금 - 자본총계) / 자본금 * 100. 이익잉여금 결손만으로 계산하면
-- 자본잉여금이 큰 공모 기업을 잘못 critical로 만든다(2026-12-30
-- 클로드 재검수 치명 지적, 마이그레이션 017에서 기존 DB도 교체).
CREATE OR REPLACE VIEW quarterly_critical AS
WITH latest AS (
    SELECT DISTINCT ON (corp_code) corp_code, bsns_year, reprt_code
    FROM fin_primary
    WHERE reprt_code IN ('11013', '11012', '11014')
    ORDER BY corp_code, bsns_year DESC,
             CASE reprt_code WHEN '11014' THEN 3 WHEN '11012' THEN 2 ELSE 1 END DESC
),
bs AS (
    SELECT f.corp_code, f.bsns_year, f.reprt_code,
           MAX(f.amount) FILTER (WHERE f.account_nm = '자본총계') AS equity,
           MAX(f.amount) FILTER (WHERE f.account_nm = '자본금') AS capital
    FROM fin_primary f
    JOIN latest l USING (corp_code, bsns_year, reprt_code)
    WHERE f.sj_div = 'BS'
    GROUP BY f.corp_code, f.bsns_year, f.reprt_code
)
SELECT b.corp_code, c.corp_name, b.bsns_year, b.reprt_code, b.equity,
       CASE WHEN b.capital > 0
            THEN ROUND(100.0 * (b.capital - b.equity) / b.capital, 1)
            END AS impairment_pct
FROM bs b
JOIN companies c USING (corp_code)
WHERE (b.equity < 0
       OR (b.capital > 0 AND 100.0 * (b.capital - b.equity) / b.capital >= 50))
  AND c.corp_name !~ '스팩|기업인수목적';

-- 뷰가 무거워 anon 공개는 하지 않는다. 점수 스크립트에서 테이블로 굳힌 뒤 공개한다.
REVOKE ALL ON quarterly_critical FROM anon;
ALTER VIEW quarterly_critical SET (security_invoker = off);
