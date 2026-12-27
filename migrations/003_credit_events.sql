-- 2단계: 신용 이벤트 라벨
-- 규칙을 코드가 아니라 데이터로 둬서, 규칙을 고쳐도 재수집 없이
-- SQL 한 번으로 라벨을 다시 만들 수 있게 한다.

CREATE TABLE IF NOT EXISTS event_rules (
    rule_id    TEXT PRIMARY KEY,
    pattern    TEXT NOT NULL,       -- 보고서명에 이 문자열이 있으면 후보
    exclude    TEXT,                -- 이 정규식에 걸리면 제외 (해제, 취소 등)
    event_type TEXT NOT NULL,
    severity   SMALLINT NOT NULL    -- 3 상폐·회생·부도, 2 관리종목·감사의견, 1 거래정지
);

INSERT INTO event_rules (rule_id, pattern, exclude, event_type, severity) VALUES
    ('delisting',    '상장폐지',       '해제|취소|철회|이의신청|관련|우려|정리매매|사유|여부|심사|안내|기간변경', 'delisting', 3),
    ('rehab',        '회생절차',       '해제|취소|철회|종결|폐지', 'rehab',        3),
    ('bankruptcy',   '부도',           '해제|취소',               'bankruptcy',   3),
    ('admin_issue',  '관리종목지정',   '해제|취소|철회|우려',     'admin_issue',  2),
    ('audit_opinion','감사의견',       '적정',                    'audit_opinion',2),
    ('trading_halt', '거래정지',       '해제|취소|무상증자|병합|분할|액면|감자|전자등록|풍문|기간변경', 'trading_halt', 1),
    ('dissolution',  '해산',           '취소|철회',               'dissolution',  3)
ON CONFLICT (rule_id) DO UPDATE SET
    pattern = EXCLUDED.pattern,
    exclude = EXCLUDED.exclude,
    event_type = EXCLUDED.event_type,
    severity = EXCLUDED.severity;

CREATE TABLE IF NOT EXISTS credit_events (
    rcept_no   CHAR(14) PRIMARY KEY REFERENCES disclosures (rcept_no),
    corp_code  CHAR(8) NOT NULL REFERENCES companies (corp_code),
    event_type TEXT NOT NULL,
    severity   SMALLINT NOT NULL,
    event_dt   DATE NOT NULL,
    rule_id    TEXT NOT NULL REFERENCES event_rules (rule_id)
);

CREATE INDEX IF NOT EXISTS idx_credit_events_corp_dt
    ON credit_events (corp_code, event_dt);

-- 규칙으로 credit_events를 다시 만드는 쿼리 (규칙 수정 후 실행)
-- INSERT INTO credit_events (rcept_no, corp_code, event_type, severity, event_dt, rule_id)
-- SELECT d.rcept_no, d.corp_code, r.event_type, r.severity, d.rcept_dt, r.rule_id
-- FROM disclosures d
-- JOIN event_rules r
--   ON d.report_nm LIKE '%' || r.pattern || '%'
--  AND (r.exclude IS NULL OR d.report_nm !~ r.exclude)
-- ON CONFLICT (rcept_no) DO NOTHING;

-- 라벨 뷰: 사업보고서 최초 접수일(signal_dt) 이후 365일 안에
-- severity 2 이상 이벤트가 있으면 y=1. 관측 기간이 끝나지 않았으면 y=NULL.
CREATE OR REPLACE VIEW labels AS
WITH sig AS (
    SELECT corp_code,
           substring(report_nm from '사업보고서\s*\((\d{4})\.')::int AS bsns_year,
           MIN(rcept_dt) AS signal_dt
    FROM disclosures
    WHERE report_nm ~ '^(\[[^\]]+\])*\s*사업보고서\s*\('
    GROUP BY corp_code, bsns_year
)
SELECT s.corp_code,
       s.bsns_year,
       s.signal_dt,
       CASE WHEN s.signal_dt + 365 > CURRENT_DATE THEN NULL
            WHEN EXISTS (SELECT 1 FROM credit_events e
                         WHERE e.corp_code = s.corp_code AND e.severity >= 2
                           AND e.event_dt > s.signal_dt
                           AND e.event_dt <= s.signal_dt + 365) THEN 1
            ELSE 0 END AS y,
       EXISTS (SELECT 1 FROM credit_events e
               WHERE e.corp_code = s.corp_code AND e.severity >= 2
                 AND e.event_dt BETWEEN s.signal_dt - 365 AND s.signal_dt
              ) AS already_distressed
FROM sig s;

ALTER VIEW labels SET (security_invoker = on);
