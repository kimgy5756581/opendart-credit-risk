# SQL 공부 루트 — 이 프로젝트로 배우기

원칙: 답을 먼저 보지 않는다. 문제를 보고 직접 쿼리를 짜서 Muse에게 보내면,
Muse가 실제로 돌려보고 틀린 부분만 짚어준다. 정답은 `answers.sql`에 있지만
먼저 짜보고 나서 여는 용도다.

## 테이블 지도

| 테이블/뷰 | 뭐가 들었나 | 핵심 컬럼 |
|---|---|---|
| `companies` | 상장사 4,033개 마스터 | corp_code, corp_name, stock_code |
| `financial_accounts` | 재무 계정 행 316,980개 (긴 형식) | corp_code, bsns_year, fs_div(CFS 연결/OFS 별도), account_nm, amount, prev_amount |
| `fin_primary` | 기업·연도마다 연결 우선으로 고른 재무 뷰 | 위와 같음 |
| `disclosures` | 공시 452,186건 | corp_code, report_nm, rcept_dt |
| `credit_events` | 부실 이벤트 라벨 | corp_code, event_type, severity, event_dt |
| `labels` | 사업보고서 기준 1년 내 이벤트 여부 | corp_code, bsns_year, signal_dt, y, already_distressed |
| `credit_signals` | 기업·연도별 신호 | z2, impairment_pct, current_ratio_pct, debt_ratio_pct |
| `risk_scores` | 날짜별 점수 스냅샷 | corp_code, snapshot_date, band |
| `watchlist` | 현재 위험 구간 기업 목록 | corp_name, z2 |

## 단계

1. **데이터 보기** — SELECT, WHERE, ORDER BY, LIMIT → `01-select.md`
2. **집계** — GROUP BY, COUNT, AVG, HAVING → `02-aggregate.md`
3. **조인** — JOIN, LEFT JOIN → `03-join.md`
4. **조건 집계·윈도우** — FILTER, NTILE, LAG → `04-window.md`
5. **신호 설계** — 연속 영업손실 신호를 직접 만들고 lift 검증 → `05-design.md`

각 단계 문제를 다 풀면 다음 단계로 간다. 막히면 힌트만 달라고 하면 된다.
