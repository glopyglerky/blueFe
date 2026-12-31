#!/usr/bin/env python3
"""Replay a trusted local project's library edit on disposable, pinned sources."""

import argparse
from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

SPEC = importlib.util.spec_from_file_location(
    "pairing", Path(__file__).with_name("bluefe-lustr-pairing.py")
)
PAIR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PAIR)


def change(root, case):
    path = root / case["source"]
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(
        root.resolve()
    ):
        raise ValueError("source must be an ordinary file inside the archived project")
    original = path.read_bytes()
    before = case["before"].encode()
    after = case["after"].encode()
    if not before or original.count(before) != 1 or before == after:
        raise ValueError("edit must change one unique byte range")
    return path, original, original.replace(before, after)


def archive(case, root):
    revision = case["revision"]
    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("project requires a complete Git revision")
    repo = Path(case["repository"]).resolve(strict=True)
    if PAIR.git(repo, "rev-parse", revision + "^{commit}") != revision:
        raise ValueError("project source is not a commit")
    with subprocess.Popen(
        ["git", "-C", repo, "--no-replace-objects", "archive", revision],
        stdout=subprocess.PIPE,
    ) as source:
        extracted = subprocess.run(
            ["tar", "-xf", "-", "-C", root], stdin=source.stdout, timeout=180
        )
        source.stdout.close()
        if source.wait(timeout=180) or extracted.returncode:
            raise ValueError("project extraction failed")


def observe(package, stage, result, entry, work, reference):
    if result.returncode:
        raise ValueError(f"{package}/{stage}: Cargo failed with {result.returncode}")
    messages = [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]
    artifacts = [
        m["target"]["name"]
        for m in messages
        if m.get("reason") == "compiler-artifact" and not m["fresh"]
    ]
    target = package.replace("-", "_")
    if stage == "noop":
        if artifacts or entry or work:
            raise ValueError("no-op entered the compiler or rebuilt targets")
    elif artifacts.count(target) != 1:
        raise ValueError("the selected library did not rebuild exactly once")
    if stage in ("edit", "revert") and artifacts != [target]:
        raise ValueError("edit changed additional compilation targets")
    if any(e.get("schema") != "lustr-work-v1" for e in work):
        raise ValueError("unknown compiler work record")
    if not reference and stage in ("edit", "revert") and not (entry and work):
        raise ValueError("edited target has incomplete work evidence")
    if reference and (work or entry):
        raise ValueError("SDK control entered the candidate")
    # A changed target needs its own native record. Native work from another
    # crate or a helper embedded in a full Rust invocation cannot qualify it.
    independent = PAIR.native_work(
        dict(entries=entry, work=work), [target], "check", False
    )
    return dict(
        rebuilt=len(artifacts),
        entry=Counter(e["engine"] + "/" + e["entry"] for e in entry),
        libraries_sha256=PAIR.fingerprint(PAIR.library_inputs(messages)),
        work=Counter(e["event"] for e in work),
        independent_edit=independent
        if not reference and stage in ("edit", "revert")
        else None,
    )


