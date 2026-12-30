-- 감사의견 차단 신호: 사업보고서 감사의견(의견거절/부적정/한정/적정)을
-- 기업·사업연도 단위로 저장한다.
--
-- 감사의견은 사업보고서 안에 있어 신호일(signal_dt)과 같은 날 알려진다.
-- 그래서 라벨(신호일 뒤 365일 이벤트)에는 넣지 않는다. 같은 날 정보를
-- 예측 성공으로 세는 순환을 피하기 위해서다. 대신 매수 판단 시점에
-- 이미 알려진 정보이므로 차단 신호로 쓴다: score_companies.py가 같은
-- 사업연도 의견이 의견거절/부적정이면 band를 critical로 판정한다.
-- credit_events와 분리해 라벨 재구축(rebuild_credit_events)에
-- 영향받지 않는다. 라벨 정의는 이 마이그레이션으로 바뀌지 않는다.
-- apply_migration.py가 전체 마이그레이션을 다시 적용하므로 멱등하게 쓴다.

CREATE TABLE IF NOT EXISTS audit_opinions (
    corp_code     CHAR(8) NOT NULL REFERENCES companies (corp_code),
    bsns_year     INT NOT NULL,
    opinion_class TEXT NOT NULL
        CHECK (opinion_class IN
               ('clean', 'qualified', 'disclaimer', 'adverse', 'other')),
    opinion_raw   TEXT,
    adtor         TEXT,
    rcept_no      CHAR(14),
    emphs_matter  TEXT,
    collected_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (corp_code, bsns_year)
);

CREATE INDEX IF NOT EXISTS idx_audit_opinions_class_year
    ON audit_opinions (opinion_class, bsns_year);

-- 점수 스냅샷에 그 사업연도 감사의견 분류를 같이 남긴다.
-- 가드레일이 차단 사유를 자본잠식과 구분해 말할 수 있게 한다.
ALTER TABLE risk_scores
    ADD COLUMN IF NOT EXISTS audit_opinion_class TEXT;

-- 공개 공시에서 파생한 전 기업 감사의견이라 anon SELECT를 연다.
-- 보유/주문 정보는 이 테이블에 없다.
ALTER TABLE audit_opinions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS audit_opinions_anon_select ON audit_opinions;
CREATE POLICY audit_opinions_anon_select ON audit_opinions
    FOR SELECT TO anon USING (true);
GRANT SELECT ON audit_opinions TO anon;

NOTIFY pgrst, 'reload schema';
