-- 022: partial 재수집 시도 이력 (미적용 격리본, 사용자 동의 전 적용 금지)
--
-- 왜: 재시도 대상 도출은 disclosures와 결측 상태에서 무스키마로
-- 되지만, 하루 상한 50건 안에서 누구를 먼저 시도할지는 시도
-- 이력이 없으면 보장할 수 없다. 홈 슬롯만으로는 복수 접수일
-- 집단·무작위 코드·실행 누락에서 용량 안인데도 한 번도
-- 선택되지 않는 기업이 남았다(챗지피티 v4 H1, 클로드 v4 M-1).
-- 기존 테이블 재사용 검토: collection_runs.error_message는
-- 절단되는 실행 단위 JSON이라 기업별 이력을 복원할 수 없고,
-- audit_opinions·financial_accounts의 collected_at은 성공
-- 적재 때만 갱신돼 실패 시도를 남기지 못한다.
--
-- 성격: 정렬 힌트 전용이다. 대상 존재는 이 표가 아니라
-- disclosures·결측 상태에서 도출하므로, 이 표가 없거나
-- 이력이 유실·초기화돼도 대상이 사라지지 않는다. 코드
-- (scripts/daily_ingest.py)는 표가 없으면 홈 슬롯 순서로
-- 떨어지고 retry_attempt_state_missing partial을 남기며,
-- 표가 있어도 나이 8일 이상인데 필요한 엔드포인트 중
-- 유효 횟수가 0인 쪽이 실행 후에도 기록·복구되지 않은
-- 대상(만료 제외)이 있으면 retry_attempt_unrecorded_old
-- partial을 남긴다. 후보는 전체 횟수가 아니라
-- 엔드포인트별로 본다(챗지피티 v8 L1: 이전 실행에서
-- 한쪽만 기록된 대상도 다른 쪽이 후보). 그 실행에서
-- 기록·복구된 엔드포인트와 실행 전부터 기록이 있던
-- 엔드포인트는 경보 대상이 아니다(챗지피티 v5 M3,
-- 클로드 v5 L-3).
--
-- 적용: pending_migrations/README.md의 권한 회수 순서와
-- 무관하게 단독 적용 가능하나, 운영 반영 전 사용자 동의가
-- 필요하다. migrations/로 옮기면 ingest 워크플로가 매일
-- 자동 적용하므로, 옮기는 커밋 자체가 적용 결정이다.
-- 적용 뒤에는 anon 권한을 주지 않는다(내부 운영 상태이며
-- 공개 대시보드가 읽지 않는다). 999 가드 허용 목록에도
-- 넣지 않는다.
--
-- 동시 실행(챗지피티 v5 M2·v6 M1): 두 실행이 같은 기업을
-- 중복 선택하면 API 호출이 중복될 수 있다. 기록 쪽 최소
-- 방어로 attempt_count는 하루 한 번만 늘고(같은 날 재기록은
-- 증가 없음), last_attempt_on은 GREATEST로 유지돼 과거로
-- 되돌아가지 않는다. 엔드포인트별 횟수(audit/fin)는 중복
-- 호출까지 셀 수 있다. 동시 실행 자체를 막는 advisory
-- lock은 구현하지 않았고, 설계는 audit.md v6 절에
-- 구체화했다(단일 워크플로 전제, 수동 실행 겹침 시 필요).
-- audit_attempt_count/fin_attempt_count는 어느 엔드포인트를
-- 실제로 불렀는지 구분하기 위한 컬럼이다(클로드 v5 L-4).
-- 정렬도 전체 횟수가 아니라 필요한 엔드포인트별 횟수를
-- 쓴다(v6 공통 지적). 적용 자체는 사용자 결정 사항이다.
--
-- 옛 초안 표가 이미 있으면 CREATE TABLE IF NOT EXISTS만으로
-- 새 컬럼이 생기지 않아 이력 읽기·기록이 전부 실패한다
-- (클로드 v6 L-2). 그래서 아래 ALTER TABLE ADD COLUMN
-- IF NOT EXISTS로 컬럼을 보강한다. 새 표에서는 이미 있는
-- 컬럼이라 아무 일도 하지 않는다.
--
-- legacy_attempt_count(클로드 v7 L-2): 옛 초안 행은 전체
-- 횟수만 있고 어느 엔드포인트를 불렀는지 모른다. 전체
-- 횟수를 양쪽 대리값으로 쓰다가 한쪽 기록이 붙는 순간
-- 다른 쪽이 미시도(0)로 둔갑하는 왜곡을 막기 위해,
-- 대리값을 이 컬럼에 따로 보존한다. 아래 백필 UPDATE가
-- 엔드포인트 기록이 0/0인 옛 행의 전체 횟수를 옮기고,
-- 백필 전에 첫 실제 기록이 붙는 경우도 기록 SQL이 전이
-- 시점에 같은 값을 확정한다. 유효 횟수는 실제 기록+
-- 대리값이다. 대리값이 실제 옛 횟수의 상한이라는 설명은
-- 하루 엔드포인트당 최대 1회 호출 전제에서만 성립한다
-- (챗지피티 v8 L2): attempt_count는 하루 한 번만
-- 늘어나므로 같은 날 중복 호출이 있었으면 실제 옛
-- 횟수가 대리값을 넘어 과소평가할 수 있고, 그 초과분은
-- 전체 횟수로 bounded 되지 않는다. 전제가 성립하면
-- 과대평가 방향으로만 왜곡된다. 이미 전이돼 한쪽만
-- 기록이 붙은 옛 행은 대리값을 복원할 수 없다. 이 파일은
-- 여러 번 적용해도 안전하다(컬럼 추가·백필 모두 조건부).
-- 다만 코드가 legacy 컬럼을 읽으므로, 옛 초안을 수동
-- 적용한 환경에서는 코드 동기화와 함께 이 파일을 다시
-- 적용해야 한다(적용 자체는 사용자 결정).
--
-- 이동 선행조건(v6 공통 확인): 022는 권한 회수 순서와
-- 무관하게 단독으로 migrations/에 옮길 수 있다. 999 허용
-- 목록에는 넣지 않는다(anon 권한이 없어 허용 목록에
-- 넣을 이유가 없고, 넣으면 공개 객체로 오인된다).
-- 022와 999를 같은 커밋으로 함께 옮기는 것은 비권고다:
-- 014의 anon 정책이 남아 있는 상태에서 999가 먼저
-- 실패하면 가드 위반으로 매일 실패하고, 원인 분리가
-- 안 돼 롤백 범위가 커진다. 999 이동은 pending README의
-- 순서(018·019 등 회수 뒤)를 따로 따른다.

