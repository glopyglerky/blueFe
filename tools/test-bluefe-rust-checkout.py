import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which('git')


class RustCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        (self.root / '.git').mkdir()
        shutil.copyfile(ROOT / '.gitmodules', self.root / '.gitmodules')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.log = self.root / 'git.jsonl'
        wrapper = self.bin / 'git'
        wrapper.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, subprocess, sys\n'
            'args = sys.argv[1:]\n'
            'if args[:2] == ["config", "--file"]:\n'
            '    sys.exit(subprocess.run([os.environ["TEST_REAL_GIT"], *args]).returncode)\n'
            'with open(os.environ["TEST_GIT_LOG"], "a") as stream:\n'
            '    stream.write(json.dumps(args) + "\\n")\n'
            'if args[:2] == ["submodule", "update"]:\n'
            '    if "lustr" in args or os.environ.get("TEST_FAIL_MODULE", "") in args:\n'
            '        sys.exit(1)\n'
            'sys.exit(0)\n')
        wrapper.chmod(0o700)
        text = (ROOT / '.github/workflows/ci.yml').read_text()
        self.command = re.search(
            r'      - name: checkout submodules\n        run: ([^\n]+)\n', text).group(1)
        script = ROOT / 'src/ci/scripts/checkout-submodules.sh'
        self.command = self.command.replace('src/ci/scripts/checkout-submodules.sh',
                                            'bash ' + shlex.quote(str(script)))
        self.modules = subprocess.check_output(
            [GIT, 'config', '--file', str(ROOT / '.gitmodules'), '--get-regexp', r'\.path$'],
            text=True).splitlines()
        self.modules = [line.split(' ', 1)[1] for line in self.modules]

    def checkout(self, skip=None, failure=None):
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                   TEST_REAL_GIT=GIT, TEST_GIT_LOG=str(self.log),
                   RUST_CI_OVERRIDE_RELEASE_CHANNEL='nightly')
        env.pop('SKIP_SUBMODULES', None)
        env.pop('TEST_FAIL_MODULE', None)
        if skip is not None:
            env['SKIP_SUBMODULES'] = skip
        if failure is not None:
            env['TEST_FAIL_MODULE'] = failure
        result = subprocess.run(['bash', '-euc', self.command], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=35)
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        return result, commands

    def assert_selection(self, skip=None):
        result, commands = self.checkout(skip)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        excluded = {'lustr', *(skip or '').split(',')}
        expected = [name for name in self.modules if name not in excluded]
        self.assertEqual(commands, [
            ['submodule', 'deinit', '-f', *expected],
            ['submodule', 'sync'],
            ['submodule', 'update', '-j', '16', '--init', '--recursive', '--depth', '1', *expected],
        ])

    def test_default_selection_retains_every_rust_dependency(self):
        self.assert_selection()

    def test_empty_selection_retains_every_rust_dependency(self):
        self.assert_selection('')

    def test_tidy_retains_its_existing_exclusion(self):
        self.assert_selection('src/gcc')

    def test_multiple_existing_exclusions_are_preserved(self):
        self.assert_selection('src/gcc,src/tools/rustc-perf')

    def test_required_rust_dependency_failure_remains_fatal(self):
        result, commands = self.checkout(failure='src/tools/cargo')
        self.assertNotEqual(result.returncode, 0)
        updates = [args for args in commands if args[:2] == ['submodule', 'update']]
        self.assertEqual(len(updates), 5)
        for args in updates:
            self.assertNotIn('lustr', args)
            self.assertIn('src/tools/cargo', args)


if __name__ == '__main__':
    unittest.main()
