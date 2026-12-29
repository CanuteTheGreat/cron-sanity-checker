"""Errant CLI standard (errant-solutions-web docs/CLI-STANDARD.md): help, typos, no --fail-on, six-field warning."""
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "cron_sanity_checker.py")


def run(*args, env=None):
    e = dict(os.environ, NO_COLOR="1", COLUMNS="200")
    e.update(env or {})
    p = subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, text=True, env=e)
    return p.returncode, p.stdout, p.stderr


class TestStandard(unittest.TestCase):
    def test_help_is_80_columns_and_has_examples_and_exit_table(self):
        rc, out, _ = run("--help")
        self.assertEqual(rc, 0)
        self.assertLessEqual(max(len(l) for l in out.splitlines()), 80)
        self.assertGreaterEqual(sum(l.startswith("  $ cron-sanity-checker") for l in out.splitlines()), 2)
        self.assertIn("Exit codes:\n  0  ", out)
        self.assertIn("This tool has no --fail-on", out)

    def test_typo_gets_a_suggestion(self):
        rc, out, err = run("--jsn", "* * * * *")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("did you mean --json?", err)

    def test_abbreviation_is_not_accepted(self):
        rc, _, err = run("--show", "2", "* * * * *")
        self.assertEqual(rc, 2)
        self.assertIn("did you mean --show-next?", err)

    def test_fail_on_does_not_exist(self):
        rc, out, err = run("--fail-on", "high", "* * * * *")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("unknown option --fail-on", err)

    def test_no_arguments_prints_help_on_stderr_and_exits_2(self):
        rc, out, err = run()
        self.assertEqual((rc, out), (2, ""))
        self.assertTrue(err.startswith("usage: cron-sanity-checker"))

    def test_selftest_crash_is_exit_3_one_line(self):
        rc, out, err = run("* * * * *", env={"ERRANT_SELFTEST_CRASH": "1"})
        self.assertEqual((rc, out), (3, ""))
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("cron-sanity-checker: error: unexpected RuntimeError", err)


class TestSixthField(unittest.TestCase):
    def warnings(self, expr):
        rc, out, _ = run("--json", expr)
        return rc, json.loads(out)["warnings"]

    def test_quartz_seconds_first_warns(self):
        rc, w = self.warnings("0 */5 * * * *")
        self.assertEqual(rc, 0)
        self.assertTrue(any("sixth field '*' looks like a schedule field" in x for x in w), w)

    def test_year_last_warns(self):
        _, w = self.warnings("0 0 1 1 * 2027")
        self.assertTrue(any("sixth field '2027'" in x for x in w), w)

    def test_names_and_lists_warn(self):
        _, w = self.warnings("0 0 * * * mon-fri")
        self.assertTrue(any("sixth field 'mon-fri'" in x for x in w), w)

    def test_real_commands_do_not_warn(self):
        for cmd in ("/usr/bin/backup", "noop", "run-parts /etc/cron.daily", "mon.sh", "5min-report", "./1"):
            _, w = self.warnings("0 3 * * * " + cmd)
            self.assertFalse(any("sixth field" in x for x in w), (cmd, w))

    def test_five_fields_get_the_dummy_command_without_warning(self):
        _, w = self.warnings("0 3 * * *")
        self.assertFalse(any("sixth field" in x for x in w), w)

    def test_crontab_file_lines_warn_with_their_line_number(self):
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "cron-sixth-%d.tab" % os.getpid())
        with open(path, "w") as f:
            f.write("0 3 * * * /bin/true\n0 */5 * * * *\n")
        try:
            rc, out, _ = run("--json", "--file", path)
        finally:
            os.unlink(path)
        w = json.loads(out)["warnings"]
        self.assertTrue(any(x.startswith("line 2: the sixth field '*'") for x in w), w)
        self.assertFalse(any(x.startswith("line 1: the sixth field") for x in w), w)


if __name__ == "__main__":
    unittest.main()
