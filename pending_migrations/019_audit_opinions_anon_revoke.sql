-- 019: audit_opinions 공개 조회 차단 (격리 준비본, 미적용)
-- 격리 이유: scripts/apply_migration.py가 migrations/*.sql을
-- 전부 순서대로 적용하고 매일 워크플로(ingest.yml)가 이를
-- 실행하므로, migrations/에 두면 018(credit_events 회수)과
-- 같은 배치로 자동 적용된다. 실행서(key_separation runbook)는
-- 원인 분리를 위해 018 안정 뒤 별도 배치로 회수하기로 했다.
-- 그래서 pending_migrations/에 둔다.
-- 주의: migrations/014_audit_opinions.sql이 매일 재적용되며
-- audit_opinions에 anon 정책+GRANT를 다시 건다. apply_migration.py가
-- 전 파일을 한 트랜잭션으로 적용하므로 중간 상태가 보이지는 않지만,
-- 이 파일은 일회성 수동 적용으로 끝나지 않는다. 018 적용·검증이
-- 끝난 뒤 014에서 anon 정책·GRANT를 빼는 수정과 함께
-- migrations/로 옮겨 상주시킨다(새 DB 기본 권한 회수용).
-- 소비 경로 실측(2027-01-01 로컬 전수 grep): 테이블 참조는
-- 직접 접속 스크립트와 문서뿐, 대시보드 조회 0건. 에이전트는 risk_scores의
-- audit_opinion_class 컬럼만 읽고(guardrail.py), 수집·점수
-- 스크립트는 DATABASE_URL 직접 접속이라 anon 권한이 필요
-- 없다. 즉 이 회수는 018과 달리 에이전트 키 분리를 전제하지
-- 않는다. 가리는 것은 opinion_raw·adtor·rcept_no·emphs_matter
-- 원문이다. 분류값 자체는 risk_scores로 이미 공개돼 있다.
-- 적용 전제 순서:
--   1) 018 적용·검증 완료(42501, 다음 날 06:00 뒤 유지 확인)
--   2) 공개 뷰·MV·SECURITY DEFINER 함수 전수 점검에서
--      audit_opinions를 참조하는 anon 조회 가능 객체가 없는지
--      확인(security_invoker=on이 아닌 뷰와 MV, anon 실행 가능
--      definer 함수는 원본 회수로 안 막힘). 점검 SQL은 README 참고
--   3) 014에서 anon 정책·GRANT를 빼는 수정과 이 파일을
--      migrations/로 옮기는 것을 한 커밋으로 적용
--      (014만 먼저 고치면 다음 ingest에서 019가 018 배치에
--      섞여 들어간다. 019 상주는 새 DB 기본 권한 회수용)
--   4) anon 조회 42501 확인 + 공개 점수·차트 회귀 확인
drop policy if exists audit_opinions_anon_select
  on public.audit_opinions;
-- select만이 아니라 전부 회수한다. Supabase 기본 권한으로
-- anon에 쓰기 권한이 남아 있으면 RLS 정책 부재에만 기대게 된다.
revoke all on public.audit_opinions from anon, authenticated, public;
do $$ begin
  -- 읽기: 컬럼 단위 권한까지 본다(has_table_privilege는 컬럼 권한을 놓침).
  -- 쓰기: TRUNCATE는 RLS를 무시하므로 권한 자체가 없어야 한다.
  if has_any_column_privilege('anon', 'public.audit_opinions', 'select')
  or has_any_column_privilege(
       'authenticated', 'public.audit_opinions', 'select')
  or has_table_privilege('anon', 'public.audit_opinions',
       'insert,update,delete,truncate')
  or has_table_privilege('authenticated', 'public.audit_opinions',
       'insert,update,delete,truncate')
  then raise exception 'audit_opinions 공개 권한이 되살아남';
  end if;
  -- 이름이 다른 공개 정책이 남아 있으면 GRANT 한 줄만으로 다시 열린다.
  if exists (select 1 from pg_policies
             where schemaname = 'public'
               and tablename = 'audit_opinions'
               and roles && array['anon','authenticated','public']::name[])
  then raise exception 'audit_opinions에 공개 대상 정책 잔존';
  end if;
end $$;
