-- 999: 최종 공개 노출 가드 (격리 준비본, 미적용)
-- 목적: 018/019가 각 테이블을 막아도, 새 마이그레이션이나
-- Supabase 기본 권한이 다른 테이블을 다시 열면 매일 적용이
-- 조용히 통과한다. 이 파일은 허용 목록(allowlist) 방식으로
-- public 스키마 전체를 검사해, 목록 밖 객체가 anon/
-- authenticated/PUBLIC에 열려 있으면 예외로 적용 전체를
-- 롤백한다. 권한을 바꾸지 않는 검사 전용 파일이다.
-- 격리 이유: 018/019 적용 전에는 credit_events·
-- audit_opinions가 허용 목록 밖 공개 상태라 이 가드가 매일
-- 실패해 그날 채점까지 멈춘다. 018·019 적용·검증이 끝난 뒤
-- migrations/로 옮겨 상주시킨다(999라 항상 마지막에 돈다).
-- 적용 전제 순서:
--   1) 018 적용·검증, 019 적용·검증, 998 기본 권한 정리 완료
--   2) 읽기 전용 롤백 리허설(BEGIN; \i 이 파일; ROLLBACK;)
--      에서 예외 없이 통과하는지 확인
--   3) migrations/로 이동해 push, workflow_dispatch로 전 단계
--      녹색 확인
-- 허용 목록 근거(2027-01-01 실측):
--   companies·risk_scores·watchlist·collection_runs(컬럼 제한)·
--   backtest_results: 공개 대시보드(docs/index.html)가 읽는다.
--   candidate_inputs·ml_brake_scores: 대시보드는 안 읽고
--   에이전트만 읽는다. 지금은 012/013이 의도적으로 공개한
--   상태라 허용 목록에 두되, 키 분리 후 회수(020 후보)는
--   별도 결정이다. 회수하면 이 목록에서도 빼야 한다.
--   agent_decisions_daily: 날짜별 집계 뷰(015)만 공개한다.
--   원본 agent_decisions는 허용 목록에 없다.
do $$
declare
  allowed text[] := array[
    'companies', 'risk_scores', 'watchlist', 'collection_runs',
    'backtest_results', 'candidate_inputs', 'ml_brake_scores',
    'agent_decisions_daily'];
  violations text;
