"""apply_migration 경계 테스트 (2027-01-01 유휴 감사).

기존 문제: 빈 폴더·형식 없는 파일·중복 번호·빈 파일이 전부
성공(종료 0)으로 통과해 채점이 옛 스키마로 진행될 수 있었고,
중간 실패 때 롤백·연결 닫기가 없었다.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location(
    "apply_migration", ROOT / "scripts" / "apply_migration.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append(sql)
        if "BOOM" in sql:
            raise RuntimeError("boom")
        if "TXIDCHANGE" in sql:
            self.conn.txid += 1

    def fetchone(self):
        return (self.conn.txid,)

    def fetchall(self):
        return [("companies",), ("risk_scores",)]


class FakeConn:
    def __init__(self):
        self.executed = []
        self.committed = False
        self.rolled_back = False
        self.closed = False
        self.autocommit = False
        self.commit_fails = False
        self.txid = 1

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.commit_fails:
            raise RuntimeError("commit failed")
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def make_dir(test, files):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    (root / "migrations").mkdir()
    for name, body in files.items():
        (root / "migrations" / name).write_bytes(
            body if isinstance(body, bytes) else body.encode("utf-8"))
    return root


class CollectTest(unittest.TestCase):
    def test_empty_dir_rejected(self):
        root = make_dir(self, {})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_missing_dir_rejected(self):
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(Path("/nonexistent-xyz/migrations"))

    def test_bad_names_rejected(self):
        for name in ("zzz.sql", "18.sql", "1000_x.sql", "001.sql",
                     "001_X.sql", "001-x.sql"):
            root = make_dir(self, {name: "SELECT 1;"})
            with self.assertRaises(mod.MigrationError, msg=name):
                mod.collect_migrations(root / "migrations")

    def test_duplicate_number_rejected(self):
        root = make_dir(self, {"001_a.sql": "SELECT 1;",
                               "001_b.sql": "SELECT 2;"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_empty_file_rejected(self):
        root = make_dir(self, {"001_a.sql": "  \n"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_transaction_end_rejected(self):
        for body in ("SELECT 1;\nCOMMIT;\n", "select 1;\n  rollback ;\n"):
            root = make_dir(self, {"001_a.sql": body})
            with self.assertRaises(mod.MigrationError, msg=body):
                mod.collect_migrations(root / "migrations")

    def test_plpgsql_begin_end_allowed(self):
        body = ("CREATE FUNCTION f() RETURNS void AS $$\nBEGIN\n"
                 "  RAISE NOTICE 'x';\nEND;\n$$ LANGUAGE plpgsql;\n")
        root = make_dir(self, {"001_a.sql": body})
        self.assertEqual(len(mod.collect_migrations(root / "migrations")), 1)

    def test_bom_stripped(self):
        root = make_dir(self, {"001_a.sql": b"\xef\xbb\xbfSELECT 1;"})
        [(name, sql)] = mod.collect_migrations(root / "migrations")
        self.assertFalse(sql.startswith("\ufeff"))

    def test_sorted_by_number(self):
        root = make_dir(self, {"010_b.sql": "SELECT 10;",
                               "002_a.sql": "SELECT 2;",
                               "998_c.sql": "SELECT 998;"})
        names = [n for n, _ in mod.collect_migrations(root / "migrations")]
        self.assertEqual(names, ["002_a.sql", "010_b.sql", "998_c.sql"])

    def test_transaction_end_variants_rejected(self):
        for body in ("SELECT 1; COMMIT;", "COMMIT WORK;",
                     "END;", "ABORT;", "SELECT 1;\nROLLBACK"):
            root = make_dir(self, {"001_a.sql": body})
            with self.assertRaises(mod.MigrationError, msg=body):
                mod.collect_migrations(root / "migrations")

    def test_tx_words_in_comment_and_dollar_allowed(self):
        body = ("/* COMMIT; */\n-- ROLLBACK;\n"
                 "DO $$ BEGIN RAISE NOTICE 'END;'; END $$;\nSELECT 1;\n")
        root = make_dir(self, {"001_a.sql": body})
        self.assertEqual(len(mod.collect_migrations(root / "migrations")), 1)

    def test_comment_only_rejected(self):
        root = make_dir(self, {"001_a.sql": "-- only\n/* comment */\n"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_uppercase_extension_rejected(self):
        root = make_dir(self, {"001_a.sql": "SELECT 1;",
                               "002_b.SQL": "SELECT 2;"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_symlink_rejected(self):
        root = make_dir(self, {"001_a.sql": "SELECT 1;"})
        (root / "migrations" / "002_b.sql").symlink_to(
            root / "migrations" / "001_a.sql")
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_savepoint_and_prepare_rejected(self):
        # 저장점 롤백은 앞 파일 변경을 조용히 취소할 수 있어 최상위
        # 저장점 문장은 전부 거부한다(함수 본문 안은 달러 인용이라 통과).
        for body in ("SAVEPOINT s; SELECT 1;", "ROLLBACK TO s;",
                     "RELEASE SAVEPOINT s;", "PREPARE TRANSACTION 'x';"):
            root = make_dir(self, {"001_a.sql": body})
            with self.assertRaises(mod.MigrationError, msg=body):
                mod.collect_migrations(root / "migrations")

    def test_nested_comment_and_ident_dollar(self):
        for body in ("/* outer /* inner */ ' */ COMMIT;",
                     "SELECT 1 AS x$$; COMMIT;"):
            root = make_dir(self, {"001_a.sql": body})
            with self.assertRaises(mod.MigrationError, msg=body):
                mod.collect_migrations(root / "migrations")
        root = make_dir(self, {"001_a.sql": "/* outer /* inner */ outer */"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_nul_rejected(self):
        root = make_dir(self, {"001_a.sql": "SELECT 1;\x00SELECT 2;"})
        with self.assertRaises(mod.MigrationError):
            mod.collect_migrations(root / "migrations")

    def test_non_utf8_rejected_with_filename(self):
        root = make_dir(self, {"001_a.sql": "SELECT '한글';".encode("cp949")})
        with self.assertRaises(mod.MigrationError) as ctx:
            mod.collect_migrations(root / "migrations")
        self.assertIn("001_a.sql", str(ctx.exception))

    def test_real_migrations_collect(self):
        migrations = mod.collect_migrations(ROOT / "migrations")
        self.assertGreaterEqual(len(migrations), 17)


class ApplyTest(unittest.TestCase):
    def test_success_commits_with_lock_first(self):
        conn = FakeConn()
        tables = mod.apply_migrations(
            conn, [("001_a.sql", "SELECT 1;"), ("002_b.sql", "SELECT 2;")])
        self.assertEqual(tables, ["companies", "risk_scores"])
        self.assertTrue(conn.committed)
        self.assertFalse(conn.rolled_back)
        self.assertIn("pg_advisory_xact_lock", conn.executed[1])

    def test_autocommit_rejected(self):
        conn = FakeConn()
        conn.autocommit = True
        with self.assertRaises(mod.MigrationError):
            mod.apply_migrations(conn, [("001_a.sql", "SELECT 1;")])
        self.assertEqual(conn.executed, [])

    def test_commit_failure_attempts_rollback(self):
        conn = FakeConn()
        conn.commit_fails = True
        with self.assertRaises(RuntimeError):
            mod.apply_migrations(conn, [("001_a.sql", "SELECT 1;")])
        self.assertTrue(conn.rolled_back)

    def test_lock_timeout_set_before_lock(self):
        conn = FakeConn()
        mod.apply_migrations(conn, [("001_a.sql", "SELECT 1;")])
        self.assertIn("lock_timeout", conn.executed[0])
        self.assertIn("pg_advisory_xact_lock", conn.executed[1])

    def test_txid_change_detected(self):
        conn = FakeConn()
        with self.assertRaises(mod.MigrationError):
            mod.apply_migrations(conn, [("001_a.sql", "TXIDCHANGE;")])
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)

    def test_failure_rolls_back_and_raises(self):
        conn = FakeConn()
        with self.assertRaises(RuntimeError):
            mod.apply_migrations(
                conn, [("001_a.sql", "SELECT 1;"), ("002_b.sql", "BOOM;")])
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)


class MainTest(unittest.TestCase):
    def run_main(self, files, conn):
        root = make_dir(self, files)
        old_root, old_connect = mod.ROOT, mod.connect_db
        mod.ROOT = root
        mod.connect_db = lambda: conn
        try:
            return mod.main()
        finally:
            mod.ROOT, mod.connect_db = old_root, old_connect

    def test_bad_list_fails_before_connect(self):
        conn = FakeConn()
        code = self.run_main({}, conn)
        self.assertEqual(code, 1)
        self.assertEqual(conn.executed, [])

    def test_failure_returns_1_and_closes(self):
        conn = FakeConn()
        code = self.run_main({"001_a.sql": "BOOM;"}, conn)
        self.assertEqual(code, 1)
        self.assertTrue(conn.rolled_back)
        self.assertTrue(conn.closed)

    def test_success_returns_0_and_closes(self):
        conn = FakeConn()
        code = self.run_main({"001_a.sql": "SELECT 1;"}, conn)
        self.assertEqual(code, 0)
        self.assertTrue(conn.committed)
        self.assertTrue(conn.closed)


if __name__ == "__main__":
    unittest.main()
