# 키 분리·권한 회수 절차 (미적용)

목적: 공개 anon 키로 `credit_events` 원본(기업·접수번호)을 직접
조회할 수 있는 경로를 닫는다. 화면에서 표를 지우는 것만으로는
닫히지 않는다.

## 현재 상태 (2027-01-01 확인)

- 에이전트 조회 5곳(candidates·disclosure_check 2곳·guardrail·
  ml_brake)은 `SUPABASE_SERVICE_ROLE_KEY`가 있으면 그것을,
  없으면 `SUPABASE_ANON_KEY`를 쓴다. 키가 없으면 기존과 동일하게
  동작하므로 이 준비만으로 운영은 깨지지 않는다.
- 노트북 `.env`에는 아직 service_role 키가 없다(이름만 확인).
- 키가 둘 다 없으면 `agent/daily_run.py`의 `load_env()`가
  대시보드 HTML에서 anon 키를 뽑아 쓴다(.env는 루트와
  `agent/` 두 곳에서만 찾는다). 회수 뒤 폴백이 일어나면
  후보 조회는 신규 매수를 막지만 ML 점수는 브레이크 없이
  진행하므로, 검증은 에이전트 실행 위치에서 `load_env()`를
  돌린 뒤 service_role 키가 잡히는지로 한다.
- 018·019·020·021·998·999 SQL은 이 폴더에 격리돼 있어 매일
  워크플로가 자동 적용하지 않는다.

## 적용 순서 (순서 변경 금지)

0. 998 리허설 뒤 998을 `migrations/`로 옮겨 적용한다.
   키 분리 전에도 안전하다. 리허설 명령:

       sed 's/raise exception/raise notice/' \
         pending_migrations/999_public_exposure_guard.sql > /tmp/999_diag.sql
       psql "$DATABASE_URL" -v ON_ERROR_STOP=1 <<'SQL'
       BEGIN;
       \i pending_migrations/998_public_default_revoke.sql
       \i /tmp/999_diag.sql
       select defaclobjtype, defaclacl from pg_default_acl;
       -- service_role만 남아야 한다. anon/authenticated가 남으면
       -- DATABASE_URL 사용자가 기본 권한 소유자가 아니라는 뜻이라
       -- 998의 기본 권한 회수가 효과가 없다(새 표는 999가 잡는다).
       ROLLBACK;
       SQL

   기대: 에러 없음, NOTICE는 credit_events·audit_opinions
   관련 행만.

1. Supabase 대시보드에서 service_role 키를 복사해 노트북
   `.env`에 `SUPABASE_SERVICE_ROLE_KEY=`로만 넣는다.
   채팅·깃·공개 파일에 넣지 않는다.
2. 읽기 전용 검증: 에이전트를 실제로 실행하는 위치에서
   `load_env()`를 돌린 뒤 `SUPABASE_SERVICE_ROLE_KEY`가
   잡히는지(HTML anon 폴백이 아닌지) 확인하고, 에이전트
   조회가 service_role로 성공하는지 확인한다(공시 경고·
   후보·가드레일·ML 점수 조회).
3. `migrations/006_public_read.sql`에서 credit_events 정책·
   GRANT를 빼고, 018을 `migrations/`로 옮긴다.
   (전 파일 한 트랜잭션이라 018만 옮겨도 되살아나지는 않지만,
   006만 고치면 기존 권한이 회수되지 않은 채 남는다.)
4. 마이그레이션 적용 후 확인:
   - anon 키로 credit_events 조회가 42501로 막힌다.
   - 공개 대시보드 점수·차트(companies·risk_scores 등)는 정상이다.
   - 에이전트 읽기 전용 조회가 여전히 성공한다.
5. `audit_opinions` 회수는 같은 배치에 묶지 않는다. 018 적용 후
   ingest 재적용이 한 번 성공한 뒤에도 42501이 유지되고, 아래 진단판을 통과하면, 014에서 anon 정책·GRANT를 빼는
   수정과 019를 `migrations/`로 옮기는 것을 한 커밋으로 적용한다.
   019는 새 DB 기본 권한 회수용으로 상주한다. 적용 뒤 anon 직접
   조회·임베딩 조회 42501, risk_scores.audit_opinion_class
   200을 확인하고, 다음 ingest 성공 뒤 다시 확인한다.
6. 020 이동+012/013 anon 정책·GRANT 제거+999 허용 목록에서
   두 표 제거를 한 커밋으로, 019와 별도 배치로 적용한다.
7. 999 이동+ingest.yml 단계 분리를 한 커밋으로 적용한다.
   6과 7을 합치면 999 첫 실패 원인이 갈리지 않는다.

## 뷰·MV·함수 점검 (진단판으로 대체됨, 참고용)