begin
  -- 1) 허용 목록 밖 테이블·뷰·MV·파티션 테이블: 읽기(컬럼 단위
  --    포함)·쓰기 권한이 공개 역할에 있으면 위반.
  select string_agg(
           format('%s (%s)', c.relname, r.role_name), ', ')
    into violations
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    cross join (values ('anon'), ('authenticated'), ('public'))
      as r(role_name)
   where n.nspname = 'public'
     and c.relkind in ('r', 'v', 'm', 'p', 'f')
     and not (c.relname = any (allowed))
     and (has_any_column_privilege(r.role_name, c.oid, 'select')
       or has_any_column_privilege(r.role_name, c.oid, 'insert')
       or has_any_column_privilege(r.role_name, c.oid, 'update')
       or has_table_privilege(r.role_name, c.oid,
             'delete,truncate,references,trigger'));
  if violations is not null then
    raise exception '허용 목록 밖 공개 권한: %', violations;
  end if;

  -- 2) 허용 목록 객체도 쓰기는 금지(읽기 전용 공개).
  select string_agg(
           format('%s (%s)', c.relname, r.role_name), ', ')
    into violations
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    cross join (values ('anon'), ('authenticated'), ('public'))
      as r(role_name)
   where n.nspname = 'public'
     and c.relname = any (allowed)
     and (has_any_column_privilege(r.role_name, c.oid, 'insert')
       or has_any_column_privilege(r.role_name, c.oid, 'update')
       or has_table_privilege(r.role_name, c.oid,
             'delete,truncate,references,trigger'));
  if violations is not null then
    raise exception '공개 객체 쓰기 권한: %', violations;
  end if;

  -- 3) 허용 목록 밖 테이블에 공개 대상 정책이 남아 있으면,
  --    GRANT 한 줄만으로 다시 열린다.
  select string_agg(
           format('%s.%s', p.tablename, p.policyname), ', ')
    into violations
    from pg_policies p
   where p.schemaname = 'public'
     and not (p.tablename = any (allowed))
     and p.roles && array['anon', 'authenticated', 'public']::name[];
  if violations is not null then
    raise exception '허용 목록 밖 공개 정책: %', violations;
  end if;

  -- 4) 허용 목록 테이블의 정책은 SELECT만.
  select string_agg(
           format('%s.%s (%s)', p.tablename, p.policyname, p.cmd),
           ', ')
    into violations
    from pg_policies p
   where p.schemaname = 'public'
     and p.tablename = any (allowed)
     and p.roles && array['anon', 'authenticated', 'public']::name[]
     and p.cmd <> 'SELECT';
  if violations is not null then
    raise exception '공개 객체 비SELECT 정책: %', violations;
  end if;

  -- 5) 허용 목록 뷰가 허용 목록 밖 원본을 참조하면
  --    security_invoker=on이어야 한다. 예외는 집계 뷰
  --    agent_decisions_daily 하나뿐이며, 컬럼이 집계 4개로
  --    고정됐는지 같이 본다(원본 행이 새는 형태로 바뀌면 실패).
  select string_agg(distinct c.relname, ', ')
    into violations
    from pg_depend d
    join pg_rewrite rw on rw.oid = d.objid
    join pg_class c on c.oid = rw.ev_class
    join pg_class src on src.oid = d.refobjid
    join pg_namespace n on n.oid = c.relnamespace
   where d.classid = 'pg_rewrite'::regclass
     and d.refclassid = 'pg_class'::regclass
     and n.nspname = 'public'
     and c.relname = any (allowed)
     and not (src.relname = any (allowed))
     -- 면제는 (집계 뷰, 원본) 쌍 하나뿐이다. 뷰 이름만으로
     -- 면제하면 다른 원본을 조인해 컬럼명만 맞춰도 통과한다.
     and not (c.relname = 'agent_decisions_daily'
              and src.relname = 'agent_decisions')
     and c.oid <> src.oid
     and not exists (select 1 from unnest(c.reloptions) o
                      where o ~* '^security_invoker=(on|true|yes|1)$');
  if violations is not null then
    raise exception 'invoker 아닌 공개 뷰가 비공개 원본 참조: %',
      violations;
  end if;

  if exists (
    select 1 from information_schema.columns
     where table_schema = 'public'
       and table_name = 'agent_decisions_daily'
       and column_name not in
         ('decision_date', 'decisions', 'blocked', 'ordered'))
  then
    raise exception 'agent_decisions_daily 컬럼이 집계 4개를 벗어남';
  end if;

  -- 6) SECURITY DEFINER 함수는 공개 역할이 실행할 수 없어야
  --    한다(원본 회수를 우회하는 경로). 순수 함수 clip()은
  --    definer가 아니라 대상이 아니다.
  select string_agg(
           format('%s (%s)', p.oid::regprocedure, r.role_name), ', ')
    into violations
    from pg_proc p
    join pg_namespace n on n.oid = p.pronamespace
    cross join (values ('anon'), ('authenticated'), ('public'))
      as r(role_name)
   where n.nspname = 'public'
     and p.prokind in ('f', 'p')
     and p.prosecdef
     and has_function_privilege(r.role_name, p.oid, 'execute');
  if violations is not null then
    raise exception '공개 실행 가능한 SECURITY DEFINER 함수: %',
      violations;
  end if;

  -- 7) 컬럼 제한 공개 테이블(collection_runs, 007의 7개 컬럼)에는
  --    테이블 단위 SELECT가 없어야 한다. 기본 권한으로 테이블
  --    단위 SELECT가 붙으면 컬럼 제한이 무의미해진다.
  select string_agg(r.role_name, ', ')
    into violations
    from (values ('anon'), ('authenticated'), ('public'))
      as r(role_name)
   where has_table_privilege(r.role_name,
           'public.collection_runs', 'select');
  if violations is not null then
    raise exception 'collection_runs 테이블 단위 SELECT: %', violations;
  end if;

  -- 8) 반대 방향: 에이전트 전용 역할이 읽어야 하는 테이블.
  --    권한이 빠지면 긴급 매도가 조용히 막히기 전에 드러낸다.
  if not has_table_privilege('service_role',
           'public.credit_events', 'select')
  or not has_table_privilege('service_role',
           'public.companies', 'select')
  or not has_table_privilege('service_role',
           'public.candidate_inputs', 'select')
  or not has_table_privilege('service_role',
           'public.ml_brake_scores', 'select')
  or not has_table_privilege('service_role',
           'public.risk_scores', 'select')
  then
    raise exception 'service_role 에이전트 조회 권한 없음';
  end if;

  -- 9) 반대 방향(대시보드): anon이 읽어야 하는 공개 객체.
  --    998이 anon 기본 부여를 끊었으므로, 재생성된 표에 명시
  --    GRANT가 없으면 대시보드만 조용히 닫힌다.
  --    collection_runs는 컬럼 단위라 has_any_column_privilege로 본다.
  select string_agg(t, ', ')
    into violations
    from unnest(array['companies', 'risk_scores', 'watchlist',
                      'collection_runs', 'backtest_results',
                      'agent_decisions_daily']) as t
   where not has_any_column_privilege('anon', 'public.' || t, 'select');
  if violations is not null then
    raise exception '대시보드 anon 조회 권한 없음: %', violations;
  end if;
end $$;
