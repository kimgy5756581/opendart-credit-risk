-- 5차 검수 반영: 공개 권한 최소화
-- 확인 결과 anon 쓰기 권한은 없었지만, 이중 안전장치로 전부 조인다.

ALTER TABLE financial_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE disclosures ENABLE ROW LEVEL SECURITY;
ALTER TABLE event_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE company_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_params ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON credit_signals, labels FROM anon;
REVOKE ALL ON collection_runs FROM anon;
GRANT SELECT (id, job_type, status, started_at, finished_at, rows_fetched, rows_upserted)
    ON collection_runs TO anon;
