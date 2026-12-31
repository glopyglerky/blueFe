import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import time
import tempfile
import tomllib


def run(argv, cwd=None, env=None):
    return subprocess.run(
        list(map(str, argv)),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def git(root, *args):
    result = run(["git", "-C", root, "--no-replace-objects", *args])
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout.strip()


def bluefe_revision(path):
    # Rust source paths are literal keys in the upstream guard's pin format.
    fields = [
        line
        for line in path.read_text().splitlines()
        if line.partition("=")[0].strip() == "revision"
    ]
    if len(fields) != 1:
        raise ValueError("missing or ambiguous blueFe revision")
    value = tomllib.loads(fields[0])["revision"]
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("invalid blueFe revision")
    return value


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


HOST_COMPILER = "libexec/lustr-host-proc-macro/bin/lustr-rustc-host-proc-macro"
REQUIRED_COMPONENTS = {
    "bin/lustr",
    "bin/lust",
    "bin/lust-core",
    "bin/cargo",
    "lib/liblustr_native_core.so",
    HOST_COMPILER,
}


ROOT = Path(__file__).resolve().parents[1]
SOLVER = ROOT / "docs/bluefe/measurements/2026-12-26-solver-isolation"
METADATA = Path("docs/compiler-set/evidence/metadata-sdk-receipt-20261120")
PROTECTED = (
    "compiler",
    "library",
    "src/bootstrap",
    "src/tools/bump-stage0",
    "src/stage0",
)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def read_json(path):
    return parse_json(path.read_text())


def parse_json(text):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate JSON field")
        return data

    data = json.loads(text, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def bluefe_source(runner):
    pin = ROOT / "upstream/rust.pin"
    revision = bluefe_revision(pin)
    scopes = {}
    for line in pin.read_text().splitlines():
        key, _, value = line.partition("=")
        key = key.strip()
        if key in scopes:
            raise ValueError("ambiguous protected Rust pin")
        scopes[key] = tomllib.loads("value = " + value)["value"]
    if (
        scopes.pop("repository", None) != "https://github.com/rust-lang/rust"
        or any(not re.fullmatch("[0-9a-f]{40}", v) for v in scopes.values())
        or set(scopes) != {*PROTECTED, "revision", "root_tree"}
    ):
        raise ValueError("invalid protected Rust pin")
    actual = git(
        ROOT, "rev-parse", *("HEAD:" + name for name in PROTECTED)
    ).splitlines()
    if actual != [scopes[name] for name in PROTECTED] or git(
        ROOT,
        "-c",
        "core.filemode=true",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=none",
        "--",
        *PROTECTED,
        "upstream/rust.pin",
        "upstream/metadata-sdk.pin",
        "tools/solver-isolation",
        str(SOLVER.relative_to(ROOT)),
    ):
        raise ValueError("protected source or provenance pin differs from blueFe HEAD")
    return dict(
        bluefe_commit=git(ROOT, "rev-parse", "HEAD"),
        bluefe_tree=git(ROOT, "rev-parse", "HEAD^{tree}"),
        bluefe_dirty=bool(git(ROOT, "status", "--porcelain", "--untracked-files=all")),
        bluefe_rust_source=revision,
        bluefe_rust_pin_sha256=digest(pin),
        bluefe_protected={k: scopes[k] for k in PROTECTED},
        bluefe_upstream_tree=scopes["root_tree"],
        pairing_script_sha256=digest(Path(__file__)),
        runner_sha256=digest(Path(runner)),
    )


def solver_snapshot(revision, rustc, cargo):
    snapshot = read_json(SOLVER / "isolation.json")
    lock = digest(ROOT / "tools/solver-isolation/Cargo.lock")
    if (
        snapshot["schema"] != "bluefe-solver-isolation-v1"
        or snapshot["dependency_isolation"] is not True
        or (revision, rustc, cargo, lock)
        != tuple(
            snapshot[k]
            for k in ("rust_source", "rustc_sha256", "cargo_sha256", "lock_sha256")
        )
    ):
        raise ValueError(
            "solver donor, SDK or lock differs from the reviewed isolation snapshot"
        )
    return dict(
        rust_source=revision,
        donor_compiler_tree=snapshot["donor_compiler_tree"],
        lock_sha256=lock,
        graph_sha256=digest(SOLVER / "graph.json"),
        isolation_sha256=digest(SOLVER / "isolation.json"),
    )


def check_sdk_version(sdk, revision, metadata=None):
    version = run(
        [sdk / "bin/rustc", "-vV"], env=cargo_environment(sdk, sdk, native=False)
    )
    lines = version.stdout.splitlines()

    def field(name):
        return [
            line.partition(":")[2].strip()
            for line in lines
            if line.startswith(name + ":")
        ]

    if (
        version.returncode
        or field("commit-hash") != [revision]
        or metadata
        and (
            lines[0] != "rustc " + metadata["cfg_version"]
            or field("host") != [metadata["target"]]
        )
    ):
        raise ValueError("Rust SDK version disagrees with pin")


def stage_artifacts(root, records, cache):
    """Fill a private, disposable SDK cache with just missing pinned artifacts."""
    cache = Path(cache)
    if not cache.is_absolute() or cache.is_symlink() or not cache.is_dir():
        raise ValueError("expected an existing absolute SDK cache directory")
    staged = 0
    for item in records:
        pin = item["sha256"]
        if not re.fullmatch("[0-9a-f]{64}", pin):
            raise ValueError("invalid SDK digest")
        target = cache / pin

        def verify(target=target, size=item["size"], pin=pin):
            if (
                target.is_symlink()
                or not target.is_file()
                or target.stat().st_size != size
                or digest(target) != pin
            ):
                raise ValueError("invalid cached SDK dependency")

        if target.exists() or target.is_symlink():
            verify()
            continue
        source = (root / item["path"]).resolve(strict=True)
        if not source.is_relative_to(root.resolve()) or not source.is_file():
            raise ValueError("SDK artifact outside root")
        # Never expose a partial file to another compiler or overwrite a
        # concurrent producer. The cache never supplies mode or identity.
        with tempfile.TemporaryDirectory(dir=cache) as work:
            temp = Path(work) / "partial"
            with source.open("rb") as stream, temp.open("xb") as out:
                remaining = item["size"]
                while remaining > 0:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError("short SDK artifact")
                    out.write(block)
                    remaining -= len(block)
                if stream.read(1):
                    raise ValueError("oversized SDK artifact")
            if digest(temp) != pin:
                raise ValueError("SDK artifact digest mismatch")
            temp.chmod(0o400)
            try:
                os.link(temp, target)
                staged += item["size"]
            except FileExistsError:
                verify()
    return staged


def checked_files(root, files):
    observed = {}
    for item in files:
        name = item["path"]
        path = root / name
        if (
            name in observed
            or path.stat().st_size != item["size"]
            or digest(path) != item["sha256"]
        ):
            raise ValueError("metadata dependency mismatch for " + name)
        observed[name] = item["sha256"]
    return observed


def metadata_identity(revision, *, source=None, sdk=None, toolchain=None):
    pin = tomllib.loads((ROOT / "upstream/metadata-sdk.pin").read_text())
    if pin["rust_revision"] != revision:
        raise ValueError("wrong Rust revision for the metadata SDK")
    files = {
        "sdk-receipt.json": METADATA / "receipt.json",
        "standard-sdk-receipt.json": METADATA / "standard-receipt.json",
        "artifact-tools.json": Path("upstream/metadata-artifact-tools.json"),
    }
    if (
        source
        and digest(source / "upstream/bluefe-core.pin") != pin["source_pin_sha256"]
    ):
        raise ValueError("Lustr source pin differs from metadata SDK")
    receipts = {}
    for name, path in files.items():
        if source and digest(source / path) != pin["receipts"][name]:
            raise ValueError("Lustr metadata receipt differs from blueFe pin")
        if toolchain:
            path = toolchain / "lib/lustr-metadata" / name
            if digest(path) != pin["receipts"][name]:
                raise ValueError("installed metadata receipt differs from blueFe pin")
        else:
            path = source / path
        row = json.loads(path.read_text())
        fields = ["rust_revision", "target"]
        if name != "artifact-tools.json":
            fields.extend(["metadata_version", "cfg_version"])
        if any(row[field] != pin[field] for field in fields):
            raise ValueError("mismatched metadata version, target or SDK")
        receipts[name] = row
    core = receipts["sdk-receipt.json"]
    standard = receipts["standard-sdk-receipt.json"]
    tools = receipts["artifact-tools.json"]
    if (
        core["source_pin_sha256"] != pin["source_pin_sha256"]
        or core["original_source_contract"]["revision"] != revision
    ):
        raise ValueError("metadata source does not match the selected Rust revision")

    def artifacts(receipt):
        return [
            dep[key]
            for dep in receipt["dependencies"]
            for key in ("artifact", "link_artifact")
        ]

    shared = tools["tools"] + tools["allowed_sdk_libraries"]
    expected = artifacts(core) + shared
    solver = read_json(SOLVER / "isolation.json")
    rustc = core["sdk_tools"]["rustc"]["sha256"]
    cargo = solver["cargo_sha256"]
    snapshot = solver_snapshot(revision, rustc, cargo)
    pin["sdk_sha256"] = {
        key: value["sha256"] for key, value in core["sdk_tools"].items()
    }
    pin["sdk_sha256"]["cargo"] = cargo
    pin["sdk_checked"] = sdk is not None
    pin["source_checked"] = source is not None
    if sdk:
        if digest(sdk / "bin/cargo") != cargo:
            raise ValueError("Cargo differs from the reviewed SDK")
        checked_files(
            sdk, list(core["sdk_tools"].values()) + tools["tools"] + artifacts(standard)
        )
        check_sdk_version(sdk, revision, pin)
        cache = os.environ.get("LUSTR_METADATA_CACHE")
        if cache:
            stage_artifacts(sdk, expected + artifacts(standard), cache)
    if toolchain:
        if digest(toolchain / "bin/cargo") != cargo:
            raise ValueError("installed Cargo differs from the reviewed SDK")
        closure = toolchain / "lib/lustr-metadata/installed-closure.json"
        installed = read_json(closure)
        if (
            installed["schema"] != "lustr-metadata-installed-closure-v1"
            or installed["files"] != expected
            or digest(closure) != pin["installed_closure_sha256"]
        ):
            raise ValueError("unexpected installed metadata dependency closure")
        pin["installed_dependencies"] = checked_files(toolchain, expected)
    return dict(metadata_sdk=pin, solver_snapshot=snapshot)


def runtime_identity(toolchain, components, metadata):
    library = toolchain / "lib"
    if (library / "lustr-native.id").read_text().strip() != components[
        "lib/liblustr_native_core.so"
    ]:
        raise ValueError("native library selection differs from installed bytes")
    expected = [
        "lustr-native-selection-toolchain-v2",
        "source=" + metadata["rust_revision"],
        "host=" + metadata["target"],
        components["bin/cargo"] + "  bin/cargo",
        components["bin/lustr"] + "  bin/lustr",
        components["bin/lustr"] + "  bin/rustc",
    ]
    if (library / "lustr-selection-tools.txt").read_text().splitlines() != expected:
        raise ValueError("stale compiler selection manifest")
    identities = {
        name: digest(library / name)
        for name in (
            "lustr-native.id",
            "lustr-selection-tools.txt",
            "liblustr_test_runtime.a",
        )
    }
    runtime = library / "lustr-cargo-runtime"
    objects = set(runtime.glob("*.o"))
    if not objects or set(runtime.iterdir()) != objects | {
        obj.with_suffix(".receipt") for obj in objects
    }:
        raise ValueError("incomplete Cargo runtime object inventory")
    for obj in objects:
        receipt = obj.with_suffix(".receipt")
        hashes = receipt.read_text().splitlines()
        if (
            len(hashes) != 2
            or hashes[0] != digest(obj)
            or not re.fullmatch("[0-9a-f]{64}", hashes[1])
        ):
            raise ValueError("Cargo runtime receipt differs from installed object")
        identities[str(obj.relative_to(library))] = hashes[0]
        identities[str(receipt.relative_to(library))] = digest(receipt)
    search = str(toolchain / "bin") + os.pathsep + os.environ["PATH"]
    for name in ("cc", "c++", "clang", "clang++", "ld", "ld.lld", "ar"):
        path = shutil.which(name, path=search)
        if path:
            identities["host/" + name] = digest(Path(path))
    for name in ("lust/library", "tcc", "lust/tcc"):
        directory = (library / name).resolve(strict=True)
        contents = {
            str(p.relative_to(directory)): digest(p)
            for p in directory.rglob("*")
            if p.is_file()
        }
        if not contents:
            raise ValueError("empty compiler runtime inventory")
        identities[name] = fingerprint(contents)
    return identities


def lustr_tree(source, revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("lustr revision must be a complete commit ID")
    if git(source, "rev-parse", "HEAD") != revision:
        raise ValueError("Lustr checkout does not match requested revision")
    if git(source, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Lustr checkout contains uncommitted files")
    return git(source, "rev-parse", "HEAD^{tree}")


def read_receipt(source, toolchain, sdk, revision, *, runner=None):
    tree = lustr_tree(source, revision)
    pin = tomllib.loads((source / "upstream/bluefe-core.pin").read_text())
    receipt = read_json(toolchain / "lib/lustr-build.json")
    if (
        receipt.get("schema"),
        receipt.get("source_commit"),
        receipt.get("source_tree"),
        receipt.get("rust_source"),
    ) != ("lustr-build-v1", revision, tree, pin["source"]):
        raise ValueError("installed build receipt does not match source and Rust SDK")
    files = receipt.get("sha256")
    # Existing v1 receipts always require the host component. Only an
    # explicitly driver-free installation may omit it. Reject disagreement
    # with the dispatch path even if the extra file was left out of the hash list.
    driver = receipt.get("rust_driver", True)
    if not isinstance(driver, bool):
        raise ValueError("installed driver mode is not a boolean")
    required = REQUIRED_COMPONENTS if driver else REQUIRED_COMPONENTS - {HOST_COMPILER}
    if not isinstance(files, dict) or not required.issubset(files):
        raise ValueError("installed build receipt lacks required compiler files")
    if not driver and (
        HOST_COMPILER in files
        or os.path.lexists(toolchain / HOST_COMPILER)
        or os.path.lexists(toolchain / "lib" / pin["driver_file"])
        or any((toolchain / "lib").glob("librustc_driver*.so"))
    ):
        raise ValueError("native-only installation includes a Rust driver component")
    if not (toolchain / "bin/rustc").samefile(toolchain / "bin/lustr"):
        raise ValueError("Cargo compiler entry does not resolve to installed Lustr")
    installed = {}
    for name, expected in files.items():
        relative = Path(name)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or relative.as_posix() != name
        ):
            raise ValueError("invalid installed file path")
        if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
            raise ValueError("invalid installed file digest")
        actual = digest(toolchain / relative)
        if actual != expected:
            raise ValueError("installed component digest mismatch for " + name)
        installed[name] = actual
    sdk_files = {
        "rustc": sdk / "bin/rustc",
        "cargo": sdk / "bin/cargo",
        "driver": sdk / "lib" / pin["driver_file"],
        "llvm": sdk / "lib" / pin["llvm_file"],
    }
    sdk_digests = {name: digest(file) for name, file in sdk_files.items()}
    if any(value != pin[name + "_sha256"] for name, value in sdk_digests.items()):
        raise ValueError("Rust SDK files differ from Lustr pin")
    if installed["bin/cargo"] != sdk_digests["cargo"]:
        raise ValueError("installed Cargo differs from pinned SDK")
    identity = dict(
        source_commit=revision,
        source_tree=tree,
        rust_source=pin["source"],
        installed_sha256=installed,
        sdk_sha256=sdk_digests,
        rust_driver_installed=driver,
        build_receipt_sha256=digest(toolchain / "lib/lustr-build.json"),
    )
    if runner:
        identity.update(bluefe_source(runner))
        identity.update(
            metadata_identity(
                pin["source"], source=source, sdk=sdk, toolchain=toolchain
            )
        )
        identity["runtime_sha256"] = runtime_identity(
            toolchain, installed, identity["metadata_sdk"]
        )
    else:
        check_sdk_version(sdk, pin["source"])
    return identity


def source(value):
    return """fn helper(x: u64) -> u64 { x ^ VALUE }
async fn compute() -> u64 { helper(std::future::ready(7u64).await) }
fn main() {
    use std::{future::Future, pin::pin, task::{Context, Poll, Waker}};
    let mut future = pin!(compute());
    let mut context = Context::from_waker(Waker::noop());
    let Poll::Ready(value) = future.as_mut().poll(&mut context) else { unreachable!() };
    println!("{value}");
}
""".replace("VALUE", str(value))


def cargo_environment(toolchain, root, *, native=True):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CARGO_", "RUST", "LUST_", "LUSTR_", "LD_LIBRARY_PATH"))
    }
    env.update(
        PATH=str(toolchain / "bin") + os.pathsep + env["PATH"],
        RUSTC=str(toolchain / "bin/rustc"),
        CARGO_HOME=str(root / "cargo"),
        CARGO_TARGET_DIR=str(root / "target"),
        CARGO_INCREMENTAL="1",
    )
    if native:
        env.update(
            LUST_DAEMON_SOCKET=str(root / "worker.sock"),
            LUST_DAEMON_IDLE="10",
            LUST_CACHE_DIR=str(root / "cache"),
            LUSTR_DENY_RUST_DRIVER="1",
            LUSTR_WORK_PATH=str(root / "work.jsonl"),
            LUSTR_TRACE_PATH=str(root / "entry.jsonl"),
        )
    else:
        env["LD_LIBRARY_PATH"] = str(toolchain / "lib")
    return env


def library_inputs(messages):
    libraries = []
    for message in messages:
        if message.get("reason") != "compiler-artifact" or message["target"].get(
            "kind"
        ) not in (["lib"], ["rlib"]):
            continue
        files = [Path(f) for f in message["filenames"]]
        if not files:
            raise ValueError("missing Cargo library output")
        libraries.append(
            dict(
                crate=message["target"]["name"],
                manifest_sha256=digest(Path(message["manifest_path"])),
                root_sha256=digest(Path(message["target"]["src_path"])),
                features=sorted(message["features"]),
                profile_sha256=fingerprint(message["profile"]),
                outputs=sorted((p.suffix, digest(p)) for p in files),
            )
        )
    return libraries


def cargo_request(cargo, args, work, env, *, jobs=2):
    trace = Path(env.get("LUSTR_TRACE_PATH", work / "entry.jsonl"))
    work_trace = Path(env.get("LUSTR_WORK_PATH", work / "work.jsonl"))
    trace.write_text("")
    work_trace.write_text("")
    start = time.monotonic_ns()
    request = run(
        [
            cargo,
            *args,
            "--frozen",
            "--message-format=json",
            f"-j{jobs}",
            *(["--", "--nocapture"] if args[0] == "test" else []),
        ],
        cwd=work,
        env=env,
    )
    elapsed = time.monotonic_ns() - start
    messages = [
        json.loads(line) for line in request.stdout.splitlines() if line.startswith("{")
    ]
    errors = [
        m["message"]
        for m in messages
        if m.get("reason") == "compiler-message"
        and m["message"].get("level") == "error"
    ]
    record = dict(
        status=request.returncode,
        elapsed_ns=elapsed,
        libraries=library_inputs(messages),
        built=[
            m["target"]["name"]
            for m in messages
            if m.get("reason") == "compiler-artifact" and not m["fresh"]
        ],
        error_codes=[(e.get("code") or {}).get("code") for e in errors],
        entries=[json.loads(line) for line in trace.read_text().splitlines()],
        work=[json.loads(line) for line in work_trace.read_text().splitlines()],
    )
    return request, messages, record


def native_work(record, crates, role, invalid):
    engines = ["lust"] * len(crates) + (["lust-failed"] if invalid else [])
    return (
        [e.get("engine") for e in record["entries"]] == engines
        and all(
            e.get("entry") in ("daemon", "native-library", "upstream-process")
            for e in record["entries"]
        )
        and [f.get("crate") for f in record["work"]] == crates
        and all(
            f.get("schema") == "lustr-work-v1"
            and f.get("event") == "native"
            and f.get("role") == role
            for f in record["work"]
        )
    )


def exercise(toolchain, output, *, native_only=False):
    with tempfile.TemporaryDirectory(prefix="bluefe-pairing-") as sockets:
        return _exercise(toolchain, output, Path(sockets), native_only)


def _exercise(toolchain, output, sockets, native_only):
    work = output / "workload"
    (work / "src").mkdir(parents=True)
    (work / "Cargo.toml").write_text(
        '[package]\nname="bluefe_pairing"\nversion="0.0.0"\nedition="2024"\n[workspace]\n'
    )
    environment = cargo_environment(toolchain, output)
    environment["LUST_DAEMON_SOCKET"] = str(sockets / "daemon.sock")
    if not native_only:
        del environment["LUSTR_DENY_RUST_DRIVER"]
    # Cargo validates the manifest target even for lockfile generation.
    (work / "src/main.rs").write_text(source(10))
    lock = run(
        [toolchain / "bin/cargo", "generate-lockfile", "--offline"],
        cwd=work,
        env=environment,
    )
    if lock.returncode:
        raise ValueError(
            "pairing workload lock generation failed: " + lock.stderr.strip()
        )
    records = []
    stages = [
        ("prime", 10),
        ("noop", 10),
        ("edit", 11),
        ("invalid", "true"),
        ("repair", 12),
    ]
    for operation in ("check", "build"):
        for stage, value in stages:
            src = source(value)
            path = work / "src/main.rs"
            if not path.exists() or path.read_text() != src:
                path.write_text(src)
            result, events, record = cargo_request(
                toolchain / "bin/cargo", [operation], work, environment
            )
            routes = record["entries"]
            work_events = record["work"]
            crates = [] if stage == "noop" or result.returncode else ["bluefe_pairing"]
            observed = native_work(record, crates, operation, result.returncode == 101)
            record.update(
                operation=operation,
                stage=stage,
                source_sha256=hashlib.sha256(src.encode()).hexdigest(),
                entry=Counter(
                    event["engine"] + "/" + event["entry"] for event in routes
                ),
                work=Counter(event.get("event", "unknown") for event in work_events),
                work_events=work_events,
            )
            records.append(record)
            with (output / "operations.jsonl").open("a") as stream:
                stream.write(json.dumps(record, sort_keys=True) + "\n")
            expected = 101 if stage == "invalid" else 0
            if result.returncode != expected:
                prefix = "async" if native_only else "failure"
                (output / (prefix + ".stderr")).write_text(result.stderr)
                (output / (prefix + ".stdout")).write_text(result.stdout)
                if (
                    native_only
                    and operation == "check"
                    and stage == "prime"
                    and result.returncode == 101
                    and observed
                    and set(record["error_codes"]) == {"L0405"}
                    and not any(e.get("reason") == "compiler-artifact" for e in events)
                    and not (output / "target/debug/bluefe_pairing").exists()
                ):
                    return dict(
                        async_status="unsupported",
                        async_error="check/prime: L0405",
                        compatibility=False,
                        independent_mixed=False,
                        strict_mixed_build=False,
                    )
                raise ValueError("unexpected status for " + operation + "/" + stage)
            if native_only and not observed:
                raise ValueError(
                    "independent async work did not match " + operation + "/" + stage
                )
            if any(event.get("schema") != "lustr-work-v1" for event in work_events):
                raise ValueError("unknown compiler work schema")
            if stage == "invalid":
                if not any(
                    e.get("reason") == "compiler-message"
                    and e["message"].get("level") == "error"
                    and "bool" in e["message"].get("message", "")
                    for e in events
                ):
                    raise ValueError("invalid edit lacks expected type rejection")
                continue
            if record["built"] != crates:
                raise ValueError(
                    "unexpected rebuilt targets for " + operation + "/" + stage
                )
            if stage == "noop" and (routes or work_events):
                raise ValueError(
                    "fresh Cargo request unexpectedly entered the compiler"
                )
            if stage != "noop" and not work_events:
                raise ValueError("compiler did not report work for changed input")
            if operation == "build":
                execution = run([output / "target/debug/bluefe_pairing"])
                if execution.returncode or execution.stdout.strip() != str(7 ^ value):
                    raise ValueError("compiled output disagrees with expected result")
    # Work observations and dispatch records must agree. Silence or a
    # conflicting route cannot certify an independently compiled request.
    independent = all(
        not ({"rust-driver", "driver-denied"} & record["work"].keys())
        and all(key.startswith(("lust/", "lust-failed/")) for key in record["entry"])
        and (record["stage"] == "noop" or bool(record["entry"]))
        and (record["stage"] in ("noop", "invalid") or record["work"].get("native"))
        for record in records
    )
    # Change the program and start with an empty target, cache and worker.
    # A previously built executable cannot satisfy this independent request.
    (work / "src/main.rs").write_text(source(13))
    target = output / "strict-target"
    strict_env = dict(
        environment,
        LUSTR_DENY_RUST_DRIVER="1",
        CARGO_TARGET_DIR=str(target),
        LUST_CACHE_DIR=str(output / "strict-cache"),
        LUST_DAEMON_SOCKET=str(sockets / "strict.sock"),
    )
    strict, _, record = cargo_request(
        toolchain / "bin/cargo", ["build"], work, strict_env
    )
    facts = record["work"]
    (output / "strict.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n"
    )
    if any(
        f.get("schema") != "lustr-work-v1" or f.get("event") == "rust-driver"
        for f in facts
    ):
        raise ValueError(
            "Rust driver entered or unknown evidence while explicitly forbidden"
        )
    binary = target / "debug/bluefe_pairing"
    if strict.returncode == 0:
        if not native_work(record, ["bluefe_pairing"], "build", False):
            raise ValueError("strict build lacks independent work")
        execution = run([binary])
        if execution.returncode or execution.stdout.strip() != str(7 ^ 13):
            raise ValueError("strict runtime result differs")
    elif (
        native_only
        or strict.returncode != 101
        or binary.exists()
        or not any(f.get("event") == "driver-denied" for f in facts)
    ):
        prefix = "async" if native_only else "failure"
        (output / (prefix + ".stderr")).write_text(strict.stderr)
        (output / (prefix + ".stdout")).write_text(strict.stdout)
        raise ValueError("unexpected strict async build failure")
    mixed = independent and strict.returncode == 0
    return dict(
        async_status="passed" if mixed else "compatibility_only",
        compatibility=True,
        independent_mixed=mixed,
        strict_mixed_build=strict.returncode == 0,
        full_rust_coverage=False,
        performance_qualified=False,
    )


def projection(toolchain, sdk, output):
    """Check a lifetime projection with a strict compiler and a separate SDK reader."""
    with tempfile.TemporaryDirectory(prefix="bluefe-gat-") as tmp:
        work = Path(tmp)
        (work / "schema/src").mkdir(parents=True)
        (work / "src").mkdir()
        manifest = '[package]\nname="reader"\nversion="0.0.0"\nedition="2024"\n'
        (work / "Cargo.toml").write_text(
            manifest
            + '[workspace]\n[dependencies]\napi={package="schema",path="schema"}\n'
        )
        (work / "schema/Cargo.toml").write_text(
            manifest.replace('"reader"', '"schema"')
        )
        provider = work / "schema/src/lib.rs"
        source = """#![no_std]
pub struct Token;
pub trait View { type Ref<'a> where Self: 'a; }
impl View for Token { type Ref<'x> = &'x u32 where Self: 'x; }
"""
        provider.write_text(source)
        consumer = work / "src/main.rs"
        consumer.write_text("""use api::{Token, View};
fn read(x: <Token as View>::Ref<'_>) -> u32 { *x }
fn main() { println!("{}", read(&23)); }
""")
        env = cargo_environment(toolchain, work)
        cargo = toolchain / "bin/cargo"
        if run([cargo, "generate-lockfile", "--offline"], work, env).returncode:
            raise ValueError("cannot prepare projection workspace")
        for operation in ("check", "build"):
            binary = work / "target/debug/reader"
            for stage in ("prime", "invalid", "repair"):
                invalid = stage == "invalid"
                provider.write_text(source.replace("u32", "u64") if invalid else source)
                previous = digest(binary) if operation == "build" and invalid else None
                request, messages, record = cargo_request(cargo, [operation], work, env)
                artifacts = [
                    Path(filename)
                    for m in messages
                    if m.get("reason") == "compiler-artifact"
                    and m["target"]["name"] == "schema"
                    and not m["fresh"]
                    for filename in m["filenames"]
                ]
                record.update(
                    operation=operation,
                    stage=stage,
                    provider_sha256=digest(provider),
                    consumer_sha256=digest(consumer),
                )
                with (output / "projection.jsonl").open("a") as stream:
                    print(json.dumps(record, sort_keys=True), file=stream)
                expected = ["schema"] if invalid else ["schema", "reader"]
                if (
                    request.returncode != (101 if invalid else 0)
                    or record["built"] != expected
                    or not native_work(record, expected, operation, invalid)
                ):
                    (output / "failure.stderr").write_text(request.stderr)
                    (output / "failure.stdout").write_text(request.stdout)
                    raise ValueError(
                        "independent projection work did not match "
                        + operation
                        + "/"
                        + stage
                    )
                if invalid and "L0110" not in record["error_codes"]:
                    raise ValueError("expected an associated type mismatch")
                if previous and previous != digest(binary):
                    raise ValueError("invalid projection overwrote the executable")
                # This reader is deliberately outside the candidate process, target directory and environment.
                oracle = [
                    sdk / "bin/rustc",
                    "--edition=2024",
                    consumer,
                    "-o",
                    work / "independent",
                ]
                if operation == "check":
                    oracle.append("--emit=metadata")
                for extension in (
                    [".rmeta"] if operation == "check" else [".rmeta", ".rlib"]
                ):
                    (artifact,) = [p for p in artifacts if p.suffix == extension]
                    oracle.extend(["--extern", "api=" + str(artifact)])
                reference = run(
                    oracle, work, cargo_environment(sdk, work / "sdk", native=False)
                )
                if reference.returncode != int(invalid) or (
                    invalid and "E0308" not in reference.stderr
                ):
                    raise ValueError(
                        "independent metadata reader disagreed: "
                        + reference.stderr[-800:]
                    )
                if operation == "build" and not invalid:
                    for program in (binary, work / "independent"):
                        execution = run([program])
                        if execution.returncode or execution.stdout != "23\n":
                            raise ValueError("projection execution disagreed")
    return True


LIBRARY = """#![no_std]
pub fn choose(x: u32) -> u32 {
    if x < 10 {
        let bits = x.wrapping_shl(33);
        bits.rotate_right(2)
    } else {
        x.wrapping_neg()
    }
}

#[cfg(test)]
extern crate std;
#[cfg(test)]
mod tests {
    use core::marker::PhantomData;
    #[derive(Debug)]
    struct Tag<T> { marker: PhantomData<T> }
    #[derive(Debug)]
    struct Packet<T> { tag: Tag<T> }
    #[test]
    fn nested_debug() {
        let packet: Packet<u32> = Packet { tag: Tag { marker: PhantomData } };
        std::println!("{:?}", packet);
    }
}
"""
READER = """fn main() {
    for x in [1u32, 9, 10, 4294967295] {
        println!("{}", branch::choose(x));
    }
}
"""
DEBUG_OUTPUT = "Packet { tag: Tag { marker: PhantomData<u32> } }"


def library_run(toolchain, output, *, native):
    lane = "native" if native else "sdk"
    with tempfile.TemporaryDirectory(prefix="bluefe-library-") as tmp:
        work = Path(tmp)
        (work / "src").mkdir()
        (work / "Cargo.toml").write_text(
            '[package]\nname="branch"\nversion="0.0.0"\nedition="2024"\n'
            '[workspace]\n[[bin]]\nname="reader"\npath="src/main.rs"\n'
        )
        provider = work / "src/lib.rs"
        consumer = work / "src/main.rs"
        provider.write_text(LIBRARY)
        consumer.write_text(READER)
        env = cargo_environment(toolchain, work, native=native)
        cargo = toolchain / "bin/cargo"
        lock = run([cargo, "generate-lockfile", "--offline"], work, env)
        if lock.returncode:
            raise ValueError("cannot prepare library workspace: " + lock.stderr.strip())
        binary = work / "target/debug/reader"
        outputs = []
        for stage in ("test", "prime", "invalid", "repair"):
            test = stage == "test"
            invalid = stage == "invalid"
            if invalid:
                previous = digest(binary)
                provider.write_text(LIBRARY.replace("x.wrapping_neg()", "true"))
            if stage == "repair":
                provider.write_text(
                    LIBRARY.replace("rotate_right(2)", "rotate_left(1)")
                )
            args = ["test", "--lib"] if test else ["build", "--bin", "reader"]
            request, _, record = cargo_request(cargo, args, work, env)
            record.update(
                lane=lane,
                stage=stage,
                provider_sha256=digest(provider),
                consumer_sha256=digest(consumer),
                binary_sha256=digest(binary) if binary.is_file() else None,
            )
            try:
                expected = (
                    [] if invalid else (["branch"] if test else ["branch", "reader"])
                )
                if (
                    request.returncode != (101 if invalid else 0)
                    or record["built"] != expected
                ):
                    raise ValueError(
                        "unexpected library result for " + lane + "/" + stage
                    )
                if native and not native_work(record, expected, "build", invalid):
                    raise ValueError("independent library work did not match " + stage)
                if test:
                    record["stdout"] = "\n".join(
                        line
                        for line in request.stdout.splitlines()
                        if not line.startswith("{")
                    )
                    if (
                        DEBUG_OUTPUT not in record["stdout"]
                        or "1 passed; 0 failed" not in record["stdout"]
                    ):
                        raise ValueError("nested Debug test did not run correctly")
                elif invalid:
                    if ("L0110" if native else "E0308") not in record["error_codes"]:
                        raise ValueError("missing branch type mismatch")
                    if record["binary_sha256"] != previous:
                        raise ValueError("invalid branch edit overwrote the executable")
                else:
                    execution = run([binary])
                    record["stdout"] = execution.stdout
                    if (
                        execution.returncode
                        or not execution.stdout
                        or execution.stdout in outputs
                    ):
                        raise ValueError("missing or stale branch output")
                    outputs.append(execution.stdout)
            except ValueError:
                (output / "library.stderr").write_text(request.stderr)
                (output / "library.stdout").write_text(request.stdout)
                raise
            finally:
                with (output / "library.jsonl").open("a") as stream:
                    print(json.dumps(record, sort_keys=True), file=stream)
        return outputs


def native_library(toolchain, sdk, output):
    reference = library_run(sdk, output, native=False)
    candidate = library_run(toolchain, output, native=True)
    if candidate != reference:
        raise ValueError("branch execution disagreed with independent SDK")
    return True


RECORD = """#![no_std]
pub struct Reply { pub code: u32, pub valid: bool }
pub fn revision() -> u32 { 42 }
"""
RECORD_CLIENT = """use std::{future::Future, pin::pin, task::{Context, Poll, Waker}};
async fn decode(input: replies::Reply) -> u32 {
    if input.valid { std::future::ready(input.code).await } else { 0 }
}
async fn read() -> u32 {
    let result: u32 = decode(replies::Reply { code: replies::revision(), valid: true }).await;
    result ^ 0u32
}
fn main() {
    let mut task = pin!(read());
    let mut context = Context::from_waker(Waker::noop());
    let Poll::Ready(value) = task.as_mut().poll(&mut context) else { unreachable!() };
    println!("{value}");
}
"""


FRAME_PROVIDER = """#![no_std]
pub const fn limit(n: u32) -> u32 { n }
pub struct Envelope<T> { pub message: Message<T>, pub offset: Offset }
pub struct Message<T> { pub body: T }
pub struct Counter { pub value: u32 }
pub struct Offset { pub value: u32 }
impl Counter {
    pub fn positive(self) -> bool { self.value > 0 }
}
impl Offset {
    pub fn advance(self, by: u32) -> u32 { self.value.wrapping_sub(by) }
}
impl Counter {
    pub fn advance(self, delta: u32) -> u32 { self.value.wrapping_add(delta) }
}
"""
FRAME_CLIENT = """use std::{future::{poll_fn, Future}, task::{Context, Poll, Waker}};
const OFFSET: u32 = replies::limit(4);
fn delay(n: u32) -> impl Future<Output = u32> {
    let mut waiting = true;
    poll_fn(move |cx| {
        if waiting {
            waiting = false;
            cx.waker().wake_by_ref();
            Poll::Pending
        } else {
            Poll::Ready(n)
        }
    })
}
async fn read() -> u32 {
    let first: u32 = delay(40).await;
    let envelope: replies::Envelope<replies::Counter> = replies::Envelope {
        message: replies::Message { body: replies::Counter { value: first } },
        offset: replies::Offset { value: OFFSET },
    };
    let delta: u32 = delay(2).await;
    let step = envelope.offset.advance(delta);
    let positive = replies::Counter { value: step }.positive();
    if positive { envelope.message.body.advance(step) } else { 0 }
}
fn main() {
    let mut future = Box::pin(read());
    let mut cx = Context::from_waker(Waker::noop());
    assert!(future.as_mut().poll(&mut cx).is_pending());
    assert!(future.as_mut().poll(&mut cx).is_pending());
    let Poll::Ready(value) = future.as_mut().poll(&mut cx) else { unreachable!() };
    println!("{value}");
}
"""


def record_workspace(toolchain, work, native):
    (work / "src").mkdir()
    (work / "Cargo.toml").write_text(
        '[package]\nname="replies"\nversion="0.0.0"\nedition="2024"\n'
        '[workspace]\n[[bin]]\nname="decode"\npath="src/main.rs"\n'
    )
    provider = work / "src/lib.rs"
    client = work / "src/main.rs"
    provider.write_text(RECORD)
    client.write_text(RECORD_CLIENT)
    env = cargo_environment(toolchain, work, native=native)
    cargo = toolchain / "bin/cargo"
    lock = run([cargo, "generate-lockfile", "--offline"], work, env)
    if lock.returncode:
        raise ValueError("cannot lock record workspace: " + lock.stderr.strip())
    binary = work / "target/debug/decode"
    return cargo, env, provider, client, binary


def record_run(toolchain, output, *, native, frames=False):
    """Change the provider's signature under an unchanged async consumer."""
    lane = "native" if native else "sdk"
    with tempfile.TemporaryDirectory(prefix="bluefe-records-") as tmp:
        work = Path(tmp)
        cargo, env, provider, client, binary = record_workspace(toolchain, work, native)
        previous = None
        if frames:
            client.write_text(FRAME_CLIENT)
            stages = [
                ("prime", FRAME_PROVIDER),
                ("invalid-const", FRAME_PROVIDER.replace("const fn limit", "fn limit")),
                (
                    "invalid-owner",
                    FRAME_PROVIDER.replace("offset: Offset", "offset: Counter"),
                ),
                (
                    "invalid",
                    FRAME_PROVIDER.replace("delta: u32", "delta: bool").replace(
                        "self.value.wrapping_add(delta)",
                        "if delta { self.value } else { 0 }",
                    ),
                ),
                ("repair", FRAME_PROVIDER.replace("wrapping_add", "wrapping_sub")),
            ]
        else:
            stages = [
                ("prime", RECORD),
                ("invalid", RECORD.replace("code: u32", "code: bool")),
                (
                    "repair",
                    RECORD.replace(
                        "pub code: u32, pub valid: bool",
                        "pub valid: bool, pub code: u32",
                    ).replace("{ 42 }", "{ 43 }"),
                ),
            ]
        for stage, definition in stages:
            provider.write_text(definition)
            bad = stage in ("invalid", "invalid-owner", "invalid-const")
            for operation in ("check", "build"):
                request, events, record = cargo_request(
                    cargo, [operation, "--bin", "decode"], work, env
                )
                record.update(
                    lane=lane,
                    stage=stage,
                    operation=operation,
                    provider_sha256=digest(provider),
                    consumer_sha256=digest(client),
                    binary_sha256=digest(binary) if binary.is_file() else None,
                )
                try:
                    if (
                        client.read_text()
                        != (FRAME_CLIENT if frames else RECORD_CLIENT)
                        or provider.read_text() != definition
                    ):
                        raise ValueError("changed record source")
                    expected = ["replies"] if bad else ["replies", "decode"]
                    if (
                        request.returncode != (101 if bad else 0)
                        or record["built"] != expected
                    ):
                        raise ValueError("unexpected record artifacts")
                    if native and not native_work(record, expected, operation, bad):
                        raise ValueError("record request missing independent work")
                    if not native and (record["entries"] or record["work"]):
                        raise ValueError("SDK entered Lustr")
                    if bad:
                        errors = [
                            e
                            for e in events
                            if e["reason"] == "compiler-message"
                            and e["message"]["level"] == "error"
                        ]
                        codes = (
                            ("L0631", "E0015")
                            if stage == "invalid-const"
                            else ("L0110", "E0308")
                        )
                        if (
                            not errors
                            or any(e["target"]["name"] != "decode" for e in errors)
                            or codes[0 if native else 1] not in record["error_codes"]
                        ):
                            raise ValueError(
                                "provider edit did not reject the consumer as expected"
                            )
                        if not previous or record["binary_sha256"] != previous:
                            raise ValueError("invalid record edit replaced executable")
                    elif operation == "build":
                        execution = run([binary], work, env)
                        record["stdout"] = execution.stdout
                        expected_output = (
                            "42\n"
                            if stage == "prime"
                            else ("38\n" if frames else "43\n")
                        )
                        if (
                            execution.returncode
                            or execution.stdout != expected_output
                            or record["binary_sha256"] == previous
                        ):
                            raise ValueError("invalid or stale async record result")
                        previous = record["binary_sha256"]
                except (OSError, ValueError) as error:
                    (output / "records.stderr").write_text(request.stderr)
                    (output / "records.stdout").write_text(request.stdout)
                    raise ValueError(f"{lane}/{operation}/{stage}: {error}") from error
                finally:
                    with (
                        output / ("frames.jsonl" if frames else "records.jsonl")
                    ).open("a") as stream:
                        print(json.dumps(record, sort_keys=True), file=stream)


def record_pair(toolchain, sdk, output):
    record_run(sdk, output, native=False)
    record_run(toolchain, output, native=True)
    record_run(sdk, output, native=False, frames=True)
    record_run(toolchain, output, native=True, frames=True)
    return True


def record_edits(toolchain, sdk, output, rounds):
    """Alternate the two orders. Warm only the same target within an operation."""
    timings = {}
    with (output / "record-edits.jsonl").open("x") as log:
        for operation in ("check", "build"):
            with tempfile.TemporaryDirectory(prefix="bluefe-edits-") as tmp:
                workspaces = {}
                providers = {}
                totals = {"native": [], "sdk": []}
                for lane, kit in [("native", toolchain), ("sdk", sdk)]:
                    root = Path(tmp) / lane
                    root.mkdir()
                    workspaces[lane] = record_workspace(kit, root, lane == "native")
                for pair in range(rounds + 1):
                    mask = 1000 + pair
                    text = RECORD_CLIENT.replace("result ^ 0u32", f"result ^ {mask}u32")
                    for lane in ["native", "sdk"] if pair % 2 else ["sdk", "native"]:
                        cargo, env, provider, client, binary = workspaces[lane]
                        root = client.parents[1]
                        client.write_text(text)
                        request, events, row = cargo_request(
                            cargo, [operation, "--bin", "decode"], root, env, jobs=1
                        )
                        row.update(
                            operation=operation,
                            lane=lane,
                            pair=pair,
                            provider_sha256=digest(provider),
                            consumer_sha256=digest(client),
                        )
                        try:
                            built = ["decode"] if pair else ["replies", "decode"]
                            artifacts = [
                                e["target"]["name"]
                                for e in events
                                if e.get("reason") == "compiler-artifact"
                            ]
                            if (
                                request.returncode
                                or row["built"] != built
                                or artifacts != ["replies", "decode"]
                                or provider.read_text() != RECORD
                                or client.read_text() != text
                            ):
                                raise ValueError(
                                    "unexpected source or artifact reuse in record timing"
                                )
                            if (
                                len(row["libraries"]) != 1
                                or providers.setdefault(lane, row["libraries"])
                                != row["libraries"]
                            ):
                                raise ValueError(
                                    "timed edit changed the provider artifacts"
                                )
                            if lane == "native" and not native_work(
                                row, built, operation, False
                            ):
                                raise ValueError(
                                    "missing independent record timing work"
                                )
                            if lane == "sdk" and (row["entries"] or row["work"]):
                                raise ValueError("SDK timed request entered Lustr")
                            if operation == "build":
                                execution = run([binary], root, env)
                                row["stdout"] = execution.stdout
                                if (
                                    execution.returncode
                                    or execution.stdout != f"{42 ^ mask}\n"
                                ):
                                    raise ValueError(
                                        "incorrect or stale timed executable"
                                    )
                            if pair:
                                totals[lane].append(row["elapsed_ns"])
                        except (OSError, ValueError):
                            (output / "records.stderr").write_text(request.stderr)
                            (output / "records.stdout").write_text(request.stdout)
                            raise
                        finally:
                            print(json.dumps(row, sort_keys=True), file=log, flush=True)
                timings[operation] = dict(
                    pairs=rounds,
                    median_ms={
                        name: statistics.median(values) / 1e6
                        for name, values in totals.items()
                    },
                    sdk_over_native=sum(totals["sdk"]) / sum(totals["native"]),
                )
    return timings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lustr-source", type=Path, required=True)
    parser.add_argument("--lustr-revision", required=True)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--toolchain", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--require-independent", action="store_true")
    parser.add_argument(
        "--native-only",
        action="store_true",
        help="require a driver-free package and native library checks, recording unsupported async",
    )
    parser.add_argument(
        "--record-edits",
        type=int,
        default=0,
        help="time this even number of paired edits after strict native-only checks",
    )
    args = parser.parse_args()
    if args.record_edits and (
        not args.native_only
        or not args.require_independent
        or args.record_edits < 2
        or args.record_edits % 2
    ):
        parser.error(
            "--record-edits requires an even positive count, --native-only and --require-independent"
        )
    toolchain = args.toolchain.resolve()
    sdk = args.sdk.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    result = dict(
        schema="bluefe-lustr-pairing-v1",
        compatibility=False,
        native_only=args.native_only,
        independent_native=False,
        independent_library=False,
        async_status="not_run",
        strict_mixed_build=False,
        independent_records=False,
        independent_projection=False,
        independent_mixed=False,
        full_rust_coverage=False,
        performance_qualified=False,
    )
    status = 1
    failures = (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired)
    try:

        def inputs():
            return read_receipt(
                args.lustr_source.resolve(),
                toolchain,
                sdk,
                args.lustr_revision,
                runner=__file__,
            )

        identity = inputs()
        result.update(identity)
        if args.require_independent and identity.get("bluefe_dirty"):
            raise ValueError("independent pairing requires a clean blueFe checkout")
        if args.native_only and result["rust_driver_installed"]:
            raise ValueError("--native-only requires a driver-free installation")
        checks = [("projection", projection)]
        if args.native_only:
            checks.append(("library", native_library))
        for name, check in checks:
            try:
                result["independent_" + name] = check(toolchain, sdk, args.output)
            except failures as error:
                if not args.native_only:
                    raise
                result[name + "_error"] = str(error)
        result["independent_native"] = (
            result["independent_projection"] and result["independent_library"]
        )
        try:
            result.update(
                exercise(toolchain, args.output, native_only=args.native_only)
            )
        except failures as error:
            result.update(async_status="failed", async_error=str(error))
            raise
        passed = result["compatibility"]
        if args.native_only:
            passed = result["independent_native"] and (
                result["independent_mixed"] or result["async_status"] == "unsupported"
            )
        if (
            args.native_only
            and args.require_independent
            and result["independent_mixed"]
        ):
            result["independent_records"] = record_pair(toolchain, sdk, args.output)
            passed = passed and result["independent_records"]
        if args.record_edits and passed and result["independent_records"]:
            result["record_edits"] = record_edits(
                toolchain, sdk, args.output, args.record_edits
            )
        if inputs() != identity:
            raise ValueError("compiler, SDK or source changed during pairing")
        result["inputs_sha256"] = fingerprint(identity)
        result["records_sha256"] = {
            p.name: digest(p) for p in args.output.glob("*.jsonl")
        }
        if (args.output / "strict.json").exists():
            result["records_sha256"]["strict.json"] = digest(
                args.output / "strict.json"
            )
        status = int(
            not passed or (args.require_independent and not result["independent_mixed"])
        )
    except failures as error:
        result["error"] = str(error)
        for field in result:
            if field.startswith("independent_") or field in (
                "compatibility",
                "strict_mixed_build",
            ):
                result[field] = False
    (args.output / "pairing.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n"
    )
    print(json.dumps(result, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