CREATE TABLE IF NOT EXISTS retry_attempts (
    corp_code       CHAR(8) NOT NULL REFERENCES companies (corp_code),
    bsns_year       INT NOT NULL,
    latest_rcept_no CHAR(14) NOT NULL,
    attempt_count   INT NOT NULL DEFAULT 0
                    CHECK (attempt_count >= 0),
    audit_attempt_count INT NOT NULL DEFAULT 0
                    CHECK (audit_attempt_count >= 0),
    fin_attempt_count INT NOT NULL DEFAULT 0
                    CHECK (fin_attempt_count >= 0),
    legacy_attempt_count INT NOT NULL DEFAULT 0
                    CHECK (legacy_attempt_count >= 0),
    first_attempt_on DATE NOT NULL,
    last_attempt_on  DATE NOT NULL,
    PRIMARY KEY (corp_code, bsns_year, latest_rcept_no)
);

-- 옛 초안 표(엔드포인트 컬럼 없음) 보강. 새 표에서는 no-op.
ALTER TABLE retry_attempts
    ADD COLUMN IF NOT EXISTS audit_attempt_count
        INT NOT NULL DEFAULT 0 CHECK (audit_attempt_count >= 0),
    ADD COLUMN IF NOT EXISTS fin_attempt_count
        INT NOT NULL DEFAULT 0 CHECK (fin_attempt_count >= 0),
    ADD COLUMN IF NOT EXISTS legacy_attempt_count
        INT NOT NULL DEFAULT 0 CHECK (legacy_attempt_count >= 0);

-- 옛 초안 행의 대리값 백필. 엔드포인트 기록이 아직 없는
-- 행만 옮기므로 재적용해도 실제 기록을 덮지 않는다.
UPDATE retry_attempts
SET legacy_attempt_count = attempt_count
WHERE legacy_attempt_count = 0
  AND audit_attempt_count = 0
  AND fin_attempt_count = 0
  AND attempt_count > 0;

COMMENT ON TABLE retry_attempts IS
    'partial 재수집 시도 이력. 정렬 힌트 전용이며 대상 도출은 '
    'disclosures와 결측 상태에서 한다 (022).';
COMMENT ON COLUMN retry_attempts.latest_rcept_no IS
    '시도 당시 최신 사업보고서 접수번호. 정정 접수가 오면 새 행으로 센다.';
COMMENT ON COLUMN retry_attempts.legacy_attempt_count IS
    '옛 초안 행의 대리값. 어느 엔드포인트를 불렀는지 모르는 전체 횟수를 실제 기록과 구분해 보존한다.';

ALTER TABLE retry_attempts ENABLE ROW LEVEL SECURITY;
-- anon 정책·GRANT를 만들지 않는다. DATABASE_URL 연결만 쓴다.
REVOKE ALL ON retry_attempts FROM anon, authenticated, PUBLIC;
