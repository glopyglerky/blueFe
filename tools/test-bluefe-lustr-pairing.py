import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('pairing', Path(__file__).with_name('bluefe-lustr-pairing.py'))
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.sdk = self.root / 'sdk'
        self.tc = self.root / 'toolchain'
        self.rev = '1' * 40
        self.tree = '2' * 40
        self.rust = '3' * 40
        pin = {'source': self.rust, 'driver_file': 'driver.so', 'llvm_file': 'llvm.so'}
        for name, path in {'rustc': 'bin/rustc', 'cargo': 'bin/cargo', 'driver': 'lib/driver.so', 'llvm': 'lib/llvm.so'}.items():
            f = self.sdk / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(name)
            pin[name + '_sha256'] = P.digest(f)
        (self.source / 'upstream').mkdir(parents=True)
        (self.source / 'upstream/bluefe-core.pin').write_text('\n'.join(f'{k} = "{v}"' for k,v in pin.items()))
        self.receipt = dict(schema='lustr-build-v1', source_commit=self.rev, source_tree=self.tree, rust_source=self.rust, sha256={})
        for name in P.REQUIRED_COMPONENTS:
            f = self.tc / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text('cargo' if name == 'bin/cargo' else name)
            self.receipt['sha256'][name] = P.digest(f)
        (self.tc / 'bin/rustc').symlink_to('lustr')
        self.save()

    def save(self):
        (self.tc / 'lib/lustr-build.json').write_text(json.dumps(self.receipt))

    def check(self, dirty=False):
        def git(root, *args):
            if args[0] == 'status':
                return ' M Cargo.toml' if dirty else ''
            return self.tree if args[-1] == 'HEAD^{tree}' else self.rev
        with patch.object(P, 'git', git), patch.object(P, 'run', return_value=SimpleNamespace(returncode=0, stdout='commit-hash: ' + self.rust)):
            return P.read_receipt(self.source, self.tc, self.sdk, self.rev)

    def test_actual_source_pin_and_ambiguous_revision(self):
        pin = Path(__file__).resolve().parents[1] / 'upstream/rust.pin'
        self.assertRegex(P.bluefe_revision(pin), r'^[0-9a-f]{40}$')
        copy = self.root / 'duplicate.pin'
        copy.write_text(pin.read_text() + f'\nrevision = "{self.rev}"\n')
        with self.assertRaises(ValueError):
            P.bluefe_revision(copy)

    def test_matching_receipt(self):
        self.assertEqual(self.check()['rust_source'], self.rust)

    def test_source_revision_tree_and_dirty_changes_rejected(self):
        with self.assertRaises(ValueError):
            self.check(True)
        for key in ('source_commit', 'source_tree', 'rust_source'):
            original = self.receipt[key]
            self.receipt[key] = '4' * 40
            self.save()
            with self.assertRaises(ValueError):
                self.check()
            self.receipt[key] = original

    def test_redirected_compiler_entry_rejected(self):
        (self.tc / 'bin/rustc').unlink()
        (self.tc / 'bin/rustc').symlink_to(self.sdk / 'bin/rustc')
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_driver_hash_rejected(self):
        del self.receipt['sha256']['libexec/lustr-host-proc-macro/bin/lustr-rustc-host-proc-macro']
        self.save()
        with self.assertRaises(ValueError):
            self.check()

    def test_native_only_receipt_must_match_the_actual_installation(self):
        self.assertTrue(self.check()['rust_driver_installed'])
        self.receipt['rust_driver'] = False
        self.save()
        with self.assertRaisesRegex(ValueError, 'driver component'):
            self.check()
        del self.receipt['sha256'][P.HOST_COMPILER]
        self.save()
        with self.assertRaisesRegex(ValueError, 'driver component'):
            self.check()
        (self.tc / P.HOST_COMPILER).unlink()
        self.assertFalse(self.check()['rust_driver_installed'])
        (self.tc / 'lib/driver.so').symlink_to(self.sdk / 'lib/driver.so')
        with self.assertRaisesRegex(ValueError, 'driver component'):
            self.check()

    def test_native_only_does_not_relax_compiler_hashes(self):
        self.receipt['rust_driver'] = False
        (self.tc / P.HOST_COMPILER).unlink()
        del self.receipt['sha256'][P.HOST_COMPILER]
        del self.receipt['sha256']['bin/lust-core']
        self.save()
        with self.assertRaisesRegex(ValueError, 'required compiler files'):
            self.check()

    def test_driver_mode_must_be_explicitly_boolean(self):
        self.receipt['rust_driver'] = 0
        self.save()
        with self.assertRaisesRegex(ValueError, 'boolean'):
            self.check()

    def test_modified_binary_rejected(self):
        (self.tc / 'bin/lustr').write_text('different executable')
        with self.assertRaises(ValueError):
            self.check()

    def test_modified_sdk_rejected(self):
        (self.sdk / 'lib/driver.so').write_text('different library')
        with self.assertRaises(ValueError):
            self.check()

    def test_receipt_escape_rejected(self):
        self.receipt['sha256']['../escape'] = 'f' * 64
        self.save()
        with self.assertRaises(ValueError):
            self.check()

    def test_projection_rejects_an_unreported_compiler_or_driver(self):
        def command(argv, cwd, env):
            self.assertEqual(env['LUSTR_DENY_RUST_DRIVER'], '1')
            if 'generate-lockfile' in argv:
                self.assertTrue((cwd / 'schema/src/lib.rs').is_file())
                return SimpleNamespace(returncode=0)
            Path(env['LUSTR_TRACE_PATH']).write_text('{"engine":"lust"}\n' * 2)
            Path(env['LUSTR_WORK_PATH']).write_text(
                '{"schema":"lustr-work-v1","event":"rust-driver","crate":"schema"}\n'
                '{"schema":"lustr-work-v1","event":"native","crate":"reader"}\n')
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with patch.object(P, 'run', command), self.assertRaisesRegex(ValueError, 'independent projection work'):
            P.projection(self.tc, self.sdk, self.root)

    def exercise(self, event, wrong_runtime=False, conflict=False):
        out = self.root / 'output'
        out.mkdir()
        last = {}
        def command(argv, cwd=None, env=None):
            if 'generate-lockfile' in argv:
                self.assertEqual((cwd / 'src/main.rs').read_text(), P.source(10))
                return SimpleNamespace(returncode=0)
            if len(argv) == 1:
                return SimpleNamespace(returncode=0, stdout=str(999 if wrong_runtime else 7 ^ last['value']))
            text = (cwd / 'src/main.rs').read_text()
            invalid = 'x ^ true' in text
            value = 'true' if invalid else int(text.split('x ^ ')[1].split(' }')[0])
            fresh = last.get('text') == text and last.get('op') == argv[1]
            last.update(text=text, op=argv[1], value=value)
            self.assertEqual(Path(env['RUSTC']), self.tc / 'bin/rustc')
            forbid = env.get('LUSTR_DENY_RUST_DRIVER') == '1'
            if forbid:
                self.assertTrue(env['CARGO_TARGET_DIR'].endswith('/strict-target'))
                if event != 'native' or conflict:
                    Path(env['LUSTR_WORK_PATH']).write_text(json.dumps(dict(schema='lustr-work-v1', event='driver-denied')))
                    return SimpleNamespace(returncode=101, stdout='', stderr='')
            route = dict(engine='lust', entry='daemon') if event == 'native' and not conflict else dict(engine='lustr', entry='rust-complement')
            Path(env['LUSTR_TRACE_PATH']).write_text('' if fresh else json.dumps(route) + '\n')
            Path(env['LUSTR_WORK_PATH']).write_text('' if fresh else json.dumps(dict(schema='lustr-work-v1', event=event, crate='bluefe_pairing', role=argv[1])) + '\n')
            events = [dict(reason='compiler-message', message=dict(level='error', message='expected u64, found bool'))] if invalid else [dict(reason='compiler-artifact', target=dict(name='bluefe_pairing'), fresh=fresh)]
            return SimpleNamespace(returncode=101 if invalid else 0, stdout='\n'.join(map(json.dumps, events)), stderr='')
        with patch.object(P, 'run', command):
            return P.exercise(self.tc, out)

    def test_full_driver_is_compatible_and_independence_fails(self):
        result = self.exercise('rust-driver')
        self.assertTrue(result['compatibility'])
        self.assertFalse(result['independent_mixed'])
        self.assertFalse(result['strict_mixed_build'])
        self.assertFalse(result['full_rust_coverage'])
        self.assertFalse(result['performance_qualified'])

    def test_native_work_qualifies_only_this_workload(self):
        self.assertTrue(self.exercise('native')['independent_mixed'])

    def test_native_event_with_driver_dispatch_cannot_qualify(self):
        self.assertFalse(self.exercise('native', conflict=True)['independent_mixed'])

    def test_wrong_executable_output_rejected(self):
        with self.assertRaises(ValueError):
            self.exercise('native', wrong_runtime=True)


if __name__ == '__main__':
    unittest.main()
