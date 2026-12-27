-- OpenDART 기업 신용 리스크 신호 탐지: 1단계 수집·적재 스키마
-- STEP 1 실제 응답 확인(2026-12-27) 결과를 근거로 설계했다.
--
-- 설계 원칙
-- 1. jsonb 덩어리 금지. 모든 데이터는 컬럼으로 쪼갠다.
-- 2. 이력을 덮어쓰지 않는다. 기업 정보 변경은 company_history에 남긴다.
-- 3. 멱등성. 같은 수집이 두 번 돌아도 중복 행이 생기지 않게 PK로 막는다.
-- 4. 재무제표는 계정 세로(long) 형태. 한 행 = 기업 1개 × 연도 1개 × 보고서 1개
--    × 연결/별도 1개 × 재무제표 종류 1개 × 계정 1개.
--    API 응답 한 행에는 당기·전기·전전기 금액이 같이 오지만, 당기 금액만
--    그 연도 행으로 저장한다. 전기 금액은 전년 보고서의 당기와 겹친다.

-- 기업 마스터. corpCode.xml 응답 필드 5개를 그대로 컬럼으로 나눴다.
CREATE TABLE IF NOT EXISTS companies (
    corp_code    CHAR(8) PRIMARY KEY,          -- 고유번호. 앞자리 0 유지가 중요해 문자열
    corp_name    TEXT NOT NULL,                -- 회사명
    corp_eng_name TEXT,                        -- 영문 회사명
    stock_code   CHAR(6),                      -- 종목코드. 비상장은 NULL (응답의 빈 문자열을 변환)
    is_listed    BOOLEAN GENERATED ALWAYS AS (stock_code IS NOT NULL) STORED,
    modify_date  DATE,                         -- 고유번호 정보 최종 수정일 (응답 YYYYMMDD 변환)
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_companies_stock_code ON companies (stock_code);
CREATE INDEX IF NOT EXISTS idx_companies_is_listed ON companies (is_listed);

COMMENT ON TABLE companies IS '기업 마스터. corpCode.xml 전체 목록 중 수집 대상을 적재한다.';
COMMENT ON COLUMN companies.corp_code IS 'OpenDART 고유번호 8자리. 종목코드와 다르다.';
COMMENT ON COLUMN companies.stock_code IS '종목코드 6자리. 비상장 기업은 NULL.';

-- 기업 정보 변경 이력. 회사명·종목코드가 바뀌어도 과거를 덮어쓰지 않는다.
CREATE TABLE IF NOT EXISTS company_history (
    corp_code   CHAR(8) NOT NULL REFERENCES companies (corp_code),
    modify_date DATE NOT NULL,
    corp_name   TEXT NOT NULL,
    stock_code  CHAR(6),
    captured_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (corp_code, modify_date)
);

COMMENT ON TABLE company_history IS '기업명·종목코드 변경 스냅샷. modify_date가 바뀔 때만 새 행이 생긴다.';

-- 공시 이력. list.json 응답 필드 9개를 컬럼으로 나눴다.
CREATE TABLE IF NOT EXISTS disclosures (
    rcept_no     CHAR(14) PRIMARY KEY,          -- 접수번호. 공시 1건의 고유 식별자
    corp_code    CHAR(8) NOT NULL REFERENCES companies (corp_code),
    corp_name    TEXT,                         -- 접수 시점 회사명 (현재명과 다를 수 있어 따로 저장)
    stock_code   CHAR(6),
    corp_cls     CHAR(1),                      -- 법인구분 Y 유가증권, K 코스닥, N 코넥스, E 기타
    report_nm    TEXT NOT NULL,                -- 보고서명
    flr_nm       TEXT,                         -- 공시 제출인명
    rcept_dt     DATE NOT NULL,                -- 접수일자 (응답 YYYYMMDD 변환)
    rm           TEXT,                         -- 비고
    collected_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_disclosures_corp_dt ON disclosures (corp_code, rcept_dt DESC);
CREATE INDEX IF NOT EXISTS idx_disclosures_rcept_dt ON disclosures (rcept_dt DESC);

COMMENT ON TABLE disclosures IS '공시 접수 이력. 매일 list.json으로 증분 수집한다.';

-- 재무제표 주요계정. fnlttSinglAcnt / fnlttMultiAcnt 응답을 세로 형태로 저장한다.
-- 연결(CFS)과 별도(OFS)는 한 응답에 같이 오므로 둘 다 저장한다.
CREATE TABLE IF NOT EXISTS financial_accounts (
    corp_code   CHAR(8) NOT NULL REFERENCES companies (corp_code),
    bsns_year   SMALLINT NOT NULL,             -- 사업연도
    reprt_code  CHAR(5) NOT NULL,              -- 11011 사업, 11012 반기, 11013 1분기, 11014 3분기
    fs_div      CHAR(3) NOT NULL CHECK (fs_div IN ('CFS', 'OFS')),  -- 연결/별도
    sj_div      CHAR(3) NOT NULL,              -- BS 재무상태표, IS 손익계산서 등
    account_nm  TEXT NOT NULL,                 -- 계정명 (예: 자산총계, 부채총계, 매출액)
    amount      BIGINT,                        -- 당기 금액. 쉼표 문자열을 숫자로 변환, 결측은 NULL
    prev_amount BIGINT,                        -- 같은 보고서의 재작성 전기 금액 (YoY 계산용)
    currency    CHAR(3) NOT NULL DEFAULT 'KRW',
    rcept_no    CHAR(14),                      -- 이 숫자가 실린 공시 접수번호
    ord         SMALLINT,                      -- 응답 내 계정 순서
    collected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (corp_code, bsns_year, reprt_code, fs_div, sj_div, account_nm)
);

CREATE INDEX IF NOT EXISTS idx_financial_year_account
    ON financial_accounts (bsns_year, reprt_code, fs_div, account_nm);
CREATE INDEX IF NOT EXISTS idx_financial_corp_year
    ON financial_accounts (corp_code, bsns_year DESC);

COMMENT ON TABLE financial_accounts IS '재무제표 주요계정 세로 형태. 조인·집계·윈도우함수 연습의 본체.';
COMMENT ON COLUMN financial_accounts.amount IS '당기 금액만 저장한다. 전기·전전기 금액은 전년 행과 겹쳐 저장하지 않는다.';

-- 수집 실행 기록. "몇 개월간 매일 돌았다"는 운영 증거가 된다.
CREATE TABLE IF NOT EXISTS collection_runs (
    id            BIGSERIAL PRIMARY KEY,
    job_type      TEXT NOT NULL,               -- backfill, daily_ingest 등
    target        TEXT,                        -- 수집 범위 설명 (예: 2021-2025 사업보고서)
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'success', 'partial', 'failed')),
    rows_fetched  INTEGER NOT NULL DEFAULT 0,
    rows_upserted INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_collection_runs_started ON collection_runs (started_at DESC);

COMMENT ON TABLE collection_runs IS '수집 실행 로그. 성공·실패와 처리 행 수를 남긴다.';

-- 분석용 대표 재무제표 뷰. 기업·연도 단위로 연결(CFS) 우선, 없으면 별도(OFS).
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
