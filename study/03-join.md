# 3단계: 조인 (JOIN, LEFT JOIN)

1. `credit_signals`와 `companies`를 붙여 2025년 부채비율이 가장 높은 기업 10개의 이름을 뽑아라.
2. 재무 데이터가 하나도 없는 기업을 찾아라. (LEFT JOIN + IS NULL)
3. `credit_events`에 `companies`를 붙여 회생 이벤트가 있었던 기업 이름과 날짜를 뽑아라.
4. `labels`와 `credit_signals`를 붙여 z2 구간별(1.1 미만 / 1.1~2.6 / 2.6 이상) 이벤트율을 계산하라.
   라벨 v1 표본 기준(잠정) 5.42% / 1.82% / 1.36%가 재현되면 성공이다.
