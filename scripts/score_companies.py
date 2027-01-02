"""전 기업의 최신 신호를 계산해 오늘 날짜 스냅샷으로 저장하고,
직전 스냅샷 대비 위험 구간에 새로 들어간 기업을 출력한다.

매일 수집(daily_ingest) 뒤에 실행하는 것을 전제로 한다.
구간: critical(같은 사업연도 감사의견 의견거절/부적정, 또는 자본잠식
50% 이상, 또는 자본총계 음수. stale보다 먼저 판정) / distress / grey /
safe / unknown(z2 없음) / stale(사업보고서 접수 후 456일 경과, 상폐·미제출 추정)

감사의견은 신호일과 같은 날 알려지므로 라벨에는 넣지 않고 차단
신호로만 쓴다(마이그레이션 014). 한정 의견은 저장만 하고 구간을
바꾸지 않는다.

분기 critical(마이그레이션 010 quarterly_critical 뷰): 연간
사업보고서보다 뒤의 사업연도 분기 재무상태표에서 자본잠식 50%
이상/자본 음수가 확인되면 연간 Z″ 구간과 무관하게 critical로
올린다. 같은 사업연도 분기는 연간 결산보다 앞선 시점이라 쓰지
않는다. 분기가 critical이 아니라는 정보는 뷰에 없으므로, 분기
회복으로 연간 critical을 내리지는 않는다(비대칭은 의도된 보수성).
"""

import sys
from decimal import Decimal, InvalidOperation

sys.path.insert(0, "scripts")
from dart_common import connect_db

MODEL_VERSION = "z2clip-v1"

# 스냅샷 날짜는 한국 날짜다. Supabase 기본 세션 시간대는 UTC라
# CURRENT_DATE를 쓰면 06:00 KST(=전날 21:00 UTC) 매일 실행이
# 전날 날짜 스냅샷을 만든다. 후보 신선도(3일) 판정이 하루
# 보수적으로 밀리고, 체크리스트의 "당일 스냅샷"과도 어긋난다.
KST_TODAY = "(now() AT TIME ZONE 'Asia/Seoul')::date"


def validate_cuts(distress_cut, grey_cut):
    """모델 기준값이 유한하고 순서가 맞는 숫자인지 확인한다.

    NaN 기준값은 Postgres numeric 비교에서 모든 z2보다 크게 취급돼
    전 기업을 distress로 만들 수 있고, 순서가 뒤집힌 기준값은
    grey 구간을 조용히 없앤다. 둘 다 채점을 시작하기 전에 막는다.
    """
    try:
        distress = Decimal(str(distress_cut))
        grey = Decimal(str(grey_cut))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise RuntimeError(
            f"model_params 기준값이 숫자가 아닙니다: "
            f"distress_cut={distress_cut!r}, grey_cut={grey_cut!r}") from exc
    if not distress.is_finite() or not grey.is_finite():
        raise RuntimeError(
            f"model_params 기준값이 유한하지 않습니다: "
            f"distress_cut={distress_cut!r}, grey_cut={grey_cut!r}")
    if distress >= grey:
        raise RuntimeError(
            f"model_params 기준값 순서가 잘못됐습니다: "
            f"distress_cut={distress} >= grey_cut={grey}")
    return distress, grey