원본만 회수해도 security_invoker=on이 아닌 뷰·MV나 anon 실행
가능한 SECURITY DEFINER 함수가 원본을 읽으면 막히지 않는다.
DATABASE_URL로 아래 두 쿼리를 돌려 구멍 행이 없는지 확인한다.
걸린 객체가 있으면 그 객체를 회수 범위에 넣은 뒤 진행한다.

    -- A. 원본을 참조하는 뷰·MV (구멍: anon_select=true이면서
    --    invoker=false 또는 relkind='m')
    select distinct c.oid::regclass as obj, c.relkind,
           coalesce(c.reloptions::text,'')
             ~ 'security_invoker=(on|true)' as invoker,
           has_table_privilege('anon', c.oid, 'select') as anon_select
    from pg_depend d
    join pg_rewrite r on r.oid = d.objid
    join pg_class c   on c.oid = r.ev_class
    where d.classid = 'pg_rewrite'::regclass
      and d.refobjid in ('public.audit_opinions'::regclass,
                         'public.credit_events'::regclass)
      and c.oid <> d.refobjid;

    -- B. 원본을 읽는 함수 (구멍: definer=true이면서 anon_exec=true)
    select p.oid::regprocedure, p.prosecdef as definer,
           has_function_privilege('anon', p.oid, 'execute') as anon_exec
    from pg_proc p join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = 'public' and p.prokind in ('f', 'p')
      and (pg_get_functiondef(p.oid) ilike '%audit_opinions%'
           or pg_get_functiondef(p.oid) ilike '%credit_events%');

## 되돌리기

문제가 생기면 018을 다시 이 폴더로 옮기고 006의 credit_events
정책·GRANT를 복원한 뒤 마이그레이션을 재적용한다. 019도
마찬가지다: 019를 이 폴더로 옮기고 014의 anon 정책·GRANT를
복원한 뒤 재적용한다. 020은 이 폴더로 되돌리고 012/013의
anon 정책·GRANT와 999 허용 목록의 두 표를 복원한 뒤
재적용한다.
주의: 018/020 적용 뒤에는 service_role 키를 제거하지 않는다.
키를 빼면 anon으로 폴백하는데 anon은 이미 막혀 있어 공시
조회 실패(의무 매도는 실행, 축소 매도는 보류), 후보 조회
실패(신규 매수 차단), ML
브레이크 해제가 일어난다. "키 제거만으로 기존 경로로
돌아간다"는 회수 적용 전에만 맞는 말이다.

## 018 적용 전 리허설 (가드 예외가 그날 채점을 멈추므로 필수)

ingest.yml은 수집 뒤 한 단계에서 apply_migration.py와
score_companies.py를 이어 실행하므로, 018 가드가 예외를 내면
그날 risk_scores 스냅샷과 ML 브레이크 채점이 빠진다. 에이전트는
스냅샷이 3일 초과로 낡을 때만 신규 선택을 막으므로 하루 낡은
점수로는 그대로 매매한다. 그래서 018을 push하기 전에 읽기 전용
확인 2건과 롤백 리허설을 먼저 한다.

    select oid::regprocedure, prokind from pg_proc
    where proname = 'rebuild_credit_events';
    -- 기대: rebuild_credit_events() | p
    select has_table_privilege('service_role',
             'public.credit_events', 'select'),
           has_table_privilege('service_role',
             'public.companies', 'select');
    -- 기대: t | t

    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 <<'SQL'
    BEGIN;
    \i pending_migrations/018_credit_events_anon_revoke.sql
    ROLLBACK;
    SQL

push 직후에는 workflow_dispatch로 실행해 전 단계 녹색과
risk_scores 최신 날짜가 당일인지 확인하고, 다음 cron 뒤에도
anon 42501 유지를 다시 확인한다.

## 999 최종 공개 노출 가드 (018·019 뒤)

`999_public_exposure_guard.sql`은 권한을 바꾸지 않는 검사
전용 파일이다. 허용 목록(대시보드·에이전트 공개 객체 8개) 밖
테이블·뷰·MV에 anon/authenticated/PUBLIC 읽기·쓰기 권한이나
공개 정책이 있으면 예외를 내 적용 전체를 롤백한다.
018·019 적용·검증 전에는 credit_events·audit_opinions가
허용 목록 밖 공개 상태라 가드가 매일 실패하므로, 두 회수가
끝난 뒤에만 `migrations/`로 옮긴다. 옮기기 전에 읽기 전용
롤백 리허설로 통과를 먼저 확인한다(기본 권한으로
authenticated에 열려 있는 객체가 있으면 여기서 드러난다.
그 경우 회수 파일을 먼저 추가하고 가드를 다시 리허설한다).

