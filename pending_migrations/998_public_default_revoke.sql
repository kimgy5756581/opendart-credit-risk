-- 998: 기본 권한으로 열린 공개 권한 정리 (격리 준비본, 미적용)
-- 왜: 006/007/012/015는 anon만 회수하거나 SELECT만 부여한다.
-- Supabase 기본 권한(ALL -> anon·authenticated)이 남아 있으면
-- authenticated(가입만 하면 누구나 얻는 역할, 대시보드·에이전트
-- 모두 안 씀)가 비공개 원본을 읽고, SECURITY DEFINER 함수
-- refresh_candidate_inputs()를 rpc로 실행해 후보 테이블을
-- 지우고 다시 쓸 수 있으며, 999 가드가 첫날부터 매일 실패한다.
-- 이 파일은 credit_events·audit_opinions의 anon 접근을 건드리지
-- 않으므로 키 분리(018) 전에 적용해도 에이전트 조회는 안 깨진다.
-- 다만 적용은 migrations/ 이동+push가 필요해 노트북/GitHub 몫이다.
-- 실측(2027-01-01): 에이전트 REST 조회는 candidate_inputs·
-- companies·credit_events·ml_brake_scores·risk_scores 5개뿐이라
-- 아래 비공개 원본 회수가 에이전트 경로를 끊지 않는다.
-- train_ml_brake.py는 DELETE/INSERT 교체라 정책·GRANT가 유지된다.
-- 앞으로 생길 객체: FOR ROLE이 없으면 현재 사용자
-- (DATABASE_URL) 기본값에 적용된다. service_role 기본 부여는
-- 유지한다(999 8번 에이전트 조회 보호).
alter default privileges in schema public
  revoke all on tables from anon, authenticated;
alter default privileges in schema public
  revoke all on routines from anon, authenticated;
alter default privileges in schema public
  revoke all on sequences from anon, authenticated;
revoke all on all tables in schema public from authenticated;
revoke all on all routines in schema public from authenticated;
revoke all on all sequences in schema public from anon, authenticated;
-- 비공개 원본: 지금은 RLS 때문에 0행이지만 회수 뒤에는 42501이다.
-- 없는 표는 건너뛴다. 998은 관대하게 두고, 이름이 바뀐 표가
-- 공개돼 있으면 999 1번 검사가 엄격하게 잡는다. 고정 이름으로
-- 회수하면 표 하나가 없을 때 전체가 롤백돼 그날 채점이 멈춘다.
do $$
declare t text;
begin
  foreach t in array array['financial_accounts', 'disclosures',
      'event_rules', 'company_history', 'model_params',
      'credit_signals', 'labels', 'agent_decisions'] loop
    if to_regclass('public.' || t) is not null then
      execute format('revoke all on public.%I from anon, public', t);
    end if;
  end loop;
  foreach t in array array['companies', 'risk_scores', 'watchlist',
      'collection_runs', 'backtest_results', 'candidate_inputs',
      'ml_brake_scores', 'agent_decisions_daily'] loop
    if to_regclass('public.' || t) is not null then
      execute format('revoke insert, update, delete, truncate, '
                     'references, trigger on public.%I '
                     'from anon, public', t);
    end if;
  end loop;
end $$;