def ensure_model_params(cur):
    # 이 스크립트의 구간 정의는 z2clip-v1에 묶여 있다. 다른 버전 행이
    # 나중에 들어와도 코드 변경 없이 조용히 모델이 바뀌지 않게,
    # 최신 행이 아니라 이 버전 행만 읽는다.
    cur.execute(
        "SELECT model_version, distress_cut, grey_cut FROM model_params "
        "ORDER BY created_at, model_version"
    )
    rows = cur.fetchall()
    for version, distress_cut, grey_cut in rows:
        if version == MODEL_VERSION:
            others = [r[0] for r in rows if r[0] != MODEL_VERSION]
            if others:
                print(f"경고: model_params에 다른 버전 행이 있습니다"
                      f"({', '.join(map(str, others))}). 이 스크립트는 "
                      f"{MODEL_VERSION}만 사용합니다")
            return validate_cuts(distress_cut, grey_cut)
    if rows:
        # 다른 버전만 있는데 v1을 새로 계산하면, 운영 모델이 바뀐
        # 것인지 행이 지워진 것인지 모른 채 옛 이름으로 새 기준값이
        # 생긴다. 최초 구축(행 없음)에서만 자동 고정을 허용한다.
        raise RuntimeError(
            f"model_params에 {MODEL_VERSION} 행이 없고 다른 버전만 "
            f"있습니다({', '.join(str(r[0]) for r in rows)}). "
            "자동 재생성하지 않습니다")
    # 백테스트 표본에서 하위 10% / 25% 지점을 한 번 계산해 고정한다.
    cur.execute(
        """
        SELECT percentile_cont(0.10) WITHIN GROUP (ORDER BY s.z2),
               percentile_cont(0.25) WITHIN GROUP (ORDER BY s.z2)
        FROM credit_signals s
        JOIN labels l USING (corp_code, bsns_year)
        WHERE l.y IS NOT NULL AND NOT l.already_distressed AND s.z2 IS NOT NULL
        """
    )
    row = cur.fetchone()
    if not row or row[0] is None or row[1] is None:
        raise RuntimeError(
            "model_params를 고정할 백테스트 표본이 비어 있습니다")
    distress_cut, grey_cut = validate_cuts(row[0], row[1])
    cur.execute(
        "INSERT INTO model_params (model_version, distress_cut, grey_cut, note) "
        "VALUES (%s, %s, %s, '백테스트 하위 10%%/25%% 지점, ' || "
        "to_char(now() AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') || ' 고정') "
        "ON CONFLICT (model_version) DO NOTHING",
        (MODEL_VERSION, distress_cut, grey_cut),
    )
    if cur.rowcount == 0:
        # 동시 실행이 먼저 고정했다. 그 값을 다시 읽어 쓴다.
        cur.execute(
            "SELECT distress_cut, grey_cut FROM model_params "
            "WHERE model_version = %s",
            (MODEL_VERSION,),
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError("model_params 동시 고정 뒤 재조회에 실패했습니다")
        return validate_cuts(row[0], row[1])
    print(f"model_params 고정: distress_cut={distress_cut:.2f}, grey_cut={grey_cut:.2f}")
    return distress_cut, grey_cut


def detect_schema(cur):
    """선택 마이그레이션의 적용 상태를 한 번에 확인한다.

    전부 없으면 기존 판정으로 진행하지만, 절반만 적용된 상태
    (예: equity 열만 있고 equity_source가 없음, 감사의견 표만 있고
    risk_scores 열이 없음)는 조용히 건너뛰지 않고 채점을 막는다.
    절반 적용을 건너뛰면 차단 신호가 빠진 채 safe가 나갈 수 있다.
    """
    cur.execute(
        """
        SELECT
          to_regclass('public.audit_opinions') IS NOT NULL,
          EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public'
                    AND table_name = 'risk_scores'
                    AND column_name = 'audit_opinion_class'),
          to_regclass('public.quarterly_critical') IS NOT NULL,
          EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public'
                    AND table_name = 'quarterly_critical'
                    AND column_name = 'equity'),
          EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public'
                    AND table_name = 'risk_scores'
                    AND column_name = 'equity'),
          EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public'
                    AND table_name = 'risk_scores'
                    AND column_name = 'equity_source'),
          to_regclass('public.candidate_inputs') IS NOT NULL,
          EXISTS (SELECT 1 FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                  WHERE n.nspname = 'public'
                    AND p.proname = 'refresh_candidate_inputs'
                    AND p.pronargs = 0)
        """
    )
    (audit_table, audit_column, quarterly, quarterly_equity,
     equity, equity_source, candidate_table, refresh_fn) = cur.fetchone()
    if bool(audit_table) != bool(audit_column):
        raise RuntimeError(
            "감사의견 마이그레이션이 절반만 적용됐습니다 "
            f"(audit_opinions={bool(audit_table)}, "
            f"risk_scores.audit_opinion_class={bool(audit_column)})")
    if bool(equity) != bool(equity_source):
        raise RuntimeError(
            "equity 마이그레이션이 절반만 적용됐습니다 "
            f"(equity={bool(equity)}, equity_source={bool(equity_source)})")
    if bool(candidate_table) != bool(refresh_fn):
        raise RuntimeError(
            "후보 입력 마이그레이션이 절반만 적용됐습니다 "
            f"(candidate_inputs={bool(candidate_table)}, "
            f"refresh_candidate_inputs={bool(refresh_fn)})")
    return {
        "has_audit": bool(audit_table),
        "has_quarterly": bool(quarterly),
        "quarterly_equity": bool(quarterly_equity),
        "has_equity": bool(equity),
        "has_candidate_inputs": bool(candidate_table),
    }


def run(cur):
    """스냅샷 저장과 후보 입력 갱신을 한 트랜잭션 안에서 실행한다.

    커밋은 호출자(main)가 한다. 후보 입력 갱신이 실패하면 점수
    스냅샷도 함께 롤백돼, 최신 점수와 옛 후보 입력이 갈라진 상태로
    남지 않는다.
    """
    # 수동 실행과 매일 워크플로가 겹치면 같은 스냅샷 삭제·삽입과
    # 후보 입력 전체 교체가 서로 밟을 수 있다. 트랜잭션 잠금으로
    # 한 번에 하나만 돌게 한다(커밋·롤백 때 자동 해제).
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('score_companies'))")
    distress_cut, grey_cut = ensure_model_params(cur)
    # 스냅샷 날짜는 실행당 한 번만 확정한다. 쿼리마다 now()를
    # 다시 잡으면 자정을 넘긴 수동 실행에서 INSERT 날짜와
    # 집계·직전 비교 날짜가 갈릴 수 있다(클로드 검수 M1).
    cur.execute(f"SELECT {KST_TODAY}")
    snap_date = cur.fetchone()[0]
    if snap_date is None:
        raise RuntimeError("스냅샷 날짜를 확정하지 못했습니다")

    # 미래 스냅샷이 있으면 후보 입력 갱신(최신 날짜 기준)이 오늘
    # 점수가 아니라 미래 행을 굳힌다. 조용히 진행하지 않는다.
    cur.execute(
        "SELECT MAX(snapshot_date), "
        "COUNT(*) FILTER (WHERE snapshot_date = %s), "
        "COUNT(*) FILTER (WHERE snapshot_date = "
        "  (SELECT MAX(snapshot_date) FROM risk_scores "
        "   WHERE snapshot_date < %s)) "
        "FROM risk_scores",
        (snap_date, snap_date),
    )
    latest_date, same_day_count, prev_count = cur.fetchone()
    if latest_date is not None and latest_date > snap_date:
        raise RuntimeError(
            f"미래 스냅샷이 이미 있습니다: {latest_date} > {snap_date}")

    schema = detect_schema(cur)
    for key, label in (("has_audit", "감사의견(014)"),
                       ("has_quarterly", "분기 critical(010/017)"),
                       ("has_candidate_inputs", "후보 입력(012)")):
        if not schema[key]:
            print(f"경고: {label} 마이그레이션이 없어 해당 차단·갱신 "
                  "없이 채점합니다. 운영 DB라면 적용 상태를 확인하세요")
    if schema["has_quarterly"]:
        # quarterly_critical 뷰는 미래 연도 분기를 포함해 최신 분기를
        # 먼저 고른다. 미래 분기 행이 하나라도 있으면 그 기업의 과거
        # critical이 뷰에서 사라져 safe로 뒤집힐 수 있어, 채점
        # SQL의 연도 상한만으로는 복구되지 않는다(챗지피티 검수 H1).
        cur.execute(
            "SELECT COUNT(DISTINCT corp_code) FROM fin_primary "
            "WHERE reprt_code IN ('11013', '11012', '11014') "
            "AND bsns_year > EXTRACT(YEAR FROM %s::date)::int",
            (snap_date,),
        )
        future_quarter_corps = cur.fetchone()[0]
        if future_quarter_corps:
            raise RuntimeError(
                f"미래 사업연도 분기 재무가 {future_quarter_corps}개 "
                "기업에 있어 채점을 중단합니다. 원천 날짜를 먼저 "
                "확인하세요")
    # 마이그레이션 014가 아직 없으면 감사의견 없이 기존 판정만 한다.
    has_audit = schema["has_audit"]
    audit_join = (
        "LEFT JOIN audit_opinions a USING (corp_code, bsns_year)"
        if has_audit else "")
    audit_column = ", audit_opinion_class" if has_audit else ""
    audit_value = ", a.opinion_class" if has_audit else ""
    audit_update = (
        ", audit_opinion_class = EXCLUDED.audit_opinion_class"
        if has_audit else "")
    audit_critical = (
        "WHEN a.opinion_class IN ('disclaimer', 'adverse') "
        "THEN 'critical' " if has_audit else "")
    # 마이그레이션 010이 아직 없으면 분기 critical 없이 기존 판정만 한다.
    has_quarterly = schema["has_quarterly"]
    quarterly_join = (
        "LEFT JOIN quarterly_critical q "
        "ON q.corp_code = s.corp_code AND q.bsns_year > s.bsns_year "
        "AND q.bsns_year <= EXTRACT(YEAR FROM %(snap)s::date)::int"
        if has_quarterly else "")
    quarterly_critical = (
        "WHEN q.corp_code IS NOT NULL THEN 'critical' "
        if has_quarterly else "")
    # 분기 행이 있으면 잠식률도 분기 값만 쓴다. COALESCE로 연간
    # 값을 섞으면 equity_source와 근거 출처가 어긋난다.
    impairment_expr = (
        "CASE WHEN q.corp_code IS NOT NULL THEN q.impairment_pct"
        " ELSE s.impairment_pct END"
        if has_quarterly else "s.impairment_pct")
    # 마이그레이션 021 전이면 equity 열이 없어 채우지 않는다.
    # guardrail/sell_rules가 자본 음수를 재확인하는 근거 열이다.
    has_equity = schema["has_equity"]
    # 분기 뷰에 equity 열이 실제로 있을 때만 분기 값을 쓴다.
    # 뷰 존재만 보고 q.equity를 쓰면 열이 없을 때 채점 전체가
    # 실패한다(클로드 검수 H2). 010/017 정의에는 열이 있다.
    quarterly_equity = bool(
        has_equity and has_quarterly and schema["quarterly_equity"])
    equity_column = ", equity, equity_source" if has_equity else ""
    if has_equity and quarterly_equity:
        # 분기 행이 있으면 equity도 분기 값만 쓴다. 분기 equity가
        # 비었다고 연간 값을 섞으면 잠식률(분기)과 자본총계(연간)의
        # 근거 시점이 갈린다.
        equity_value = (", CASE WHEN q.corp_code IS NOT NULL"
                        " THEN q.equity ELSE s.equity END,"
                        " CASE WHEN q.corp_code IS NOT NULL"
                        " THEN 'quarterly'"
                        " WHEN s.equity IS NOT NULL"
                        " THEN 'annual' END")
    elif has_equity:
        equity_value = (", s.equity,"
                        " CASE WHEN s.equity IS NOT NULL"
                        " THEN 'annual' END")
    else:
        equity_value = ""
    equity_update = (", equity = EXCLUDED.equity,"
                     " equity_source = EXCLUDED.equity_source"
                     ) if has_equity else ""
    # 같은 날 재실행에서 원천이 줄어든 기업은 오늘 스냅샷에서
    # 지운다. 지우지 않으면 옛 행이 오늘 날짜를 달고 남아 후보
    # 입력에 신선한 점수처럼 들어간다. scored가 비면 아래에서
    # 예외를 내 전체를 롤백하므로, 빈 원천이 기존 스냅샷을
    # 지운 채 커밋되는 일은 없다.
    cur.execute(
        f"""
        WITH scored AS MATERIALIZED (
            SELECT DISTINCT ON (s.corp_code)
                   s.corp_code, %(snap)s::date AS snapshot_date,
                   s.bsns_year, s.z2,
                   {impairment_expr} AS impairment_pct,
                   s.current_ratio_pct, s.debt_ratio_pct,
                   CASE {audit_critical}{quarterly_critical}
                        WHEN s.impairment_pct >= 50 OR s.equity < 0 THEN 'critical'
                        WHEN s.bsns_year > EXTRACT(YEAR FROM %(snap)s::date)::int
                             OR l.signal_dt IS NULL
                             OR l.signal_dt > %(snap)s
                             OR l.signal_dt < %(snap)s - 456 THEN 'stale'
                        WHEN s.z2 IS NULL THEN 'unknown'
                        WHEN s.z2 < %(distress)s THEN 'distress'
                        WHEN s.z2 < %(grey)s THEN 'grey'
                        ELSE 'safe' END AS band{audit_value}{equity_value}
            FROM credit_signals s
            JOIN companies c USING (corp_code)
            LEFT JOIN labels l USING (corp_code, bsns_year)
            {audit_join}
            {quarterly_join}
            WHERE c.corp_name !~ '스팩|기업인수목적'
            ORDER BY s.corp_code, s.bsns_year DESC
        ),
        removed AS (
            DELETE FROM risk_scores r
            WHERE r.snapshot_date = %(snap)s
              AND NOT EXISTS (SELECT 1 FROM scored x
                              WHERE x.corp_code = r.corp_code)
            RETURNING r.corp_code
        ),
        saved AS (
            INSERT INTO risk_scores
                (corp_code, snapshot_date, bsns_year, z2, impairment_pct,
                 current_ratio_pct, debt_ratio_pct, band{audit_column}{equity_column})
            SELECT * FROM scored
            ON CONFLICT (corp_code, snapshot_date) DO UPDATE SET
                bsns_year = EXCLUDED.bsns_year,
                z2 = EXCLUDED.z2,
                impairment_pct = EXCLUDED.impairment_pct,
                current_ratio_pct = EXCLUDED.current_ratio_pct,
                debt_ratio_pct = EXCLUDED.debt_ratio_pct,
                band = EXCLUDED.band{audit_update}{equity_update}
            RETURNING corp_code
        )
        SELECT (SELECT COUNT(*) FROM scored),
               (SELECT COUNT(*) FROM removed),
               (SELECT COUNT(*) FROM saved),
               (SELECT COUNT(DISTINCT x.corp_code) FROM scored x
                JOIN risk_scores p
                  ON p.corp_code = x.corp_code
                 AND p.snapshot_date IN (
                     %(snap)s,
                     (SELECT MAX(snapshot_date) FROM risk_scores
                      WHERE snapshot_date < %(snap)s))
                WHERE x.bsns_year < p.bsns_year)
        """,
        {"snap": snap_date, "distress": distress_cut,
             "grey": grey_cut},
    )
    (scored_count, removed_count, saved_count,
     year_regressed_count) = cur.fetchone()
    if not scored_count or not saved_count:
        raise RuntimeError(
            "채점 원천이 비어 있어 스냅샷을 저장하지 않습니다 "
            f"(scored={scored_count}, saved={saved_count})")
    print(f"스냅샷 저장: {saved_count}개 기업"
          f" (같은 날 재실행에서 빠진 기업 {removed_count}개 제거)")
    if prev_count and saved_count < prev_count:
        # 축소 자체를 막지는 않는다(상장폐지·스팩 전환 등 정상
        # 사유가 있다). 다만 부분 수집으로 후보 풀이 조용히
        # 줄어드는 경우와 구분할 수 있게 로그에 남긴다.
        print(f"경고: 스냅샷 기업 수가 직전 {prev_count}개에서 "
              f"{saved_count}개로 줄었습니다")
    if same_day_count and saved_count < same_day_count:
        print(f"경고: 같은 날 재실행에서 스냅샷 기업 수가 "
              f"{same_day_count}개에서 {saved_count}개로 줄었습니다")
    if year_regressed_count:
        # 부분 수집은 기업 수 축소가 아니라 최신 연도 행만 빠져
        # 직전 연도로 조용히 채점되는 형태로 나타날 수 있다.
        print(f"경고: 직전·같은 날 스냅샷보다 사업연도가 후퇴한 "
              f"기업이 {year_regressed_count}개 있습니다")

    # 후보 깔때기 입력 테이블을 새 스냅샷 기준으로 굳힌다.
    # 마이그레이션 012가 아직 없으면 건너뛴다. 표와 함수가
    # 절반만 있는 경우는 detect_schema가 이미 막았다.
    refreshed = None
    if schema["has_candidate_inputs"]:
        cur.execute("SELECT refresh_candidate_inputs()")
        refreshed = cur.fetchone()[0]
        if not refreshed:
            raise RuntimeError(
                "후보 입력 갱신 결과가 비어 있어 스냅샷을 확정하지 않습니다")
        print(f"후보 입력 갱신: {refreshed}개 기업")
    return {
        "snap_date": snap_date,
        "saved_count": saved_count,
        "removed_count": removed_count,
        "prev_count": prev_count,
        "same_day_count": same_day_count,
        "year_regressed_count": year_regressed_count,
        "refreshed_count": refreshed,
    }

