"""자리 기준 상수의 단일 출처.

운영 기간 기준(N5 통일, 2026-12-30 클로드 재검수): 공식 키움
해커톤 모의투자는 2027-02-15(월)~2027-02-25(목) 주말 제외
9거래일이다. 이 파일과 README에서 말하는 "약 20일"은 공식 기간이
아니라 재시작 후 자체 사전 운영(약 20일) 설계 가정이며, 자리
충전 속도 같은 상수 근거는 그 자체 사전 운영 기준으로 계산했다.
두 기간을 섞어 쓰지 않는다.

최대 보유 20종목은 2026-12-30 클로드 상담으로 재시작 전에 고정한
값이다. 30종목은 보유가 28종목이던 때 신규 매수가 막히지 않도록
정한 임시값이었고, 계정 초기화 뒤에는 그 근거가 사라졌다. 하루
신규 2종목·확인형 분할·자체 사전 운영 약 20일을 가정하면 20종목은 11일째
자리가 차고 평균 투자 비중이 30종목보다 높으며, 한 종목 -50%
하락의 계좌 영향은 -2.5%로 제한된다. 15종목은 9일째부터 신규
진입이 거의 없어 깔때기 작동 기록이 절반 기간에 그친다.

아래 값은 모두 이 자리 기준에서 파생한다. 다른 모듈은 숫자를
다시 적지 않고 여기서 가져온다.

종목당 상한은 2026-12-30 최종 사용자 결정으로 세 유형 모두
자리 기준 5%(50만원)로 고정한다. 같은 날 앞선 대담형 400만원/
중도 200만원/소극형 100만원 상한안은, 자체 사전 운영 약 20일 실험에서
상한을 키우면 한 종목 운이 결과를 정한다는 클로드·챗지피티
상담 뒤 폐기됐다. 대신 하루 신규를 2종목에서 6종목(출처당
3종목)으로 늘려 노출 속도를 높인다. 유형 차이는 위험 예산
배수(공격형 2배/중립형 1배/보수형 절반) 하나에서만 낸다.
"""
from __future__ import annotations

CAPITAL_KRW = 10_000_000
MAX_HOLDINGS = 20
SEAT_PCT = 100.0 / MAX_HOLDINGS              # 종목당 5%
SEAT_AMOUNT_KRW = CAPITAL_KRW // MAX_HOLDINGS  # 종목당 500,000원

# 종목당 상한(2026-12-30 최종 결정): 세 유형 모두 자리 기준 5%.
MAIN_CAP_PCT = SEAT_PCT
MAIN_CAP_AMOUNT_KRW = SEAT_AMOUNT_KRW                            # 500,000원
# 하루 신규 상한: 자체 사전 운영 약 20일 실험이라 현금으로 노는 기간이 측정을
# 흐리므로 6종목(출처당 3종목)으로 늘렸다(클로드 상담, 사용자 결정).
# 자리 20개는 4일째(대기열 75%만 채워지면 5일째)에 찬다.
MAX_NEW_PER_DAY = 6
MAX_NEW_PER_SOURCE = 3
MAIN_BASE_PCT = SEAT_PCT                                         # 기본 목표 5%

# 확인형 분할(첫날 절반, 다음 날 나머지)에서 1차로 최소 1주를
# 살 수 있어야 하므로 가격 상한은 자리 금액의 절반이다.
MAX_PRICE_KRW = SEAT_AMOUNT_KRW // 2          # 250,000원
# 단기 층 주문 상한은 20일 평균 거래대금의 0.1%다. 자리 금액
# 전액을 그 상한 안에서 사려면 평균 거래대금이 5억원 이상이어야 한다.
MIN_AVG_TRADING_VALUE_20D_KRW = SEAT_AMOUNT_KRW * 1000

