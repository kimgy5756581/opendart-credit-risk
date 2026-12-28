-- 백테스트 결과 고정 저장: 화면 숫자를 model_version에 묶는다.
CREATE TABLE IF NOT EXISTS backtest_results (
    model_version TEXT NOT NULL,
    decile INT NOT NULL,
    n INT NOT NULL,
    events INT NOT NULL,
    event_rate NUMERIC NOT NULL,
    ci_lo NUMERIC NOT NULL,
    ci_hi NUMERIC NOT NULL,
    PRIMARY KEY (model_version, decile)
);

ALTER TABLE backtest_results ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS public_read ON backtest_results;
CREATE POLICY public_read ON backtest_results FOR SELECT TO anon USING (true);
GRANT SELECT ON backtest_results TO anon;
