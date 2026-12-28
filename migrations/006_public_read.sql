-- 대시보드 공개 읽기: anon 역할은 아래 테이블 SELECT만 가능.
-- 쓰기는 계속 DATABASE_URL(소유자)로만 한다.

ALTER TABLE companies ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE collection_runs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS public_read ON companies;
CREATE POLICY public_read ON companies FOR SELECT TO anon USING (true);
DROP POLICY IF EXISTS public_read ON risk_scores;
CREATE POLICY public_read ON risk_scores FOR SELECT TO anon USING (true);
DROP POLICY IF EXISTS public_read ON credit_events;
CREATE POLICY public_read ON credit_events FOR SELECT TO anon USING (true);
DROP POLICY IF EXISTS public_read ON collection_runs;
CREATE POLICY public_read ON collection_runs FOR SELECT TO anon USING (true);

GRANT SELECT ON companies, risk_scores, credit_events, collection_runs TO anon;
GRANT SELECT ON watchlist, credit_signals, labels TO anon;
