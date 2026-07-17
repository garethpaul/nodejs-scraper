import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]

STATIC_CHECK_DISPATCH = [
    "python3 <ROOT>/scripts/check-baseline.py",
    "python3 <ROOT>/test/test_makefile_root.py",
]
TEST_DISPATCH = ["npm test"]
DECLARED_DISPATCH = {
    "test": list(TEST_DISPATCH),
    "static-check": list(STATIC_CHECK_DISPATCH),
    "lint": list(STATIC_CHECK_DISPATCH),
    "build": list(STATIC_CHECK_DISPATCH),
    "verify": TEST_DISPATCH + STATIC_CHECK_DISPATCH,
    "check": TEST_DISPATCH + STATIC_CHECK_DISPATCH,
}

NPM_STUB = """#!/bin/sh
printf '%s\\n' "npm $*" >>"$SCRAPER_COMMAND_LOG"
if [ "npm $*" = "$SCRAPER_FAIL_COMMAND" ]; then
\tprintf '%s\\n' "injected failure: npm $*" >&2
\texit 91
fi
"""

# The Makefile resolves its trusted root through `python3 -c`, so that parse-time
# probe must reach the real interpreter; only gate script runs are recorded.
PYTHON_STUB = """#!/bin/sh
case $1 in
-c)
\texec "$SCRAPER_REAL_PYTHON" "$@"
\t;;
esac
printf '%s\\n' "python3 $*" >>"$SCRAPER_COMMAND_LOG"
if [ "python3 $*" = "$SCRAPER_FAIL_COMMAND" ]; then
\tprintf '%s\\n' "injected failure: python3 $*" >&2
\texit 91
fi
"""


class MakefileRootTests(unittest.TestCase):
    def run_make(self, *arguments, environment=None):
        with tempfile.TemporaryDirectory(prefix="node scraper make path ") as directory:
            root = Path(directory)
            checkout = root / "checkout [hostile] 'quote"
            checkout.mkdir()
            shutil.copyfile(ROOT / "Makefile", checkout / "Makefile")
            external = root / "external caller"
            external.mkdir()
            env = os.environ.copy()
            if environment:
                env.update(environment)
            result = subprocess.run(
                ["make", "--no-print-directory", "-n", "-f", str(checkout / "Makefile"), *arguments],
                cwd=external,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return result, checkout

    def run_dispatch(self, target, fail_command=None):
        """Run a target for real with stubbed npm/python3 and record what it dispatched."""
        with tempfile.TemporaryDirectory(prefix="node scraper dispatch ") as directory:
            root = Path(directory)
            checkout = root / "checkout [hostile] 'quote"
            checkout.mkdir()
            shutil.copyfile(ROOT / "Makefile", checkout / "Makefile")
            external = root / "external caller"
            external.mkdir()
            stub_bin = root / "stub bin"
            stub_bin.mkdir()
            for name, body in (("npm", NPM_STUB), ("python3", PYTHON_STUB)):
                stub = stub_bin / name
                stub.write_text(body, encoding="utf-8")
                stub.chmod(0o755)
            log = root / "commands.log"
            log.write_text("", encoding="utf-8")

            env = os.environ.copy()
            for inherited in ("MAKEFLAGS", "MAKELEVEL", "MAKEFILES", "MAKEFILE_LIST"):
                env.pop(inherited, None)
            env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
            env["SCRAPER_COMMAND_LOG"] = str(log)
            env["SCRAPER_REAL_PYTHON"] = sys.executable
            env["SCRAPER_FAIL_COMMAND"] = (
                fail_command.replace("<ROOT>", str(checkout)) if fail_command else ""
            )

            result = subprocess.run(
                ["make", "--no-print-directory", "-f", str(checkout / "Makefile"), target],
                cwd=external,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            observed = [
                line.replace(str(checkout), "<ROOT>")
                for line in log.read_text(encoding="utf-8").splitlines()
            ]
            return result, observed

    def test_aliases_dispatch_exactly_the_declared_verification_commands(self):
        for target, expected in DECLARED_DISPATCH.items():
            with self.subTest(target=target):
                result, observed = self.run_dispatch(target)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(expected, observed, f"{target} dispatch: {observed}")

    def test_every_dispatched_command_failure_fails_the_target(self):
        for target, expected in DECLARED_DISPATCH.items():
            for command in expected:
                with self.subTest(target=target, command=command):
                    result, observed = self.run_dispatch(target, fail_command=command)
                    self.assertNotEqual(
                        0,
                        result.returncode,
                        f"{target} ignored a failure from {command}: {observed}",
                    )

    def test_all_aliases_preserve_spaced_absolute_makefile_path(self):
        for target in ("check", "lint", "static-check", "test", "build", "verify"):
            for name, arguments, environment in (
                ("none", (target,), None),
                ("command", (target, "ROOT=/tmp/attacker-root"), None),
                ("environment", (target,), {"ROOT": "/tmp/attacker-root"}),
            ):
                with self.subTest(target=target, override=name):
                    result, checkout = self.run_make(*arguments, environment=environment)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertIn(str(checkout), result.stdout)
                    self.assertNotIn("/tmp/attacker-root", result.stdout)

    def test_command_line_makefile_list_override_fails_closed(self):
        result, _ = self.run_make("check", "MAKEFILE_LIST=/tmp/attacker/Makefile")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("MAKEFILE_LIST must not be overridden", result.stderr)

    def test_environment_makefile_list_override_fails_closed(self):
        result, _ = self.run_make(
            "-e", "check", environment={"MAKEFILE_LIST": "/tmp/attacker/Makefile"}
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("MAKEFILE_LIST must not be overridden", result.stderr)

    def test_makefiles_preload_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            preload = Path(directory) / "preload.mk"
            preload.write_text("override PYTHON := /bin/true\n", encoding="utf-8")
            result, _ = self.run_make(
                "static-check", environment={"MAKEFILES": str(preload)}
            )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("MAKEFILES must not be set", result.stderr)

    def test_python_override_cannot_replace_verifier(self):
        result, _ = self.run_make("static-check", "PYTHON=/tmp/fake-python")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("/tmp/fake-python", result.stdout)
        self.assertIn("python3", result.stdout)

    def test_earlier_makefile_cannot_poison_relative_trusted_makefile(self):
        with tempfile.TemporaryDirectory(prefix="node scraper earlier make ") as directory:
            checkout = Path(directory) / "checkout [hostile] 'quote"
            checkout.mkdir()
            shutil.copyfile(ROOT / "Makefile", checkout / "Makefile")
            early = Path(directory) / "early.mk"
            early.write_text("# inert\n", encoding="utf-8")
            result = subprocess.run(
                ["make", "--no-print-directory", "-n", "-f", str(early), "-f", "Makefile", "static-check"],
                cwd=checkout,
                env={"PATH": os.environ.get("PATH", "")},
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(str(checkout / "scripts/check-baseline.py"), result.stdout)
        self.assertNotIn(str(Path(directory) / "scripts/check-baseline.py"), result.stdout)


if __name__ == "__main__":
    unittest.main()
