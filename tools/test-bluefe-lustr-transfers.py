"""Exercise native v2 proofs, independent replay and recovery with an installed kit."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class TransferAdmission(unittest.TestCase):
    def test_replay_requires_the_same_moves_and_a_clean_compiler(self):
        kit = Path(os.environ['BLUEFE_TEST_NATIVE']).resolve(strict=True)
        sdk = Path(os.environ['BLUEFE_TEST_SDK']).resolve(strict=True)
        verify = Path(__file__).with_name('bluefe-lustr-verification.py')
        with tempfile.TemporaryDirectory(prefix='bluefe-transfer-') as work:
            root = Path(work)
            manifest = root / 'Cargo.toml'
            manifest.write_text('[workspace]\nresolver="3"\nmembers=["policy","client"]\n')
            for name in ('policy', 'client'):
                (root / name / 'src').mkdir(parents=True)
                dependency = '[dependencies]\npolicy={path="../policy"}\n' if name == 'client' else ''
                (root / name / 'Cargo.toml').write_text(
                    f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2024"\n{dependency}')
            lib = root / 'policy/src/lib.rs'
            source = """#![no_std]
pub struct Pair<T> { pub first: T, pub second: T }
pub fn reversed<T>(a: T, b: T) -> Pair<T> { Pair { first: b, second: a } }
pub fn forward<T>(x: T) -> T { x }
pub fn permitted(n: u32) -> bool { n < 80 }
"""
            lib.write_text(source)
            (root / 'client/src/main.rs').write_text('fn main() { let _ok = policy::permitted(1); }\n')
            subprocess.run([kit / 'bin/cargo', 'generate-lockfile', '--offline'], cwd=root, check=True)
            args = ['--toolchain', kit, '--sdk', sdk, '--manifest-path', manifest]
            store = root / 'store'
            first = root / 'first/verified-workspace.json'

            def run(*options, accept=True):
                result = subprocess.run([sys.executable, verify, *options], cwd=root,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, accept, result.stderr)
                return result

            run(*args, '--output', first.parent)
            report = json.loads(first.read_text())
            digest = report['admission_sha256']
            self.assertEqual(report['contract'], 'scalar-ir-and-linear-transfers')
            self.assertIs(report['backend_verified'], False)
            for op in ('check', 'build'):
                policy, client = report['phases'][op]['proofs']
                self.assertEqual(policy['schema'], 'lustr-purity-v2')
                self.assertEqual(policy['functions'], 3)
                self.assertEqual({w['name']: w['moves'] for w in policy['linear_transfers']},
                                 {'reversed': [1, 0], 'forward': [0]})
                self.assertEqual(client['schema'], 'lustr-purity-v1')
                self.assertEqual(client['dependency_targets'], [policy['target_sha256']])
            replay = [*args, '--admit', first, '--generation-store', store]
            run(*replay, '--output', root / 'second')
            lib.write_text(source.replace('first: b, second: a', 'first: a, second: b'))
            failure = run(*replay, '--output', root / 'edited', accept=False)
            self.assertIn('replay differs', failure.stderr)
            self.assertFalse((root / 'edited/verified-workspace.json').exists())
            output = root / 'restored'
            run('--generation-store', store, '--verify-generation', digest, '--restore-to', output)
            binary, = output.glob('*/executable')
            subprocess.run([binary], check=True)


if __name__ == '__main__':
    unittest.main()
