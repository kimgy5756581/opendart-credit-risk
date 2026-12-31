import os, subprocess, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import config

class ConfigBoundaryTest(unittest.TestCase):
    def test_invariants(self):
        config._validate()
        self.assertEqual(config.MAIN_CAP_AMOUNT_KRW, 500_000)
    def test_cli_override_rejected_in_plan_only(self):
        agent = os.path.join(os.path.dirname(__file__), "..", "daily_run.py")
        r = subprocess.run([sys.executable, agent, "--plan-only",
                            "--capital", "100000000",
                            "--max-per-stock", "10000000"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("dry-run", r.stderr)
    def test_cli_guards(self):
        agent = os.path.join(os.path.dirname(__file__), "..", "daily_run.py")
        cases = [["--execute","--plan-only","--capital","100000000"],
                 ["--init-shadow-v2","--max-per-stock","10000000"],
                 ["--capital","100000000"],  # dry-run+운영 폴더
                 ["--plan-only","--log-dir","/tmp/x"],
                 ["--plan-only","--date","1999-01-01"],
                 ["--plan-only","--no-ml-brake"],
                 []]  # 기본 dry-run도 운영 폴더 기록 거부]
        for c in cases:
            r = subprocess.run([sys.executable, agent]+c,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, c)
    def test_ops_runner_args_allowed(self):
        import argparse
        from daily_run import cli_guard_error, DEFAULT_CAPITAL, DEFAULT_MAX_PER_STOCK, LOG_DIR
        args = argparse.Namespace(execute=True, plan_only=True,
            init_shadow_v2=False, capital=DEFAULT_CAPITAL,
            max_per_stock=DEFAULT_MAX_PER_STOCK, log_dir=LOG_DIR,
            date=None, no_ml_brake=False, no_shadow=False)
        self.assertIsNone(cli_guard_error(args))
    def test_run_daily_guard(self):
        from daily_run import run_daily
        with self.assertRaises(ValueError):
            run_daily(plan_only=True, capital=100_000_000, log_dir=None)
if __name__ == "__main__":
    unittest.main()
