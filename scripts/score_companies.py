"""전 기업의 최신 신호를 계산해 오늘 날짜 스냅샷으로 저장하고,
직전 스냅샷 대비 위험 구간에 새로 들어간 기업을 출력한다.

매일 수집(daily_ingest) 뒤에 실행하는 것을 전제로 한다.
"""

import sys

sys.path.insert(0, "scripts")
from dart_common import connect_db


def main():
    conn = connect_db()
    cur = conn.cursor()

    cur.execute(
        """
        INSERT INTO risk_scores
            (corp_code, snapshot_date, bsns_year, z2, impairment_pct,
             current_ratio_pct, debt_ratio_pct, band)
        SELECT DISTINCT ON (s.corp_code)
               s.corp_code, CURRENT_DATE, s.bsns_year, s.z2, s.impairment_pct,
               s.current_ratio_pct, s.debt_ratio_pct,
               CASE WHEN s.z2 IS NULL THEN 'unknown'
                    WHEN s.z2 < 1.1 THEN 'distress'
                    WHEN s.z2 < 2.6 THEN 'grey'
                    ELSE 'safe' END
        FROM credit_signals s
        ORDER BY s.corp_code, s.bsns_year DESC
        ON CONFLICT (corp_code, snapshot_date) DO UPDATE SET
            bsns_year = EXCLUDED.bsns_year,
            z2 = EXCLUDED.z2,
            impairment_pct = EXCLUDED.impairment_pct,
            current_ratio_pct = EXCLUDED.current_ratio_pct,
            debt_ratio_pct = EXCLUDED.debt_ratio_pct,
            band = EXCLUDED.band
        """
    )
    print(f"스냅샷 저장: {cur.rowcount}개 기업")
    conn.commit()

    cur.execute(
        """
        SELECT band, COUNT(*) FROM risk_scores
        WHERE snapshot_date = CURRENT_DATE GROUP BY band ORDER BY band
        """
    )
    print("구간별 기업 수:", cur.fetchall())

    # 직전 스냅샷 대비 위험 구간 신규 진입
    cur.execute(
        """
        WITH dates AS (
            SELECT MAX(snapshot_date) AS today,
                   (SELECT MAX(snapshot_date) FROM risk_scores
                    WHERE snapshot_date < CURRENT_DATE) AS prev
            FROM risk_scores
        )
        SELECT c.corp_name, c.stock_code, t.z2, t.bsns_year
        FROM risk_scores t
        JOIN companies c USING (corp_code)
        CROSS JOIN dates d
        WHERE t.snapshot_date = d.today AND t.band = 'distress'
          AND d.prev IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM risk_scores p
              WHERE p.corp_code = t.corp_code
                AND p.snapshot_date = d.prev AND p.band = 'distress'
          )
        ORDER BY t.z2 ASC
        """
    )
    new_entries = cur.fetchall()
    print(f"위험 구간 신규 진입: {len(new_entries)}개")
    for row in new_entries[:20]:
        print(row)

    cur.execute("SELECT corp_name, stock_code, bsns_year, z2, impairment_pct FROM watchlist LIMIT 10")
    print("watchlist 상위 10 (z2 낮은 순)")
    for row in cur.fetchall():
        print(row)
    conn.close()


if __name__ == "__main__":
    main()
