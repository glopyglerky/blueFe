import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import tempfile
import tomllib


def run(argv, cwd=None, env=None):
    return subprocess.run(list(map(str, argv)), cwd=cwd, env=env, capture_output=True, text=True, timeout=300)


def git(root, *args):
    result = run(['git', '-C', root, *args])
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout.strip()


def bluefe_revision(path):
    # Rust source paths are literal keys in the upstream guard's pin format.
    fields = [line for line in path.read_text().splitlines()
              if line.partition('=')[0].strip() == 'revision']
    if len(fields) != 1:
        raise ValueError('missing or ambiguous blueFe revision')
    value = tomllib.loads(fields[0])['revision']
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError('invalid blueFe revision')
    return value


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


HOST_COMPILER = 'libexec/lustr-host-proc-macro/bin/lustr-rustc-host-proc-macro'
REQUIRED_COMPONENTS = {
    'bin/lustr', 'bin/lust', 'bin/lust-core', 'bin/cargo', 'lib/liblustr_native_core.so',
    HOST_COMPILER,
}


def read_receipt(source, toolchain, sdk, revision):
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('lustr revision must be a complete commit ID')
    if git(source, 'rev-parse', 'HEAD') != revision:
        raise ValueError('Lustr checkout does not match requested revision')
    if git(source, 'status', '--porcelain', '--untracked-files=all'):
        raise ValueError('Lustr checkout contains uncommitted files')
    tree = git(source, 'rev-parse', 'HEAD^{tree}')
    pin = tomllib.loads((source / 'upstream/bluefe-core.pin').read_text())
    receipt = json.loads((toolchain / 'lib/lustr-build.json').read_text())
    if not isinstance(receipt, dict):
        raise ValueError('installed build receipt is not an object')
    if (receipt.get('schema'), receipt.get('source_commit'), receipt.get('source_tree'), receipt.get('rust_source')) != ('lustr-build-v1', revision, tree, pin['source']):
        raise ValueError('installed build receipt does not match source and Rust SDK')
    files = receipt.get('sha256')
    # Existing v1 receipts always require the host component. Only an
    # explicitly driver-free installation may omit it. Reject disagreement
    # with the dispatch path even if the extra file was left out of the hash list.
    driver = receipt.get('rust_driver', True)
    if not isinstance(driver, bool):
        raise ValueError('installed driver mode is not a boolean')
    required = REQUIRED_COMPONENTS if driver else REQUIRED_COMPONENTS - {HOST_COMPILER}
    if not isinstance(files, dict) or not required.issubset(files):
        raise ValueError('installed build receipt lacks required compiler files')
    if not driver and (HOST_COMPILER in files or os.path.lexists(toolchain / HOST_COMPILER)
                       or os.path.lexists(toolchain / 'lib' / pin['driver_file'])):
        raise ValueError('native-only installation includes a Rust driver component')
    if not (toolchain / 'bin/rustc').samefile(toolchain / 'bin/lustr'):
        raise ValueError('Cargo compiler entry does not resolve to installed Lustr')
    installed = {}
    for name, expected in files.items():
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
            raise ValueError('invalid installed file path')
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            raise ValueError('invalid installed file digest')
        actual = digest(toolchain / relative)
        if actual != expected:
            raise ValueError('installed component digest mismatch for ' + name)
        installed[name] = actual
    sdk_files = {'rustc': sdk / 'bin/rustc', 'cargo': sdk / 'bin/cargo',
                 'driver': sdk / 'lib' / pin['driver_file'], 'llvm': sdk / 'lib' / pin['llvm_file']}
    sdk_digests = {name: digest(file) for name, file in sdk_files.items()}
    if any(value != pin[name + '_sha256'] for name, value in sdk_digests.items()):
        raise ValueError('Rust SDK files differ from Lustr pin')
    if installed['bin/cargo'] != sdk_digests['cargo']:
        raise ValueError('installed Cargo differs from pinned SDK')
    version = run([sdk / 'bin/rustc', '-vV'])
    if version.returncode or ('commit-hash: ' + pin['source']) not in version.stdout.splitlines():
        raise ValueError('Rust SDK version disagrees with pin')
    return dict(source_commit=revision, source_tree=tree, rust_source=pin['source'],
                installed_sha256=installed, sdk_sha256=sdk_digests, rust_driver_installed=driver)


def source(value):
    return '''fn helper(x: u64) -> u64 { x ^ VALUE }
async fn compute() -> u64 { helper(std::future::ready(7u64).await) }
fn main() {
    use std::{future::Future, pin::pin, task::{Context, Poll, Waker}};
    let mut future = pin!(compute());
    let mut context = Context::from_waker(Waker::noop());
    let Poll::Ready(value) = future.as_mut().poll(&mut context) else { unreachable!() };
    println!("{value}");
}
'''.replace('VALUE', str(value))


