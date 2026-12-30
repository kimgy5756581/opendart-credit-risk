-- 클로드 재검수 N3: ML 브레이크 모델 고정.
-- 채점 레코드가 어떤 고정 모델로 만들어졌는지 추적할 수 있게
-- 모델 해시(모델 파라미터·피처·학습 데이터 범위 기준 SHA-256)를
-- ml_brake_scores에 함께 남긴다. 버전 문자열(ml_model_version)은
-- 재학습 때마다 ml-brake-v1-<학습일>-<해시 앞 12자리>로 바뀐다.
-- 013의 "매일 다시 학습" 설명은 이 마이그레이션 이후 사실이 아니다:
-- 매일 워크플로는 고정 모델 채점만 하고, 재학습은
-- scripts/train_ml_brake.py --retrain 명시 실행으로만 한다.
-- apply_migration.py가 전체 마이그레이션을 다시 적용하므로 멱등하게 쓴다.
-- 주의: 이 파일 추가만으로 실제 DB에 적용되지 않는다. 적용은
-- 매일 워크플로의 apply_migration.py 단계(또는 수동 실행)가 한다.

ALTER TABLE ml_brake_scores
    ADD COLUMN IF NOT EXISTS ml_model_hash TEXT;

COMMENT ON COLUMN ml_brake_scores.ml_model_hash IS
    '고정 ML 모델 해시(SHA-256, 파라미터·피처·학습 범위 기준). '
    'agent/models/ml_brake_frozen.json 매니페스트와 대조한다.';

NOTIFY pgrst, 'reload schema';
