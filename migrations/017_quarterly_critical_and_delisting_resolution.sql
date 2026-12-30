-- 2026-12-30 클로드 최신 재검수 최소 목록 반영.
--
-- 1) 분기 critical 자본잠식 정의 오류 수정(치명).
--    기존 quarterly_critical 뷰(010)는 -이익잉여금/자본금으로
--    자본잠식을 계산해 자본잉여금을 빼먹었다. 자본잉여금이 큰
--    공모 기업은 이익잉여금이 음수이기만 해도 critical로 차단되고
--    보유 시 의무 전량 매도까지 갈 수 있었다. 연간
--    credit_signals(005)와 같은 정의 (자본금-자본총계)/자본금으로
--    교체한다. 010 파일도 같은 내용으로 고쳤다(신규 설치용).
-- 2) "상장폐지 사유 해소" 같은 좋은 공시가 delisting severity 3
--    으로 오탐돼 장중 의무 매도+90일 재진입 금지를 유발했다.
--    delisting 제외 목록에 '해소'를 추가한다. delisting_cause는
--    DB(009)에는 이미 '해소'가 있었고 코드 사본에만 빠져 있어
--    코드 쪽을 맞췄다(agent/disclosure_check.py EVENT_RULES).
--    적용 뒤 rebuild_credit_events()를 호출해 credit_events를
--    다시 만들어야 옛 오탐 행이 사라진다.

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

REVOKE ALL ON quarterly_critical FROM anon;
ALTER VIEW quarterly_critical SET (security_invoker = off);

UPDATE event_rules
SET exclude = '해제|취소|철회|해소|이의신청|관련|우려|정리매매|여부|안내|기간변경|이전상장|합병|자진'
WHERE rule_id = 'delisting';
UPDATE event_rules
SET exclude = '해제|취소|철회|해소|개선기간'
WHERE rule_id = 'delisting_cause';