def exercise(toolchain, output):
    with tempfile.TemporaryDirectory(prefix='bluefe-pairing-') as sockets:
        return _exercise(toolchain, output, Path(sockets))


def _exercise(toolchain, output, sockets):
    work = output / 'workload'
    (work / 'src').mkdir(parents=True)
    (work / 'Cargo.toml').write_text('[package]\nname="bluefe_pairing"\nversion="0.0.0"\nedition="2024"\n[workspace]\n')
    trace = output / 'entry.jsonl'
    work_trace = output / 'work.jsonl'
    environment = dict(os.environ)
    for key in list(environment):
        if key.startswith(('CARGO_PROFILE_', 'CARGO_TARGET_', 'CARGO_BUILD_', 'CARGO_ENCODED_', 'LUST_', 'LUSTR_')) or key in ('RUSTFLAGS', 'RUSTC_WRAPPER', 'RUSTC_WORKSPACE_WRAPPER', 'RUSTC_BOOTSTRAP', 'LD_LIBRARY_PATH'):
            del environment[key]
    environment.update(PATH=str(toolchain / 'bin') + os.pathsep + environment.get('PATH', ''),
                       RUSTC=str(toolchain / 'bin/rustc'), CARGO_INCREMENTAL='1',
                       CARGO_TARGET_DIR=str(output / 'target'), LUST_CACHE_DIR=str(output / 'cache'),
                       LUST_DAEMON_SOCKET=str(sockets / 'daemon.sock'), LUST_DAEMON_IDLE='10',
                       LUSTR_TRACE_PATH=str(trace), LUSTR_WORK_PATH=str(work_trace))
    # Cargo validates the manifest target even for lockfile generation.
    (work / 'src/main.rs').write_text(source(10))
    lock = run([toolchain / 'bin/cargo', 'generate-lockfile', '--offline'], cwd=work, env=environment)
    if lock.returncode:
        raise ValueError('pairing workload lock generation failed: ' + lock.stderr.strip())
    records = []
    stages = [('prime', 10), ('noop', 10), ('edit', 11), ('invalid', 'true'), ('repair', 12)]
    for operation in ('check', 'build'):
        for stage, value in stages:
            src = source(value)
            path = work / 'src/main.rs'
            if not path.exists() or path.read_text() != src:
                path.write_text(src)
            trace.write_text('')
            work_trace.write_text('')
            start = time.monotonic_ns()
            result = run([toolchain / 'bin/cargo', operation, '--frozen', '--message-format=json', '-j2'], cwd=work, env=environment)
            elapsed = time.monotonic_ns() - start
            events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
            artifacts = [event for event in events if event.get('reason') == 'compiler-artifact']
            built = [event['target']['name'] for event in artifacts if not event['fresh']]
            routes = [json.loads(line) for line in trace.read_text().splitlines()]
            work_events = [json.loads(line) for line in work_trace.read_text().splitlines()]
            record = dict(operation=operation, stage=stage, source_sha256=hashlib.sha256(src.encode()).hexdigest(),
                          elapsed_ns=elapsed, status=result.returncode, built=built,
                          entry=Counter(event['engine'] + '/' + event['entry'] for event in routes),
                          work=Counter(event.get('event', 'unknown') for event in work_events),
                          work_events=work_events)
            records.append(record)
            with (output / 'operations.jsonl').open('a') as stream:
                stream.write(json.dumps(record, sort_keys=True) + '\n')
            expected = 101 if stage == 'invalid' else 0
            if result.returncode != expected:
                (output / 'failure.stderr').write_text(result.stderr)
                (output / 'failure.stdout').write_text(result.stdout)
                raise ValueError('unexpected status for ' + operation + '/' + stage)
            if any(event.get('schema') != 'lustr-work-v1' for event in work_events):
                raise ValueError('unknown compiler work schema')
            if stage == 'invalid':
                messages = [event['message'] for event in events if event.get('reason') == 'compiler-message']
                if not any(message.get('level') == 'error' and 'bool' in message.get('message', '') for message in messages):
                    raise ValueError('invalid edit lacks expected type rejection')
                continue
            if built != ([] if stage == 'noop' else ['bluefe_pairing']):
                raise ValueError('unexpected rebuilt targets for ' + operation + '/' + stage)
            if stage == 'noop' and (routes or work_events):
                raise ValueError('fresh Cargo request unexpectedly entered the compiler')
            if stage != 'noop' and not work_events:
                raise ValueError('compiler did not report work for changed input')
            if operation == 'build':
                execution = run([output / 'target/debug/bluefe_pairing'])
                if execution.returncode or execution.stdout.strip() != str(7 ^ value):
                    raise ValueError('compiled output disagrees with expected result')
    # Work observations and dispatch records must agree. Silence or a
    # conflicting route cannot certify an independently compiled request.
    independent = all(
        not ({'rust-driver', 'driver-denied'} & record['work'].keys())
        and all(key.startswith(('lust/', 'lust-failed/')) for key in record['entry'])
        and (record['stage'] == 'noop' or bool(record['entry']))
        and (record['stage'] in ('noop', 'invalid') or record['work'].get('native'))
        for record in records
    )
    # Change the program and start with an empty target, cache and worker.
    # A previously built executable cannot satisfy this independent request.
    (work / 'src/main.rs').write_text(source(13))
    target = output / 'strict-target'
    strict_env = dict(environment, LUSTR_DENY_RUST_DRIVER='1', CARGO_TARGET_DIR=str(target),
                      LUST_CACHE_DIR=str(output / 'strict-cache'), LUST_DAEMON_SOCKET=str(sockets / 'strict.sock'))
    trace.write_text('')
    work_trace.write_text('')
    strict = run([toolchain / 'bin/cargo', 'build', '--frozen', '--message-format=json', '-j2'],
                 cwd=work, env=strict_env)
    facts = [json.loads(line) for line in work_trace.read_text().splitlines()]
    paths = [json.loads(line) for line in trace.read_text().splitlines()]
    (output / 'strict.json').write_text(json.dumps(dict(status=strict.returncode, work=facts, entries=paths),
                                                   indent=2, sort_keys=True) + '\n')
    if any(f.get('schema') != 'lustr-work-v1' or f.get('event') == 'rust-driver' for f in facts):
        raise ValueError('Rust driver entered or unknown evidence while explicitly forbidden')
    binary = target / 'debug/bluefe_pairing'
    if strict.returncode == 0:
        if not paths or any(p.get('engine') != 'lust' for p in paths) or not facts or any(
                f.get('event') != 'native' or f.get('crate') != 'bluefe_pairing' or f.get('role') != 'build'
                for f in facts):
            raise ValueError('strict build lacks independent work')
        execution = run([binary])
        if execution.returncode or execution.stdout.strip() != str(7 ^ 13):
            raise ValueError('strict runtime result differs')
    elif strict.returncode != 101 or binary.exists() or not any(f.get('event') == 'driver-denied' for f in facts):
        (output / 'failure.stderr').write_text(strict.stderr)
        (output / 'failure.stdout').write_text(strict.stdout)
        raise ValueError('strict build failed without a recorded refusal')
    return dict(compatibility=True, independent_mixed=independent and strict.returncode == 0,
                strict_mixed_build=strict.returncode == 0,
                full_rust_coverage=False, performance_qualified=False)


