# 4단계: 조건 집계·윈도우 (FILTER, NTILE, LAG)

1. `fin_primary`에서 기업·연도별로 자산총계와 부채총계를 한 행에 나란히 뽑아라. (MAX + FILTER)
2. `credit_signals`와 `labels`를 붙여 z2를 10등분(NTILE)하고, 가장 낮은 집단의 이벤트율과 전체 이벤트율의 배수(lift)를 계산하라. 하위 10% 8.78%, 전체 2.36%, lift 3.72배가 재현되면 성공이다.
3. 기업별로 연도순 매출액을 놓고 전년 대비 증감률을 계산하라. (LAG)
4. `risk_scores` 스냅샷이 두 날짜 이상 쌓이면, 직전 대비 band가 distress로 바뀐 기업을 찾아라.