# 축소 매도 무거래 구간도 자리 기준에서 파생한다.
# 옛 값(차이 1%p 미만 또는 매도 금액 20만원 미만)은 자리 금액
# 50만원의 40%라, 정상 목표가 최대 약 1.9%(grey 위험량 상한
# 5/2.61)인 grey 종목은 목표를 절반으로 줄여도 차이 약 0.96%p·
# 금액 약 9.6만원이라 두 조건 모두에 걸려 축소가 사실상 불가능했다.
# 자리 크기의 10%를 미세 조정 하한으로 두면 차이 0.5%p와 금액
# 5만원이 서로 일치하고(0.5% x 원금 1,000만원 = 5만원), grey
# 축소(차이 약 0.8~0.96%p·금액 약 8~9.6만원)는 실행된다.
# 10%라는 비율 자체는 데이터 근거가 없는 사전 고정값이다.
# 민감도 확인: 비율 5%/10%/20%로 바꿔 과거 판단 로그의 축소
# 계획 중 무거래로 막히는 건수와 회전율을 비교한다(운영 중 변경 금지,
# 다음 버전 재시작 전에만 결정).
NO_TRADE_FRACTION_OF_SEAT = 0.1
NO_TRADE_WEIGHT_GAP_PCT = SEAT_PCT * NO_TRADE_FRACTION_OF_SEAT  # 0.5%p
NO_TRADE_MIN_AMOUNT_KRW = int(SEAT_AMOUNT_KRW
                              * NO_TRADE_FRACTION_OF_SEAT)     # 50,000원

# 위험 예산 총량 100은 단위 정규화일 뿐 근거가 필요한 값이 아니다.
# 세 유형(공격형/중립형/보수형)은 위험 예산 배수 하나만 다르다:
# 공격형 2배, 중립형(본체 실제 투자) 1배, 보수형 절반. 배수는
# 데이터 근거가 없는 비교 실험 설계값이다. 총예산·기본 목표·
# 종목당 위험량 상한은 전부 이 배수 하나에서 파생한다. 허용
# 구간(safe+grey)·대기열 순서·ML 브레이크·하루 신규 6종목·
# 최대 보유 20종목·종목당 상한 5%는 세 유형 모두 같다.
# 종목당 위험량 상한까지 배수로 파생하는 이유: 상한을 5로
# 고정하면 기본 목표를 키워도(공격형 10%) 위험량 상한에 걸려
# 중립형과 금액이 같아지고, 줄여도(보수형 2.5%) 확신 배수가
# 상한 5%까지 되돌려 보수형이 중립형만큼 사게 된다. 배수
# 파생이어야 한도 변수 하나가 금액을 실제로 바꾼다.
BASE_RISK_BUDGET = 100.0
MAIN_RISK_CAP_PCT = SEAT_PCT                                     # 5단위
SHADOW_BOLD_MULTIPLIER = 2.0
SHADOW_CAUTIOUS_MULTIPLIER = 0.5
SHADOW_BOLD_BUDGET = BASE_RISK_BUDGET * SHADOW_BOLD_MULTIPLIER        # 200
SHADOW_CAUTIOUS_BUDGET = BASE_RISK_BUDGET * SHADOW_CAUTIOUS_MULTIPLIER  # 50
SHADOW_BOLD_BASE_PCT = SEAT_PCT * SHADOW_BOLD_MULTIPLIER         # 기본 목표 10%
SHADOW_CAUTIOUS_BASE_PCT = SEAT_PCT * SHADOW_CAUTIOUS_MULTIPLIER  # 기본 목표 2.5%
SHADOW_BOLD_CAP_PCT = SEAT_PCT
SHADOW_BOLD_CAP_AMOUNT_KRW = SEAT_AMOUNT_KRW                     # 500,000원
SHADOW_BOLD_RISK_CAP = SEAT_PCT * SHADOW_BOLD_MULTIPLIER         # 10단위
SHADOW_CAUTIOUS_CAP_PCT = SEAT_PCT
SHADOW_CAUTIOUS_CAP_AMOUNT_KRW = SEAT_AMOUNT_KRW                 # 500,000원
SHADOW_CAUTIOUS_RISK_CAP = SEAT_PCT * SHADOW_CAUTIOUS_MULTIPLIER  # 2.5단위

