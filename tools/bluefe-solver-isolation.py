import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tomllib

SPEC = importlib.util.spec_from_file_location('pairing', Path(__file__).with_name('bluefe-lustr-pairing.py'))
PAIR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PAIR)
EXPECTED = {'rustc_abi', 'rustc_ast_ir', 'rustc_hashes', 'rustc_index', 'rustc_index_macros',
            'rustc_next_trait_solver', 'rustc_type_ir', 'rustc_type_ir_macros'}


def graph(data):
    packages = {p['id']: p for p in data['packages']}
    result = []
    for node in data['resolve']['nodes']:
        p = packages[node['id']]
        result.append(dict(name=p['name'], version=p['version'], features=node['features'],
                           dependencies=sorted(packages[key]['name'] for key in node['dependencies'])))
    actual = {p['name'] for p in result if p['name'].startswith('rustc_')}
    if actual != EXPECTED:
        raise ValueError('solver compiler dependency closure changed')
    if any('nightly' in p['features'] for p in result):
        raise ValueError('solver nightly features unexpectedly enabled')
    return sorted(result, key=lambda p: p['name'])


def verify_snapshot(closure, revision, tree, lock_digest):
    evidence = Path(__file__).resolve().parents[1] / 'docs/bluefe/measurements/2026-12-26-solver-isolation'
    identity = json.loads((evidence / 'isolation.json').read_text())
    if (revision, tree, lock_digest) != (identity['rust_source'], identity['donor_compiler_tree'], identity['lock_sha256']):
        raise ValueError('solver source, compiler tree or package lock changed')
    if closure != json.loads((evidence / 'graph.json').read_text()):
        raise ValueError('resolved edges, versions or features changed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--lustr-source', required=True, type=Path)
    parser.add_argument('--git-source', required=True, type=Path)
    parser.add_argument('--sdk', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    result = dict(schema='bluefe-solver-isolation-v1', dependency_isolation=False,
                  lustr_integration=False, semantic_qualification=False)
    try:
        pin = tomllib.loads((args.lustr_source / 'upstream/bluefe-core.pin').read_text())
        sdk = args.sdk.resolve()
        if PAIR.digest(sdk / 'bin/rustc') != pin['rustc_sha256'] or PAIR.digest(sdk / 'bin/cargo') != pin['cargo_sha256']:
            raise ValueError('solver SDK differs from Lustr pin')
        revision = pin['source']
        if PAIR.git(args.git_source, 'rev-parse', revision + '^{commit}') != revision:
            raise ValueError('solver donor revision unavailable')
        donor = out / 'donor'
        donor.mkdir()
        archive = subprocess.Popen(['git', '-C', str(args.git_source), 'archive', revision,
                                    '--', 'compiler', 'COPYRIGHT', 'LICENSE-APACHE', 'LICENSE-MIT'], stdout=subprocess.PIPE)
        extract = subprocess.run(['tar', '-xf', '-', '-C', donor], stdin=archive.stdout, timeout=120)
        archive.stdout.close()
        if archive.wait(timeout=120) or extract.returncode:
            raise ValueError('pinned solver archive failed')
        work = out / 'harness'
        (work / 'src').mkdir(parents=True)
        (work / 'src/lib.rs').write_text('pub use rustc_next_trait_solver;\n')
        package = json.dumps(str(donor / 'compiler/rustc_next_trait_solver'))
        (work / 'Cargo.toml').write_text('[package]\nname="solver-dependency-audit"\nversion="0.0.0"\nedition="2024"\n[workspace]\n[dependencies]\nrustc_next_trait_solver={path=' + package + ',default-features=false}\n')
        shutil.copyfile(Path(__file__).with_name('solver-isolation') / 'Cargo.lock', work / 'Cargo.lock')
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(('CARGO_PROFILE_', 'CARGO_TARGET_', 'CARGO_BUILD_', 'CARGO_ENCODED_')) or key in ('RUSTFLAGS','RUSTC_WRAPPER','RUSTC_WORKSPACE_WRAPPER','RUSTC_BOOTSTRAP','LD_LIBRARY_PATH'):
                del env[key]
        env.update(PATH=str(sdk / 'bin') + os.pathsep + env.get('PATH', ''), RUSTC=str(sdk / 'bin/rustc'), CARGO_TARGET_DIR=str(out / 'target'))
        flags = ['--offline'] if args.offline else []
        check = PAIR.run([sdk / 'bin/cargo', 'check', '--locked', '-j2', *flags], cwd=work, env=env)
        (out / 'check.stdout').write_text(check.stdout)
        (out / 'check.stderr').write_text(check.stderr)
        if check.returncode:
            raise ValueError('solver harness failed to build')
        meta = PAIR.run([sdk / 'bin/cargo', 'metadata', '--frozen', '--format-version=1', '--filter-platform=x86_64-unknown-linux-gnu'], cwd=work, env=env)
        if meta.returncode:
            raise ValueError('solver metadata failed')
        closure = graph(json.loads(meta.stdout))
        (out / 'graph.json').write_text(json.dumps(closure, indent=2) + '\n')
        tree = PAIR.git(args.git_source, 'rev-parse', revision + ':compiler')
        verify_snapshot(closure, revision, tree, PAIR.digest(work / 'Cargo.lock'))
        result.update(dependency_isolation=True, rust_source=revision,
                      donor_compiler_tree=tree,
                      compiler_packages=len(EXPECTED), external_packages=len(closure)-len(EXPECTED)-1,
                      rustc_sha256=pin['rustc_sha256'], cargo_sha256=pin['cargo_sha256'],
                      lock_sha256=PAIR.digest(work / 'Cargo.lock'))
    except (ValueError, OSError, KeyError, subprocess.TimeoutExpired) as error:
        result['error'] = str(error)
    (out / 'isolation.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, sort_keys=True))
    return int(not result['dependency_isolation'])


if __name__ == '__main__':
    raise SystemExit(main())
