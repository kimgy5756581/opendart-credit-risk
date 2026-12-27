-- 판단 루프: 매일 전 기업의 신호를 계산해 점수표에 남긴다.
-- 스냅샷을 날짜별로 쌓아야 "위험 구간에 새로 들어간 기업"을 찾을 수 있다.

CREATE TABLE IF NOT EXISTS risk_scores (
    corp_code     CHAR(8) NOT NULL REFERENCES companies (corp_code),
    snapshot_date DATE NOT NULL,
    bsns_year     INT NOT NULL,
    z2            NUMERIC,
    impairment_pct NUMERIC,
    current_ratio_pct NUMERIC,
    debt_ratio_pct NUMERIC,
    band          TEXT NOT NULL,  -- distress / grey / safe / unknown
    PRIMARY KEY (corp_code, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_risk_scores_band_date
    ON risk_scores (band, snapshot_date);

-- 현재 위험 구간 기업 목록 (가장 최근 스냅샷 기준)
DROP VIEW IF EXISTS watchlist;
CREATE VIEW watchlist AS
SELECT c.corp_name, c.stock_code, r.bsns_year, r.z2,
       r.impairment_pct, r.current_ratio_pct, r.debt_ratio_pct, r.snapshot_date
FROM risk_scores r
JOIN companies c USING (corp_code)
WHERE r.snapshot_date = (SELECT MAX(snapshot_date) FROM risk_scores)
  AND r.band = 'distress'
ORDER BY r.z2 ASC NULLS LAST;

ALTER VIEW watchlist SET (security_invoker = on);
