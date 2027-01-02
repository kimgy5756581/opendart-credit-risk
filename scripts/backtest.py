"""Z″ 10분위 백테스트 결과를 backtest_results에 고정 저장한다.

경계 가드(2027-01-01 backtest 감사):
- 집계 결과가 분위 1~10 전부, n>0, 0<=events<=n을 만족할 때만
  기존 행을 지운다. 빈 표본 재실행이 동결 숫자를 지우고 종료
  코드 0으로 끝나던 구멍을 막는다.
- 이미 저장된 model_version 행은 --confirm-replace 없이는 덮지
  않는다. lift 3.72배는 라벨 v1 잠정치 동결 상태라, 라벨이 바뀐
  뒤 조용히 재실행하면 대시보드·README의 잠정치 표기와 숫자가
  어긋난다. 덮을 때는 표기 갱신을 함께 해야 한다.
- z2 numeric NaN/Infinity와 y가 0/1이 아닌 행은 조용히 넣거나
  빼지 않고 실행을 중단한다. NTILE 동점은 corp_code·bsns_year로
  순서를 고정해 재실행 재현성을 보장한다.
"""

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import connect_db

MODEL_VERSION = "z2clip-v2"


def wilson(events: int, n: int) -> tuple[float, float]:
    if isinstance(events, bool) or isinstance(n, bool):
        raise ValueError(f"wilson 입력 이상: events={events!r}, n={n!r}")
    if not isinstance(events, int) or not isinstance(n, int):
        raise ValueError(f"wilson 입력은 정수여야 합니다: events={events!r}, n={n!r}")
    if n <= 0 or not 0 <= events <= n:
        raise ValueError(f"wilson 입력 범위 이상: events={events}, n={n}")
    p = events / n
    z = 1.96
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def validate_rows(rows) -> list[tuple[int, int, int]]:
    """집계 행이 분위 1~10 전부인지, 건수가 말이 되는지 검증한다."""
    cleaned = []
    for row in rows:
        if len(row) != 3:
            raise ValueError(f"백테스트 집계 행 모양 이상: {row!r}")
        decile, n, events = row
        for value in (decile, n, events):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"백테스트 집계 값은 정수여야 합니다: {row!r}")
        if n <= 0 or not 0 <= events <= n:
            raise ValueError(f"백테스트 집계 건수 이상: {row!r}")
        cleaned.append((decile, n, events))
    if sorted(d for d, _, _ in cleaned) != list(range(1, 11)):
        raise ValueError(
            "백테스트 분위가 1~10 전부가 아닙니다. 기존 동결 행을 "
            f"지우지 않고 중단합니다: {cleaned!r}")
    if sum(events for _, _, events in cleaned) == 0:
        raise ValueError(
            "이벤트가 0건이라 lift를 계산할 수 없습니다. 기존 동결 "
            "행을 지우지 않고 중단합니다.")
    return sorted(cleaned)


# 표본 정의는 기존과 같다. 달라진 것은 경계뿐이다:
# - z2 유한성: PG numeric에서 NaN은 가장 크게 정렬되므로
#   z2 < 'Infinity' 조건이 NaN과 +Infinity를 함께 거른다.
# - bad_y/bad_z2를 세어 0이 아니면 중단한다(조용한 제외 금지).
SCORED_CTE = """
    WITH scored AS (
        SELECT l.y, s.z2, l.corp_code, l.bsns_year,
               NTILE(10) OVER (ORDER BY s.z2, l.corp_code, l.bsns_year) AS decile
        FROM labels l
        JOIN credit_signals s
          ON s.corp_code = l.corp_code AND s.bsns_year = l.bsns_year
        WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
          AND s.z2 > '-Infinity'::numeric AND s.z2 < 'Infinity'::numeric
          AND l.corp_code IN (SELECT corp_code FROM companies WHERE corp_name !~ '스팩|기업인수목적')
    )
"""

DIAGNOSTIC_SQL = """
    SELECT
      COUNT(*) FILTER (WHERE l.y NOT IN (0, 1)) AS bad_y,
      COUNT(*) FILTER (WHERE NOT (s.z2 > '-Infinity'::numeric
                                  AND s.z2 < 'Infinity'::numeric)) AS bad_z2
    FROM labels l
    JOIN credit_signals s
      ON s.corp_code = l.corp_code AND s.bsns_year = l.bsns_year
    WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
      AND l.corp_code IN (SELECT corp_code FROM companies WHERE corp_name !~ '스팩|기업인수목적')
"""


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--confirm-replace", action="store_true",
        help="이미 저장된 동결 행을 덮어쓰는 것을 명시적으로 확인한다. "
             "덮은 뒤에는 대시보드·README의 라벨 버전 표기를 함께 갱신할 것.")
    args = ap.parse_args(argv)

    conn = connect_db()
    try:
        cur = conn.cursor()
        cur.execute(DIAGNOSTIC_SQL)
        bad_y, bad_z2 = cur.fetchone()
        if bad_y or bad_z2:
            raise ValueError(
                f"표본에 이상 행이 있어 중단합니다: y가 0/1이 아닌 행 "
                f"{bad_y}건, z2 비유한 행 {bad_z2}건. 기존 동결 행은 그대로 둡니다.")
        # SUM(y)는 y 열 타입에 따라 Decimal로 돌아올 수 있어
        # validate_rows의 정수 검사를 통과하지 못한다. ::int로 고정한다.
        cur.execute(
            SCORED_CTE
            + "SELECT decile, COUNT(*)::int, SUM(y)::int FROM scored "
              "GROUP BY decile ORDER BY decile")
        rows = validate_rows(cur.fetchall())
        cur.execute(
            "SELECT COUNT(*) FROM backtest_results WHERE model_version = %s",
            (MODEL_VERSION,))
        (existing,) = cur.fetchone()
        if existing and not args.confirm_replace:
            raise SystemExit(
                f"backtest_results에 {MODEL_VERSION} 행 {existing}건이 이미 "
                "있습니다. 동결 숫자를 덮으려면 --confirm-replace를 붙여 "
                "다시 실행하고, 대시보드·README의 라벨 버전 표기를 함께 "
                "갱신하십시오. 이번 실행은 아무것도 바꾸지 않았습니다.")
        cur.execute(
            "DELETE FROM backtest_results WHERE model_version = %s",
            (MODEL_VERSION,))
        for decile, n, events in rows:
            lo, hi = wilson(events, n)
            cur.execute(
                "INSERT INTO backtest_results "
                "(model_version, decile, n, events, event_rate, ci_lo, ci_hi) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (MODEL_VERSION, decile, n, events, events / n, lo, hi),
            )
            print(decile, n, events, f"{events / n:.4f}", f"CI {lo:.4f}-{hi:.4f}")
        total_n = sum(n for _, n, _ in rows)
        total_events = sum(events for _, _, events in rows)
        d1_n, d1_events = rows[0][1], rows[0][2]
        print(f"전체 {total_events}/{total_n}={total_events / total_n:.4f}, "
              f"1분위 {d1_events}/{d1_n}={d1_events / d1_n:.4f}, "
              f"lift {(d1_events / d1_n) / (total_events / total_n):.4f} "
              f"(model_version={MODEL_VERSION}; 라벨 버전 표기는 "
              "대시보드·README와 함께 확인할 것)")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
