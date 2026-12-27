-- 2026-12-27 Claude 검수 반영
-- 1-3: 같은 보고서의 재작성 전기 금액을 함께 저장해 YoY를 같은 보고서 기준으로 계산
ALTER TABLE financial_accounts ADD COLUMN IF NOT EXISTS prev_amount BIGINT;

COMMENT ON COLUMN financial_accounts.prev_amount
    IS '같은 보고서에 실린 전기 금액(frmtrm_amount). 재작성된 값이라 전년 보고서 당기와 다를 수 있다.';

-- 1-1: 일부 배치만 실패한 실행을 success와 구분
ALTER TABLE collection_runs DROP CONSTRAINT IF EXISTS collection_runs_status_check;
ALTER TABLE collection_runs ADD CONSTRAINT collection_runs_status_check
    CHECK (status IN ('running', 'success', 'partial', 'failed'));

-- 1-4: 기업·연도 단위로 연결(CFS) 우선, 없으면 별도(OFS)를 고르는 뷰
CREATE OR REPLACE VIEW fin_primary AS
WITH pick AS (
    SELECT corp_code, bsns_year, reprt_code,
           CASE WHEN bool_or(fs_div = 'CFS') THEN 'CFS' ELSE 'OFS' END AS fs_div
    FROM financial_accounts
    GROUP BY corp_code, bsns_year, reprt_code
)
SELECT f.*
FROM financial_accounts f
JOIN pick p USING (corp_code, bsns_year, reprt_code, fs_div);

COMMENT ON VIEW fin_primary IS '분석용 대표 재무제표. 자회사 없는 기업(OFS만 있음)이 분석에서 빠지지 않게 한다.';

-- 재검수 1-F: 뷰가 RLS를 우회하지 않게
ALTER VIEW fin_primary SET (security_invoker = on);
