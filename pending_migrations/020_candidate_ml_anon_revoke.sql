-- 020: candidate_inputs·ml_brake_scores 공개 조회 차단
-- (격리 준비본, 미적용)
-- 격리 이유: scripts/apply_migration.py가 migrations/*.sql을
-- 전부 순서대로 매일 적용하므로, migrations/에 두면 키 분리
-- 전에 자동 적용돼 에이전트 후보·ML 브레이크 조회가 깨진다.
-- 소비 경로 실측(2027-01-01 로컬 전수 grep): 대시보드
-- (docs/index.html 등 html/js) 조회 0건. 읽는 쪽은 에이전트
-- agent/candidates.py(fetch_candidate_rows)와
-- agent/ml_brake.py뿐이고, 둘 다 SUPABASE_SERVICE_ROLE_KEY가
-- 있으면 그것을, 없으면 SUPABASE_ANON_KEY를 쓴다. 쓰는 쪽
-- (scripts/score_companies.py의 refresh_candidate_inputs 호출,
-- scripts/train_ml_brake.py의 DELETE/INSERT)은 DATABASE_URL
-- 직접 접속이라 anon 권한이 필요 없다.
-- 주의 1: migrations/012_candidate_inputs.sql과
-- 013_ml_brake_scores.sql이 매일 재적용되며 anon 정책+GRANT를
-- 다시 건다. 따라서 일회성 수동 적용으로 끝나지 않는다.
-- 이동 커밋에서 012/013의 CREATE POLICY ... TO anon과
-- GRANT SELECT ... TO anon을 빼고(ENABLE ROW LEVEL SECURITY는
-- 남김) 주석의 "공개" 표현도 고친 뒤, 이 파일을 상주시킨다
-- (새 DB 기본 권한 회수 겸용). 한 트랜잭션 전제에만 기대지
-- 않기 위해서다(018의 006 수정, 019의 014 수정과 같은 방식).
-- 주의 2: agent/daily_run.py load_env()는 .env를 루트와
-- agent/ 두 곳에서만 찾고, 키가 둘 다 없으면 대시보드
-- HTML에서 anon 키를 뽑아 쓴다. 018 헤더의 전제는 "HTML
-- anon 키 의존 제거"인데 코드에는 폴백이 남아 있다. 폴백이
-- 일어나면 후보 조회는 신규 매수를 막지만(fail-closed) ML
-- 점수는 브레이크 없이 진행한다(fail-open, 보유 비중 감액도
-- 빠짐). 그래서 에이전트를 실제로 실행하는 위치에서
-- load_env() 뒤 service_role 키가 잡히는지 확인하고, 적용
-- 뒤 첫 실행 로그에 ML·후보 조회 실패가 없는지 본다.
-- 주의 3: 999 가드 허용 목록에 두 표가 들어 있다. 이 파일을
-- migrations/로 옮기는 커밋에서 999의 allowed 배열에서도
-- 두 표를 함께 빼야 한다(999 8번 service_role 검사는 그대로
-- 둔다. 9번 대시보드 검사는 두 표를 포함하지 않는다).
-- 999가 상주한 뒤 허용 목록에서 먼저 빼면 999 1·3번이
-- 공개 권한·정책을 위반으로 잡아 매일 실패한다(6단계
-- 시점에는 999가 격리 상태라 리허설만 실패). 020만 먼저
-- 옮기고 목록에 남기면, 020보다 뒤 번호(021~998) 파일이
-- anon SELECT를 다시 여는 경우만 가드가 못 잡는다.
-- 같은 커밋에서 999 주석과 README의 "공개 객체 8개"도
-- "6개"로 고친다.
-- 적용 전제 순서:
--   1) 998 적용, 키 분리+018 적용·검증, 019 적용·검증 완료
--   2) service_role로 후보·ML 점수 읽기 전용 조회 성공 확인
--   3) 읽기 전용 롤백 리허설(BEGIN; \i 이 파일; ROLLBACK;)
--      에서 예외 없이 통과하는지 확인
--   4) 이 파일을 migrations/로 이동 + 999 허용 목록에서
--      두 표 제거를 한 커밋으로 적용(019와 같은 배치 금지,
--      원인 분리)
--   5) anon 조회 42501 확인 + 공개 대시보드 회귀 확인 +
--      다음 ingest 뒤에도 42501 유지, 다음 에이전트 실행
--      JSON 로그의 ml_score_error와 후보 error가 null인지 확인
drop policy if exists candidate_inputs_anon_select
  on public.candidate_inputs;
drop policy if exists ml_brake_scores_anon_select
  on public.ml_brake_scores;
-- select만이 아니라 전부 회수한다. Supabase 기본 권한으로
-- anon에 쓰기 권한이 남아 있으면 RLS 정책 부재에만 기대게 된다.
revoke all on public.candidate_inputs from anon, authenticated, public;
revoke all on public.ml_brake_scores from anon, authenticated, public;
-- 후보 갱신 함수 실행 권한도 공개 경로에서 끊는다. 012는
-- PUBLIC·anon만 회수하므로 authenticated 실행이 남을 수 있다
-- (소유자 접속인 매일 채점은 영향 없음).
revoke execute on function public.refresh_candidate_inputs()
  from public, anon, authenticated;
-- service_role SELECT는 기본 권한에만 기대지 않고 명시한다.
-- 권한이 한 번 빠지면 검사만으로는 매일 실패가 반복된다.
grant select on public.candidate_inputs, public.ml_brake_scores
  to service_role;
do $$ begin
  -- 읽기: 컬럼 단위 권한까지 본다(has_table_privilege는 컬럼 권한을 놓침).
  -- 쓰기: TRUNCATE는 RLS를 무시하므로 권한 자체가 없어야 한다.
  if has_any_column_privilege('anon', 'public.candidate_inputs', 'select')
  or has_any_column_privilege(
       'authenticated', 'public.candidate_inputs', 'select')
  or has_any_column_privilege('anon', 'public.ml_brake_scores', 'select')
  or has_any_column_privilege(
       'authenticated', 'public.ml_brake_scores', 'select')
  or has_table_privilege('anon', 'public.candidate_inputs',
       'insert,update,delete,truncate,references,trigger')
  or has_table_privilege('authenticated', 'public.candidate_inputs',
       'insert,update,delete,truncate,references,trigger')
  or has_table_privilege('anon', 'public.ml_brake_scores',
       'insert,update,delete,truncate,references,trigger')
  or has_table_privilege('authenticated', 'public.ml_brake_scores',
       'insert,update,delete,truncate,references,trigger')
  then raise exception 'candidate_inputs/ml_brake_scores 공개 권한이 되살아남';
  end if;
  -- 이름이 다른 공개 정책이 남아 있으면 GRANT 한 줄만으로 다시 열린다.
  if exists (select 1 from pg_policies
             where schemaname = 'public'
               and tablename in ('candidate_inputs', 'ml_brake_scores')
               and roles && array['anon','authenticated','public']::name[])
  then raise exception 'candidate_inputs/ml_brake_scores에 공개 대상 정책 잔존';
  end if;
  -- 반대 방향: 에이전트 전용 역할이 읽을 수 있어야 한다.
  -- service_role은 RLS는 우회해도 GRANT는 우회하지 못하므로,
  -- 권한이 빠지면 후보·ML 조회가 조용히 막히기 전에 여기서 드러낸다.
  if not has_table_privilege('service_role',
       'public.candidate_inputs', 'select')
  or not has_table_privilege('service_role',
       'public.ml_brake_scores', 'select')
  then raise exception 'service_role 에이전트 조회 권한 없음';
  end if;
  -- 함수 실행 권한 회수도 검증한다(999 상주 전에는 이 가드가 유일).
  if has_function_privilege('anon',
       'public.refresh_candidate_inputs()', 'execute')
  or has_function_privilege('authenticated',
       'public.refresh_candidate_inputs()', 'execute')
  then raise exception 'refresh_candidate_inputs 공개 실행 권한 잔존';
  end if;
  -- BYPASSRLS가 없으면 에러가 아니라 0행이 조용히 돌아온다.
  if not exists (select 1 from pg_roles
                 where rolname = 'service_role' and rolbypassrls)
  then raise exception 'service_role에 BYPASSRLS 없음';
  end if;
end $$;
