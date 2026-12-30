-- 에이전트 매일 판단 기록. daily_run.py의 JSONL 로그를 DB에도 쌓기 위한
-- 테이블이다. 파일 로그가 원본이고, 이 테이블은 조회/대시보드용 사본이다.
-- 적용은 수동으로 한다(apply_migration이 매일 전부 적용하므로 멱등하게 작성).

CREATE TABLE IF NOT EXISTS agent_decisions (
    id              BIGSERIAL PRIMARY KEY,
    decision_date   DATE NOT NULL,
    run_at          TIMESTAMPTZ,
    stock_code      CHAR(6) NOT NULL,
    corp_name       TEXT,
    band            TEXT,              -- safe/grey/distress/critical/unknown/stale
    z2              NUMERIC,
    impairment_pct  NUMERIC,
    bsns_year       INTEGER,
    blocked         BOOLEAN NOT NULL,  -- 규칙 엔진 차단 여부
    reason          TEXT,
    llm_warning     INTEGER,           -- 공시 경고 단계 0/1/2 (차단 종목은 NULL)
    short_term_decision TEXT,          -- PASS/DEFER/EXCLUDE (단기 층 판정)
    short_term_multiplier NUMERIC,     -- 변동성 익스포저 통제 계수
    short_term_reasons TEXT,
    weight_pct      NUMERIC,           -- 최종 비중(%). 차단/연기/제외는 0
    base_weight_pct NUMERIC,           -- 단기 층 적용 전 비중(%)
    order_amount_krw BIGINT,
    order_qty       INTEGER,
    ordered         BOOLEAN NOT NULL DEFAULT FALSE,
    order_status    TEXT,              -- blocked/deferred/dry_run/주문 응답 등
    ord_no          TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (decision_date, stock_code, run_at)
);

CREATE INDEX IF NOT EXISTS idx_agent_decisions_date
    ON agent_decisions (decision_date DESC);
CREATE INDEX IF NOT EXISTS idx_agent_decisions_stock
    ON agent_decisions (stock_code, decision_date DESC);

-- 공개 대시보드에서 집계만 읽을 수 있게 anon SELECT를 연다.
-- 쓰기는 서비스 키(로컬 스크립트)만 한다. 계좌번호/키는 이 테이블에 없다.
ALTER TABLE agent_decisions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS agent_decisions_anon_select ON agent_decisions;
CREATE POLICY agent_decisions_anon_select ON agent_decisions
    FOR SELECT TO anon USING (true);
GRANT SELECT ON agent_decisions TO anon;
