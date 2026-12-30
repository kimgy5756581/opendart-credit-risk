-- 머신러닝 보조 브레이크 점수: 규칙 통과(safe/grey) 종목 안에서
-- 로지스틱+랜덤포레스트 앙상블 위험 백분위와 상위 10% 표시.
-- scripts/train_ml_brake.py가 매일 수집/점수 계산 뒤에 다시 학습해
-- 이 테이블을 교체한다. 공개 공시 재무에서 파생한 전 종목 점수만
-- 담고 보유/주문 정보는 없으므로 anon SELECT를 연다.
-- apply_migration.py가 전체 마이그레이션을 다시 적용하므로 멱등하게 쓴다.

CREATE TABLE IF NOT EXISTS ml_brake_scores (
    stock_code       CHAR(6) PRIMARY KEY,
    corp_code        CHAR(8) NOT NULL,
    snapshot_date    DATE NOT NULL,
    bsns_year        INT NOT NULL,
    band             TEXT NOT NULL,
    ml_score         NUMERIC NOT NULL,
    ml_percentile    NUMERIC NOT NULL,
    ml_rank          INT NOT NULL,
    ml_pass_count    INT NOT NULL,
    ml_top_decile    BOOLEAN NOT NULL DEFAULT FALSE,
    ml_model_version TEXT NOT NULL,
    ml_train_years   TEXT,
    generated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE ml_brake_scores ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS ml_brake_scores_anon_select ON ml_brake_scores;
CREATE POLICY ml_brake_scores_anon_select ON ml_brake_scores
    FOR SELECT TO anon USING (true);
GRANT SELECT ON ml_brake_scores TO anon;

NOTIFY pgrst, 'reload schema';
