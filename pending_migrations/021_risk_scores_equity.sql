-- 021: risk_scores에 자본총계(equity) 열 추가 (미적용 격리본)
--
-- 왜: guardrail.decide와 sell_rules.evaluate_holding은 이미
-- score["equity"] < 0을 critical 근거로 읽지만, risk_scores에
-- equity 열이 없어 그 경로는 항상 None이었다(죽은 재확인).
-- 자본잠식률(impairment_pct)은 자본금이 없거나 0이면 NULL이라,
-- 자본총계 음수인데 자본금 결측인 기업은 재확인을 빠져나간다.
-- 점수 계산(scripts/score_companies.py)이 이 열이 있을 때만
-- 값을 채우고, guardrail.fetch_scores는 열이 없으면 그 열 하나만
-- 빼고 조회하므로 적용 순서에 안전하다. 적용 뒤에는
-- guardrail OPTIONAL_COLUMNS에서 equity·equity_source를 빼서
-- 열이 사라지면 조회 실패로 올라가게 한다.
--
-- 적용: pending_migrations/README.md 순서와 무관하게 단독 적용
-- 가능(권한 변경 없음). 적용 뒤 다음 채점에서 값이 채워진다.
-- risk_scores는 공개 읽기 표라 equity도 공개된다. 자본총계는
-- 공시 재무제표 원본 수치라 새 노출이 아니다.

ALTER TABLE risk_scores ADD COLUMN IF NOT EXISTS equity NUMERIC;
ALTER TABLE risk_scores ADD COLUMN IF NOT EXISTS equity_source TEXT;

COMMENT ON COLUMN risk_scores.equity IS
    '자본총계(원). 분기 critical이 있으면 분기 값, 없으면 연간 값. '
    'guardrail/sell_rules의 자본 음수 재확인 근거 (021).';
COMMENT ON COLUMN risk_scores.equity_source IS
    'equity 출처: quarterly(분기 critical 값) 또는 annual(연간 값).';
