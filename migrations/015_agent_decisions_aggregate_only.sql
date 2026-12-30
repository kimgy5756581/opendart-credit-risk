-- agent_decisions 익명 권한 축소.
-- 011은 "집계만"이라 적어 놓고 테이블 전체 SELECT를 anon에 열었다.
-- 종목·주문번호·금액이 그대로 읽히는 구멍이라, 원본 테이블 익명
-- 접근을 끊고 날짜별 집계 뷰만 공개한다. apply_migration이 전체를
-- 순서대로 재적용하므로 이 파일이 011 뒤에서 항상 마지막으로
-- 권한을 확정한다(멱등).

DROP POLICY IF EXISTS agent_decisions_anon_select ON agent_decisions;
REVOKE ALL ON agent_decisions FROM anon;

CREATE OR REPLACE VIEW agent_decisions_daily AS
SELECT
    decision_date,
    COUNT(*) AS decisions,
    COUNT(*) FILTER (WHERE blocked) AS blocked,
    COUNT(*) FILTER (WHERE ordered) AS ordered
FROM agent_decisions
GROUP BY decision_date;

REVOKE ALL ON agent_decisions_daily FROM PUBLIC;
GRANT SELECT ON agent_decisions_daily TO anon;