candidate_inputs·ml_brake_scores는 대시보드가 읽지 않고
에이전트만 읽으므로 키 분리 뒤 회수할 수 있다. 회수 준비본
`020_candidate_ml_anon_revoke.sql`이 이 폴더에 격리돼 있다
(2027-01-01 준비, 미적용). 적용은 019와 같은 배치로 묶지
않고, 019 검증 뒤 service_role 읽기 전용 조회(후보·ML 점수)
성공과 롤백 리허설을 거친 뒤, 020을 `migrations/`로 옮기는
것과 999 허용 목록(allowed 배열)에서 두 표를 빼는 것을 한
커밋으로 한다(999 8번 service_role 검사는 유지, "공개 객체
8개" 표기는 6개로 수정). 같은 커밋에서 012/013의 anon
정책·GRANT 줄을 빼고 020은 상주한다. 적용 뒤 첫 에이전트
실행 JSON 로그의 ml_score_error와 후보 error가 null인지도
확인한다.
결정·적용 전에는 허용 목록에 남겨 둔다.

998은 999 직전 파일이다. Supabase 기본 권한이 남아 있으면
authenticated가 비공개 원본을 읽고 definer 함수를 rpc로
실행할 수 있어, 999만으로는 첫날부터 매일 실패한다. 998은
credit_events·audit_opinions의 anon 접근을 건드리지 않으므로
키 분리 전에 먼저 적용해도 된다. 적용 전 진단판으로 현재
상태를 한 번에 본다(위반을 예외 대신 전부 출력):

    sed 's/raise exception/raise notice/' \
      pending_migrations/999_public_exposure_guard.sql > /tmp/999_diag.sql
    psql "$DATABASE_URL" -f /tmp/999_diag.sql

이 진단판은 위 뷰·MV·함수 점검 A·B도 대체한다(직접 참조만
보는 A는 definer 뷰 2단 체인을 놓친다). 998 적용 뒤 018 전에는
credit_events·audit_opinions 관련 행만 나오는 것이 정상이고,
998 전이고 기본 권한이 남아 있으면 authenticated 행이 수십 개
나오는 것이 정상이다(그게 998이 필요한 이유다).

전체 순서는 0) 998, 1~4) 키 분리+018, 5) 019,
6) 020 이동+012/013 anon 정책·GRANT 제거+999 허용 목록에서
두 표 제거(한 커밋, 019와
별도 배치), 7) 999 이동+ingest.yml 단계 분리(한 커밋)이다.
6과 7을 한 커밋으로 합치면 999 첫 실패 원인이 020인지
기존 노출인지 갈리지 않으므로 나누는 쪽을 기본으로 한다.
대시보드용 표를 새로 만들 때는 생성 마이그레이션에 명시
GRANT SELECT ... TO anon을 반드시 적는다(998이 기본 부여를
끊었으므로 없으면 대시보드만 조용히 닫히고, 999 9번이 잡는다).

999를 옮길 때는 ingest.yml의 마이그레이션+채점 한 단계를
분리하는 수정도 같이 한다. 가드 실패 시 롤백되는 것은 그날
마이그레이션뿐이고 DB는 전날 상태로 남으므로, 채점은 전날
스키마로 진행하고 워크플로만 빨간불로 남기는 편이 낫다.

마이그레이션 파일명은 3자리 숫자를 유지한다. apply_migration.py가
문자열 정렬이라 1000_x.sql이 999_보다 앞에 온다.

## 021 equity 열 (권한 회수와 무관, 단독 적용 가능)

`021_risk_scores_equity.sql`은 risk_scores에 자본총계 열을
추가한다. guardrail/sell_rules의 자본 음수 재확인이 이 열이
없어 죽어 있었다. 적용 순서는 위 0~7과 무관하고, 적용 전에도
채점·조회는 옛 열 목록으로 폴백한다. 적용 뒤 다음 채점에서
값이 채워져야 재확인이 실제로 산다. 개장 전 필수 아님.

## 022 retry_attempts (권한 회수와 무관, 사용자 동의 전 적용 금지)

`022_retry_attempts.sql`은 partial 재수집 시도 이력 표다.
대상 도출은 무스키마(disclosures·결측 상태) 그대로이고 이 표는
선택 순서 정렬 힌트만 제공한다(정렬은 전체 횟수가 아니라
필요한 엔드포인트별 횟수를 쓴다). 적용 전에는 코드가 홈 슬롯
순서로 떨어지고 `retry_attempt_state_missing` partial을 남기며,
적용 뒤에는 덜 시도한 대상 우선 순서가 된다. 옛 초안 표가
있으면 파일 안 ALTER TABLE ADD COLUMN IF NOT EXISTS가
엔드포인트 컬럼과 `legacy_attempt_count`(옛 전체 횟수
대리값을 실제 기록과 구분해 보존하는 컬럼)를 보강하고,
조건부 백필 UPDATE가 엔드포인트 기록 없는 옛 행의 전체
횟수를 대리값으로 옮긴다. 파일은 재적용해도 안전하지만,
코드가 `legacy_attempt_count`를 읽으므로 옛 초안을 수동
적용한 환경에서는 코드 동기화와 함께 이 파일을 다시
적용해야 한다. `migrations/`로 옮기면
ingest 워크플로가 자동 적용하므로, 옮기는 것 자체가 운영
적용 결정이다. 022는 권한 회수 순서와 무관하게 단독으로
옮길 수 있다. anon 권한은 주지 않고 999 허용 목록에도
넣지 않는다. 022와 999를 같은 커밋으로 함께 옮기는 것은
비권고다: 014의 anon 정책이 남아 있으면 999 가드가 매일
실패하고 022 적용 문제와 원인 분리가 안 돼 롤백 범위가
커진다. 999 이동은 위 순서를 따로 따른다.