def report(cur, snap_date):
    cur.execute(
        """
        SELECT band, COUNT(*) FROM risk_scores
        WHERE snapshot_date = %s GROUP BY band ORDER BY band
        """,
        (snap_date,),
    )
    print("구간별 기업 수:", cur.fetchall())

    cur.execute(
        """
        WITH dates AS (
            SELECT %(snap)s::date AS today,
                   (SELECT MAX(snapshot_date) FROM risk_scores
                    WHERE snapshot_date < %(snap)s) AS prev
        )
        SELECT c.corp_name, c.stock_code, t.band, t.z2, t.bsns_year
        FROM risk_scores t
        JOIN companies c USING (corp_code)
        CROSS JOIN dates d
        WHERE t.snapshot_date = d.today AND t.band IN ('critical', 'distress')
          AND d.prev IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM risk_scores p
              WHERE p.corp_code = t.corp_code
                AND p.snapshot_date = d.prev AND p.band IN ('critical', 'distress')
          )
        ORDER BY t.z2 ASC
        """,
        {"snap": snap_date},
    )
    new_entries = cur.fetchall()
    print(f"위험 구간 신규 진입: {len(new_entries)}개")
    for row in new_entries[:20]:
        print(row)


def main(conn=None):
    own_conn = conn is None
    if own_conn:
        conn = connect_db()
    if conn is None:
        raise RuntimeError(
            "DATABASE_URL이 없어 채점할 수 없습니다")
    if getattr(conn, "autocommit", False):
        # autocommit이면 스냅샷·후보 입력 원자성과 advisory lock이
        # 모두 무력화된다. 조용히 진행하지 않는다.
        if own_conn:
            conn.close()
        raise RuntimeError(
            "autocommit 연결에서는 채점하지 않습니다. "
            "트랜잭션 연결이 필요합니다")
    try:
        cur = conn.cursor()
        try:
            result = run(cur)
        except Exception:
            conn.rollback()
            raise
        conn.commit()
        # 보고 조회는 확정 뒤의 부가 출력이다. 여기서 실패해도
        # 스냅샷·후보 입력은 이미 확정됐으므로, 워크플로 다음
        # 단계(ML 채점)를 막지 않게 경고만 남긴다.
        try:
            report(cur, result["snap_date"])
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - 보고 실패 격리
            conn.rollback()
            print(f"경고: 스냅샷 보고 조회 실패(저장은 확정됨): {exc}")
        return result
    finally:
        if own_conn:
            conn.close()


if __name__ == "__main__":
    main()
