-- 라벨 표본 검증(규칙별 5건) 반영: 남의 부도, 해소 공시를 제외한다.
UPDATE event_rules SET exclude = '해제|취소|자회사|종속회사|타법인|출자법인|피보증|계약상대방|부도설'
WHERE rule_id = 'bankruptcy';
UPDATE event_rules SET exclude = '(?<![부비])적정|해소|미진행|조회공시'
WHERE rule_id = 'audit_opinion';
UPDATE event_rules SET exclude = '해제|취소|철회|해소|개선기간'
WHERE rule_id = 'delisting_cause';
UPDATE event_rules SET exclude = '취소|철회|종속회사|자회사'
WHERE rule_id = 'dissolution';
UPDATE event_rules SET exclude = '해제|취소|철회|대상 제외|대상제외'
WHERE rule_id = 'substantive_review';
