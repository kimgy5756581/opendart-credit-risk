-- 018: credit_events 공개 조회 차단 (격리 준비본, 미적용)
-- 격리 이유: scripts/apply_migration.py가 migrations/*.sql을
-- 전부 순서대로 적용하고 매일 워크플로(ingest.yml)가 이를
-- 실행하므로, migrations/에 두면 키 분리 전에 자동 적용돼
-- 에이전트 공시 조회가 깨진다. 그래서 pending_migrations/에
-- 둔다.
-- 주의: migrations/006_public_read.sql이 매일 재적용되며
-- credit_events에 anon 정책+GRANT를 다시 건다. 따라서 이
-- 파일은 일회성 수동 적용으로 끝나지 않는다. 키 분리 후
-- migrations/로 옮겨 006보다 뒤 순서로 매일 재적용되게
-- 유지하거나, 006에서 credit_events를 빼야 한다.
-- 재생성은 rebuild_credit_events()의 DELETE/INSERT라 테이블
-- 자체는 유지된다(권한이 매일 되살아나는 경로는 006이다).
-- 적용 전제 순서:
--   1) 에이전트 전용 비공개 권한 준비(anon과 다른 역할)
--   2) 에이전트 키 경로 변경(HTML anon 키 의존 제거 포함)
--   3) 읽기 전용 동작 검증(공시 경고·장중 점검 조회 정상)
--   4) 이 파일을 migrations/로 옮겨 적용
--   5) anon 조회 42501 확인 + 공개 점수·차트 회귀 확인
drop policy if exists public_read on public.credit_events;
-- select만이 아니라 전부 회수한다. Supabase 기본 권한으로
-- anon에 쓰기 권한이 남아 있으면 RLS 정책 부재에만 기대게 된다.
revoke all on public.credit_events from anon, authenticated, public;
-- 재생성 프로시저 실행 권한도 공개 경로에서 끊는다(소유자 접속인
-- 매일 수집은 영향 없음). PostgREST는 프로시저를 노출하지 않지만
-- 기본 PUBLIC EXECUTE를 남겨둘 이유가 없다.
revoke execute on procedure public.rebuild_credit_events()
  from public, anon, authenticated;
do $$ begin
  -- 컬럼 단위 권한까지 본다(has_table_privilege는 컬럼 권한을 놓침).
  if has_any_column_privilege('anon', 'public.credit_events', 'select')
  or has_any_column_privilege('authenticated', 'public.credit_events', 'select')
  then raise exception 'credit_events 공개 권한이 되살아남';
  end if;
  -- 반대 방향: 에이전트 전용 역할이 읽을 수 있어야 한다.
  -- service_role은 RLS는 우회해도 GRANT는 우회하지 못하므로,
  -- 권한이 빠지면 긴급 매도가 조용히 막히기 전에 여기서 드러낸다.
  if not has_table_privilege('service_role', 'public.credit_events', 'select')
  or not has_table_privilege('service_role', 'public.companies', 'select')
  then raise exception 'service_role 에이전트 조회 권한 없음';
  end if;
end $$;
