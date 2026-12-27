# OpenDART 기업 신용 리스크 신호 탐지 (1단계: 수집·적재 파이프라인)

혼자 진행하는 개인 프로젝트. 목적은 두 가지다.

1. 공개 재무데이터로 기업 신용 리스크 신호를 탐지하는 서비스를 운영한다.
2. 그 과정에서 SQL(조인·집계·윈도우함수)을 실제로 쓸 수밖에 없는 환경을 만든다.

## 범위 (1단계만)

OpenDART API에서 데이터를 받아 PostgreSQL(Supabase)에 적재하는 파이프라인까지만 만든다.
분석, 모델링, 알림, UI는 1단계 범위가 아니다.

## 설계 원칙

1. jsonb 덩어리 금지. 모든 데이터는 컬럼으로 쪼개서 저장한다.
2. 이력을 덮어쓰지 않는다. 갱신되는 데이터는 스냅샷/이력 테이블을 따로 둔다.
3. 멱등성. 같은 날 두 번 실행해도 중복 행이 생기지 않게 PK/UNIQUE로 막는다.
4. 키는 코드·저장소에 넣지 않는다. .env(로컬) + GitHub Secrets(CI).
5. 수집 실행 기록을 DB에 남긴다.

## 시작 순서

1. OpenDART 인증키 발급 (opendart.fss.or.kr, 개인 신청은 즉시 발급)
2. 새 Supabase 개인 프로젝트 생성 (팀 공용 프로젝트 아님)
3. STEP 1: 실제 API 응답 확인

```bash
cp .env.example .env   # DART_API_KEY 입력
python scripts/step1_check.py
```

4. 응답을 보고 스키마 확정 (STEP 2)
5. 수집 스크립트, GitHub Actions cron, 검증용 SQL (STEP 3~5)

## 산출물 (목표)

```
/migrations/001_init.sql
/scripts/backfill.py
/scripts/daily_ingest.py
/.github/workflows/ingest.yml
/queries/verify.sql
/.env.example
/README.md
```
