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
- `018_credit_events_anon_revoke.sql`은 이 폴더에 격리돼 있어
  매일 워크플로가 자동 적용하지 않는다.

## 적용 순서 (순서 변경 금지)

1. Supabase 대시보드에서 service_role 키를 복사해 노트북
   `.env`에 `SUPABASE_SERVICE_ROLE_KEY=`로만 넣는다.
   채팅·깃·공개 파일에 넣지 않는다.
2. 읽기 전용 검증: 에이전트 조회가 service_role로 성공하는지
   확인한다(공시 경고·후보·가드레일·ML 점수 조회).
3. `migrations/006_public_read.sql`에서 credit_events 정책·
   GRANT를 빼고, 018을 `migrations/`로 옮긴다.
   (006이 매일 재적용되므로 한쪽만 하면 권한이 되살아난다.)
4. 마이그레이션 적용 후 확인:
   - anon 키로 credit_events 조회가 42501로 막힌다.
   - 공개 대시보드 점수·차트(companies·risk_scores 등)는 정상이다.
   - 에이전트 읽기 전용 조회가 여전히 성공한다.
5. `audit_opinions` 회수는 같은 배치에서 함께 판단한다.

## 되돌리기

문제가 생기면 018을 다시 이 폴더로 옮기고 006의 credit_events
정책·GRANT를 복원한 뒤 마이그레이션을 재적용한다. 에이전트는
service_role 키가 없어도 anon으로 폴백하므로 키 제거만으로도
기존 경로로 돌아간다.
