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
revoke select on public.credit_events from anon;
revoke select on public.credit_events from public;
revoke select on public.credit_events from authenticated;
do $$ begin
  if has_table_privilege('anon', 'public.credit_events', 'select')
  or has_table_privilege('authenticated', 'public.credit_events', 'select')
  then raise exception 'credit_events 공개 권한이 되살아남';
  end if;
end $$;