def projection(toolchain, sdk, output):
    """Check a lifetime projection with a strict compiler and a separate SDK reader."""
    with tempfile.TemporaryDirectory(prefix='bluefe-gat-') as tmp:
        work = Path(tmp)
        (work / 'schema/src').mkdir(parents=True)
        (work / 'src').mkdir()
        manifest = '[package]\nname="reader"\nversion="0.0.0"\nedition="2024"\n'
        (work / 'Cargo.toml').write_text(manifest + '[workspace]\n[dependencies]\napi={package="schema",path="schema"}\n')
        (work / 'schema/Cargo.toml').write_text(manifest.replace('"reader"', '"schema"'))
        provider = work / 'schema/src/lib.rs'
        source = """#![no_std]
pub struct Token;
pub trait View { type Ref<'a> where Self: 'a; }
impl View for Token { type Ref<'x> = &'x u32 where Self: 'x; }
"""
        provider.write_text(source)
        consumer = work / 'src/main.rs'
        consumer.write_text("""use api::{Token, View};
fn read(x: <Token as View>::Ref<'_>) -> u32 { *x }
fn main() { println!("{}", read(&23)); }
""")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('CARGO_', 'RUST', 'LUST_', 'LUSTR_', 'LD_LIBRARY_PATH'))}
        env.update(PATH=str(toolchain / 'bin') + os.pathsep + env['PATH'],
                   RUSTC=str(toolchain / 'bin/rustc'), CARGO_HOME=str(work / 'cargo'),
                   CARGO_TARGET_DIR=str(work / 'target'), CARGO_INCREMENTAL='1',
                   LUST_DAEMON_SOCKET=str(work / 'worker.sock'), LUST_DAEMON_IDLE='10',
                   LUST_CACHE_DIR=str(work / 'cache'), LUSTR_DENY_RUST_DRIVER='1',
                   LUSTR_WORK_PATH=str(work / 'work.jsonl'), LUSTR_TRACE_PATH=str(work / 'entry.jsonl'))
        cargo = toolchain / 'bin/cargo'
        if run([cargo, 'generate-lockfile', '--offline'], work, env).returncode:
            raise ValueError('cannot prepare projection workspace')
        for operation in ('check', 'build'):
            binary = work / 'target/debug/reader'
            for stage in ('prime', 'invalid', 'repair'):
                invalid = stage == 'invalid'
                provider.write_text(source.replace('u32', 'u64') if invalid else source)
                previous = digest(binary) if operation == 'build' and invalid else None
                for name in ('entry', 'work'):
                    (work / (name + '.jsonl')).write_text('')
                request = run([cargo, operation, '--frozen', '--message-format=json', '-j2'], work, env)
                messages = [json.loads(line) for line in request.stdout.splitlines() if line.startswith('{')]
                facts = [json.loads(line) for line in (work / 'work.jsonl').read_text().splitlines()]
                entries = [json.loads(line) for line in (work / 'entry.jsonl').read_text().splitlines()]
                artifacts = [Path(filename) for m in messages if m.get('reason') == 'compiler-artifact'
                             and m['target']['name'] == 'schema' and not m['fresh'] for filename in m['filenames']]
                record = dict(operation=operation, stage=stage, status=request.returncode, entries=entries,
                              work=facts, provider_sha256=digest(provider), consumer_sha256=digest(consumer))
                with (output / 'projection.jsonl').open('a') as stream:
                    print(json.dumps(record, sort_keys=True), file=stream)
                expected = ['lust', 'lust-failed' if invalid else 'lust']
                if (request.returncode != (101 if invalid else 0) or
                        [e.get('engine') for e in entries] != expected or
                        any(f.get('schema') != 'lustr-work-v1' or f.get('event') != 'native' for f in facts) or
                        [f.get('crate') for f in facts] != (['schema'] if invalid else ['schema', 'reader'])):
                    (output / 'failure.stderr').write_text(request.stderr)
                    (output / 'failure.stdout').write_text(request.stdout)
                    raise ValueError('independent projection work did not match ' + operation + '/' + stage)
                if invalid and not any(m.get('reason') == 'compiler-message' and
                                       (m['message'].get('code') or {}).get('code') == 'L0110' for m in messages):
                    raise ValueError('expected an associated type mismatch')
                if previous and previous != digest(binary):
                    raise ValueError('invalid projection overwrote the executable')
                # This reader is deliberately outside the candidate process, target directory and environment.
                oracle = [sdk / 'bin/rustc', '--edition=2024', consumer, '-o', work / 'independent']
                if operation == 'check':
                    oracle.append('--emit=metadata')
                for extension in (['.rmeta'] if operation == 'check' else ['.rmeta', '.rlib']):
                    artifact, = [p for p in artifacts if p.suffix == extension]
                    oracle.extend(['--extern', 'api=' + str(artifact)])
                reference = run(oracle, work, {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'})
                if reference.returncode != int(invalid) or (invalid and 'E0308' not in reference.stderr):
                    raise ValueError('independent metadata reader disagreed: ' + reference.stderr[-800:])
                if operation == 'build' and not invalid:
                    for program in (binary, work / 'independent'):
                        execution = run([program])
                        if execution.returncode or execution.stdout != '23\n':
                            raise ValueError('projection execution disagreed')
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--lustr-source', type=Path, required=True)
    parser.add_argument('--lustr-revision', required=True)
    parser.add_argument('--sdk', type=Path, required=True)
    parser.add_argument('--toolchain', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-independent', action='store_true')
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    result = dict(schema='bluefe-lustr-pairing-v1', compatibility=False,
                  independent_projection=False, independent_mixed=False, full_rust_coverage=False, performance_qualified=False)
    status = 1
    try:
        result.update(read_receipt(args.lustr_source.resolve(), args.toolchain.resolve(), args.sdk.resolve(), args.lustr_revision))
        result['bluefe_commit'] = git(Path(__file__).resolve().parents[1], 'rev-parse', 'HEAD')
        result['bluefe_dirty'] = bool(git(Path(__file__).resolve().parents[1], 'status', '--porcelain', '--untracked-files=all'))
        result['pairing_script_sha256'] = digest(Path(__file__).resolve())
        result['bluefe_rust_source'] = bluefe_revision(Path(__file__).resolve().parents[1] / 'upstream/rust.pin')
        result['independent_projection'] = projection(args.toolchain.resolve(), args.sdk.resolve(), args.output)
        result.update(exercise(args.toolchain.resolve(), args.output))
        status = int(args.require_independent and not result['independent_mixed'])
    except (ValueError, OSError, KeyError, json.JSONDecodeError, subprocess.TimeoutExpired) as error:
        result['error'] = str(error)
    (args.output / 'pairing.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print(json.dumps(result, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
