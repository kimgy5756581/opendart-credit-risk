"""Z″ 10분위 백테스트 결과를 backtest_results에 고정 저장한다."""

import math
import sys

sys.path.insert(0, "scripts")
from dart_common import connect_db


def wilson(events: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = events / n
    z = 1.96
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def main() -> None:
    conn = connect_db()
    cur = conn.cursor()
    cur.execute(
        """
        WITH scored AS (
            SELECT l.y, s.z2,
                   NTILE(10) OVER (ORDER BY s.z2) AS decile
            FROM labels l
            JOIN credit_signals s
              ON s.corp_code = l.corp_code AND s.bsns_year = l.bsns_year
            WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
              AND l.corp_code IN (SELECT corp_code FROM companies WHERE corp_name !~ '스팩|기업인수목적')
        )
        SELECT decile, COUNT(*), SUM(y) FROM scored GROUP BY decile ORDER BY decile
        """
    )
    rows = cur.fetchall()
    cur.execute("DELETE FROM backtest_results WHERE model_version = 'z2clip-v2'")
    for decile, n, events in rows:
        lo, hi = wilson(events, n)
        cur.execute(
            "INSERT INTO backtest_results VALUES ('z2clip-v2', %s, %s, %s, %s, %s, %s)",
            (decile, n, events, events / n, lo, hi),
        )
        print(decile, n, events, f"{events / n:.4f}", f"CI {lo:.4f}-{hi:.4f}")
    conn.commit()
    conn.close()


if __name__ == "__main__":
    main()