def replay(case, sdk, package, report):
    with tempfile.TemporaryDirectory(prefix="bluefe-work-") as directory:
        scratch = Path(directory)
        root = scratch / "source"
        root.mkdir()
        archive(case, root)
        path, original, changed = change(root, case)
        lock = PAIR.digest(root / "Cargo.lock")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(
                (
                    "CARGO_PROFILE_",
                    "CARGO_BUILD_",
                    "CARGO_ENCODED_",
                    "CARGO_TARGET_",
                    "LUST_",
                    "LUSTR_",
                    "RUSTC",
                    "RUSTFLAGS",
                    "LD_LIBRARY_PATH",
                )
            )
        }
        # Keep the caller's primed Cargo registry. All generated artifacts and
        # the daemon socket live in this temporary directory.
        independent = True
        for step, data in (
            ("clean", original),
            ("noop", original),
            ("edit", changed),
            ("revert", original),
        ):
            if step in ("edit", "revert"):
                path.write_bytes(data)
            lanes = [("sdk", sdk), ("lustr", package)]
            if step in ("noop", "revert"):
                lanes.reverse()
            for lane, tc in lanes:
                runtime = scratch / lane
                runtime.mkdir(exist_ok=True)
                trace = runtime / "entry.jsonl"
                work = runtime / "work.jsonl"
                trace.write_bytes(b"")
                work.write_bytes(b"")
                environment = dict(
                    env,
                    PATH=str(tc / "bin") + os.pathsep + env["PATH"],
                    CARGO_INCREMENTAL="1",
                    RUSTC=str(tc / "bin/rustc"),
                    RUSTDOC=str(tc / "bin/rustdoc"),
                    CARGO_TARGET_DIR=str(runtime / "target"),
                    LUST_CACHE_DIR=str(runtime / "cache"),
                    LUST_DAEMON_IDLE="15",
                    LUST_DAEMON_SOCKET=str(runtime / "worker.sock"),
                    LUSTR_TRACE_PATH=str(trace),
                    LUSTR_WORK_PATH=str(work),
                )
                # rustc-dev has a second driver in target-libdir without
                # LLVM. Build-script queries need the SDK loader path. Keep
                # the installed candidate on its own loader configuration.
                if lane == "sdk":
                    environment["LD_LIBRARY_PATH"] = str(sdk / "lib")
                args = [
                    tc / "bin/cargo",
                    "check",
                    "--lib",
                    "--frozen",
                    "-j2",
                    "-p",
                    case["package"],
                    "--message-format=json",
                ]
                start = time.monotonic_ns()
                result = PAIR.run(args, cwd=root, env=environment)
                elapsed = time.monotonic_ns() - start
                if (
                    path.read_bytes() != data
                    or PAIR.digest(root / "Cargo.lock") != lock
                ):
                    raise ValueError("source or lockfile changed during compilation")
                if result.returncode:
                    for channel in ("stderr", "stdout"):
                        (report.parent / ("failure." + channel)).write_text(
                            getattr(result, channel)
                        )
                record = observe(
                    case["package"],
                    step,
                    result,
                    list(map(json.loads, trace.read_bytes().splitlines())),
                    list(map(json.loads, work.read_bytes().splitlines())),
                    lane == "sdk",
                )
                if record["independent_edit"] is False:
                    independent = False
                record.update(
                    package=case["package"],
                    revision=case["revision"],
                    lock_sha256=lock,
                    sdk_loader_path=lane == "sdk",
                    lane=lane,
                    source_sha256=PAIR.digest(path),
                    stage=step,
                    elapsed_ns=elapsed,
                )
                with report.open("a") as log:
                    print(json.dumps(record, sort_keys=True), file=log)
        return independent


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for arg in ("cases", "lustr-source", "toolchain", "sdk", "output"):
        ap.add_argument("--" + arg, type=Path, required=True)
    ap.add_argument("--lustr-revision", required=True)
    ap.add_argument("--require-independent", action="store_true")
    args = ap.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    record = dict(
        schema="bluefe-project-check-v1",
        compatibility=False,
        independent_edits=False,
        performance_qualified=False,
    )
    try:
        sdk = args.sdk.resolve()
        package = args.toolchain.resolve()

        def inputs():
            return PAIR.read_receipt(
                args.lustr_source.resolve(),
                package,
                sdk,
                args.lustr_revision,
                runner=__file__,
            )

        identity = inputs()
        record.update(identity)
        if args.require_independent and identity["bluefe_dirty"]:
            raise ValueError("independent replay requires a clean blueFe checkout")
        cases = json.loads(args.cases.read_text())
        if not isinstance(cases, list) or not cases:
            raise ValueError("provide at least one trusted replay case")
        independent = [
            replay(case, sdk, package, args.output / "edits.jsonl") for case in cases
        ]
        if inputs() != identity:
            raise ValueError("compiler, SDK or source changed during replay")
        record.update(
            compatibility=True,
            independent_edits=all(independent),
            cases=len(cases),
            inputs_sha256=PAIR.fingerprint(identity),
            edits_sha256=PAIR.digest(args.output / "edits.jsonl"),
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.SubprocessError,
    ) as error:
        record["error"] = str(error)
    (args.output / "projects.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n"
    )
    return int(
        not record["compatibility"]
        or args.require_independent
        and not record["independent_edits"]
    )


if __name__ == "__main__":
    raise SystemExit(main())