# 머신러닝 보조 브레이크(2026-12-30 검증 후 고정).
# 규칙 통과(safe+grey, 자본잠식 50% 미만, 자본 양수) 종목 안에서
# 로지스틱+랜덤포레스트 앙상블 위험 상위 10%만 브레이크 대상이다.
# 합본 표본 외 검증(2023+2024, 통과 4,140행)에서 상위 10%
# 이벤트율은 4.35%(18/414), 나머지는 1.18%(44/3,726)였다.
# 다만 상위 10%도 이벤트 없는 종목이 95% 이상이고 +100% 도달
# 비율이 더 높아, 차단이 아니라 경고 +1단계(비중 축소)와
# 대기열 후순위로만 쓴다. 축소 폭 자체는 검증되지 않았으므로
# 그림자 쌍(ml_brake/ml_no_brake)으로 먼저 측정한다.
ML_BRAKE_TOP_RATIO = 0.10
ML_BRAKE_WARNING_UPLIFT = 1
# 클로드 재검수 N3(2026-12-30): 실험 기간에는 모델을 고정한다.
# 매일 재학습하면 규칙이 매일 바뀌어 그림자 쌍 측정을 재현할 수
# 없으므로, 기본 실행은 고정 모델 채점만 하고 재학습은
# scripts/train_ml_brake.py --retrain 명시 실행으로만 한다.
# 재학습하면 버전이 ml-brake-v1-<학습일>-<모델 해시 앞 12자리>로
# 바뀌고, 고정 산출물(pickle)과 매니페스트(버전·해시·피처·학습
# 범위)가 아래 경로에 남는다. 매일 워크플로는 이 파일을 읽어
# 채점만 하며, 파일이 없으면 재학습으로 대체하지 않고 브레이크
# 없이 진행한다(점수 없음 상태로 기록).
ML_BRAKE_FREEZE_ENABLED = True
ML_BRAKE_MODEL_FAMILY = "ml-brake-v1"
# 고정 산출물이 아직 없을 때의 옛 버전 문자열(표시·호환용).
# 실제 채점 레코드의 버전은 매니페스트 값이 우선한다.
ML_BRAKE_MODEL_VERSION = "ml-brake-v1-20261230"
# 저장소 루트 기준 상대 경로.
ML_BRAKE_FROZEN_ARTIFACT = "agent/models/ml_brake_frozen.pkl"
ML_BRAKE_FROZEN_MANIFEST = "agent/models/ml_brake_frozen.json"


def _validate() -> None:
    """파생 상수 관계가 깨진 채 운영이 시작되지 않게 한다.

    값을 바꾸는 것 자체는 막지 않는다. 다만 자리·상한·하루 신규
    관계가 서로 어긋난 상태(예: 출처 상한이 하루 상한보다 큼,
    종목당 상한이 자리 금액과 다름)는 조용히 다른 한도로
    주문하게 되므로 import 시점에 실패시킨다.
    """
    problems = []
    if CAPITAL_KRW <= 0 or MAX_HOLDINGS <= 0:
        problems.append("capital/holdings must be positive")
    if SEAT_AMOUNT_KRW * MAX_HOLDINGS != CAPITAL_KRW:
        problems.append("seat amount x holdings != capital")
    if MAIN_CAP_AMOUNT_KRW != SEAT_AMOUNT_KRW:
        problems.append("main cap != seat amount")
    if not 0 < MAX_NEW_PER_SOURCE <= MAX_NEW_PER_DAY <= MAX_HOLDINGS:
        problems.append("new-per-source/day/holdings order broken")
    if MAX_PRICE_KRW * 2 != SEAT_AMOUNT_KRW:
        problems.append("max price != half seat")
    if not 0 < ML_BRAKE_TOP_RATIO < 1:
        problems.append("ml brake ratio out of range")
    if problems:
        raise ValueError("config invariant broken: " + "; ".join(problems))


_validate()
