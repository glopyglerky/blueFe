import argparse
import errno
import stat
from graphlib import TopologicalSorter
import hashlib
import importlib.util
import json
import os
from itertools import chain
from pathlib import Path
import re
import tempfile
from typing import NamedTuple

SPEC = importlib.util.spec_from_file_location(
    "pairing", Path(__file__).with_name("bluefe-lustr-pairing.py")
)
PAIR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PAIR)


class Case(NamedTuple):
    stage: str
    provider: str
    consumer: str
    rejection: str = ""


POLICY = """#![no_std]
pub fn accept(x: u32) -> bool { x < 100 }
"""
MAIN = """fn main() { let _ok = policy::accept(42); }
"""
BRANCH = """fn choose(x: u32) -> u32 { if x < 50 { x } else { 1 } }
fn main() {
    let value = choose(42);
    let _ok = policy::accept(value);
}
"""
DIVISION = """fn divide(x: u32) -> u32 { 84 / x }
fn main() {
    let value = divide(2);
    let _ok = policy::accept(value);
}
"""
GUARDED = DIVISION.replace("84 / x", "if x == 0 { 0 } else { 84 / x }")
COUNTDOWN = """fn drain(mut n: u32) -> u32 {
    while n != 0 { n -= 1; }
    n
}
fn main() { let _ok = policy::accept(drain(0)); }
"""
STRIDE = COUNTDOWN.replace("n != 0", "n >= 7").replace("n -= 1", "n -= 7")
BRANCHED = STRIDE.replace(
    "n -= 7;",
    """if n == 9 { n -= 1; continue; }
        if n == 7 { n -= 6; } else { n = n.wrapping_sub(5); }""",
)
DEBIT = """fn debit(balance: u32, charge: u32) -> u32 {
    if balance >= charge { balance - charge } else { balance }
}
fn main() { let _ok = policy::accept(debit(42, 2)); }
"""
LEDGER = (
    POLICY
    + """pub fn debit(balance: u32, charge: u32) -> u32 {
    if charge <= balance { balance - charge } else { balance }
}
"""
)
LEDGER_CLIENT = """fn main() { let _ok = policy::accept(policy::debit(42, 2)); }
"""
PARTITION = """#![no_std]
pub const fn fits(total: u64, allocated: u64, count: u64) -> bool {
    allocated <= total && count <= total - allocated && count <= total.div_ceil(2)
}
"""
PARTITION_CLIENT = """fn main() { let _ok = policy::fits(9, 4, 5); }
"""
INCREASING = """fn grow(mut n: u8) -> u8 {
    while n < 250 {
        if n == 246 { n += 1; continue; }
        if n > 245 { n += 6; } else { n = n.wrapping_add(5); }
    }
    n
}
fn main() { let _n = grow(255); let _ok = policy::accept(42); }
"""
# The concrete input terminates immediately in both versions. The contract
# must still reject the version that can stall for other inputs.
CASES = (
    Case("prime", POLICY, MAIN),
    Case("noop", POLICY, MAIN),
    Case(
        "print",
        POLICY,
        MAIN.replace("; }", '; println!("observed"); }'),
        "verification",
    ),
    Case("print-repair", POLICY, BRANCH),
    Case("division", POLICY, DIVISION, "verification"),
    Case("division-repair", POLICY, GUARDED),
    Case("guard-inverted", POLICY, GUARDED.replace("x == 0", "x != 0"), "verification"),
    Case("guard-repair", POLICY, MAIN.replace("42", "43")),
    Case("countdown", POLICY, COUNTDOWN),
    Case(
        "countdown-stalled",
        POLICY,
        COUNTDOWN.replace("n -= 1", "n = n.wrapping_sub(0)"),
        "verification",
    ),
    Case("countdown-repair", POLICY, COUNTDOWN.replace("drain(0)", "drain(255)")),
    Case("stride", POLICY, STRIDE),
    Case(
        "stride-overshoot", POLICY, STRIDE.replace("n -= 7", "n -= 8"), "verification"
    ),
    Case("stride-weakened", POLICY, STRIDE.replace("n >= 7", "n >= 6"), "verification"),
    Case(
        "stride-repair",
        POLICY,
        STRIDE.replace("n >= 7", "6 < n").replace("drain(0)", "drain(255)"),
    ),
    Case("branched", POLICY, BRANCHED),
    Case("branch-stall", POLICY, BRANCHED.replace("n -= 6", "n = n"), "verification"),
    Case(
        "branch-bypass",
        POLICY,
        BRANCHED.replace("n -= 1; continue", "continue"),
        "verification",
    ),
    Case(
        "branch-overshoot",
        POLICY,
        BRANCHED.replace("wrapping_sub(5)", "wrapping_sub(8)"),
        "verification",
    ),
    Case("branch-repair", POLICY, BRANCHED.replace("drain(0)", "drain(19)")),
    Case("ascending", POLICY, INCREASING),
    Case(
        "ascending-overflow",
        POLICY,
        INCREASING.replace("n += 6", "n += 7"),
        "verification",
    ),
    Case(
        "ascending-weakened",
        POLICY,
        INCREASING.replace("n < 250", "n <= 250"),
        "verification",
    ),
    Case(
        "ascending-reverse",
        POLICY,
        INCREASING.replace("wrapping_add(5)", "wrapping_sub(5)"),
        "verification",
    ),
    Case(
        "ascending-stall",
        POLICY,
        INCREASING.replace("n += 1; continue", "continue"),
        "verification",
    ),
    Case(
        "ascending-repair",
        POLICY,
        INCREASING.replace("n < 250", "249 >= n").replace("grow(255)", "grow(0)"),
    ),
    Case("debit", POLICY, DEBIT),
    Case(
        "debit-reversed",
        POLICY,
        DEBIT.replace("balance - charge", "charge - balance").replace(
            "debit(42, 2)", "debit(2, 2)"
        ),
        "verification",
    ),
    Case(
        "debit-bypass",
        POLICY,
        DEBIT.replace("balance >= charge", "charge > 0 || balance >= charge"),
        "verification",
    ),
    Case(
        "debit-repair", POLICY, DEBIT.replace("balance >= charge", "charge <= balance")
    ),
    Case("argument-type", POLICY, MAIN.replace("42", "true"), "type"),
    Case("argument-repair", POLICY, MAIN),
    Case(
        "provider-type",
        "#![no_std]\npub fn accept(x: bool) -> bool { x }\n",
        MAIN,
        "type",
    ),
    Case("provider-repair", POLICY.replace("100", "40"), MAIN),
    Case("ledger", LEDGER, LEDGER_CLIENT),
    Case(
        "ledger-overdraft",
        LEDGER.replace("charge <= balance", "charge > balance"),
        LEDGER_CLIENT,
        "provider-verification",
    ),
    Case(
        "ledger-repair",
        LEDGER.replace("charge <= balance", "balance >= charge"),
        LEDGER_CLIENT,
    ),
    Case("partition", PARTITION, PARTITION_CLIENT),
    Case(
        "partition-reversed",
        PARTITION.replace("allocated <= total", "allocated >= total"),
        PARTITION_CLIENT,
        "provider-verification",
    ),
    Case(
        "partition-other",
        PARTITION.replace("total - allocated", "total - count"),
        PARTITION_CLIENT,
        "provider-verification",
    ),
    Case(
        "partition-repair",
        PARTITION.replace("allocated <= total", "total >= allocated"),
        PARTITION_CLIENT,
    ),
)


def require_native(toolchain, sdk):
    receipt = PAIR.read_json(toolchain / "lib/lustr-build.json")
    if (
        receipt.get("schema") != "lustr-build-v1"
        or receipt.get("rust_driver") is not False
        or os.path.lexists(toolchain / PAIR.HOST_COMPILER)
        or any((toolchain / "lib").glob("librustc_driver*.so"))
    ):
        raise ValueError("verification requires a driver-free installation")
    hashes = receipt.get("sha256")
    components = PAIR.REQUIRED_COMPONENTS - {PAIR.HOST_COMPILER}
    if not isinstance(hashes, dict) or set(hashes) != components:
        raise ValueError("unexpected native component inventory")
    for name in sorted(components):
        if PAIR.digest(toolchain / name) != hashes[name]:
            raise ValueError("installed component does not match its receipt")
    rustc = toolchain / "bin/rustc"
    if not rustc.samefile(toolchain / "bin/lustr") or (
        sdk and rustc.samefile(sdk / "bin/rustc")
    ):
        raise ValueError("expected distinct installed Lustr and SDK compilers")
    return receipt


def compiler_identity(toolchain, sdk=None, source=None, revision=None):
    receipt = require_native(toolchain, sdk)
    if any(
        not re.fullmatch("[a-f0-9]{40}", receipt.get(k, ""))
        for k in ("source_commit", "source_tree", "rust_source")
    ):
        raise ValueError("missing Lustr source or Rust SDK identity")
    if source and (
        revision != receipt["source_commit"]
        or PAIR.lustr_tree(source, revision) != receipt["source_tree"]
    ):
        raise ValueError("Lustr source differs from installed receipt")
    result = PAIR.bluefe_source(__file__)
    result.update(
        PAIR.metadata_identity(
            receipt["rust_source"], source=source, toolchain=toolchain, sdk=sdk
        )
    )
    fields = (
        "schema",
        "source_commit",
        "source_tree",
        "rust_source",
        "sha256",
        "rust_driver",
    )
    result.update(
        build={k: receipt[k] for k in fields},
        build_receipt_sha256=PAIR.digest(toolchain / "lib/lustr-build.json"),
    )
    result["runtime_sha256"] = PAIR.runtime_identity(
        toolchain, receipt["sha256"], result["metadata_sdk"]
    )
    return result


SCALAR_SCOPE = "scalar-ir-total-pure"
TRANSFER_SCOPE = "scalar-ir-and-linear-transfers"


def json_integer(value):
    # JSON distinguishes booleans from counts, indices and move slots.
    return isinstance(value, int) and not isinstance(value, bool)


def validate_transfers(row, library):
    """Check the compiler's move order as an independent permutation."""
    if row.get("schema") == "lustr-purity-v1":
        if row.get("scope") != SCALAR_SCOPE or "linear_transfers" in row:
            raise ValueError("inconsistent scalar proof")
        return
    moves = row.get("linear_transfers")
    if (
        not library
        or row.get("schema") not in ("lustr-purity-v2", "lustr-purity-v3")
        or row.get("scope") != TRANSFER_SCOPE
        or not isinstance(moves, list)
        or not moves
        or not json_integer(row.get("functions"))
        or len(moves) > row["functions"]
    ):
        raise ValueError("invalid generic transfer scope")
    names, owners = set(), set()
    projected = False
    for t in moves:
        keys = {"name", "inputs", "moves"}
        if not isinstance(t, dict) or set(t) not in (keys, keys | {"receiver_fields"}):
            raise ValueError("invalid generic transfer witness")
        count = t.get("receiver_fields", t["inputs"])
        if (
            not isinstance(t["name"], str)
            or t["name"] in names
            or not json_integer(t["inputs"])
            or not 1 <= t["inputs"] <= 64
            or not isinstance(t["moves"], list)
            or not json_integer(count)
            or not 1 <= count <= 64
            or len(t["moves"]) != count
            or any(not json_integer(slot) for slot in t["moves"])
            or sorted(t["moves"]) != list(range(count))
        ):
            raise ValueError("invalid generic transfer witness")
        # Lustr binds an optional file module, then an optional nominal
        # owner. Only the file requires another source snapshot.
        path = re.fullmatch(
            r"(?:(?P<module>[a-z_][a-z_0-9]*)::)?(?:(?P<owner>[A-Z][A-Za-z_0-9]*)::)?[a-z_][a-z_0-9]*",
            t["name"],
        )
        if not path:
            raise ValueError("invalid generic transfer witness")
        if "receiver_fields" in t:
            if not path["owner"] or t["inputs"] != 1:
                raise ValueError("invalid field transfer witness")
            projected = True
        names.add(t["name"])
        if path["module"]:
            owners.add(path["module"])
    if projected != (row["schema"] == "lustr-purity-v3"):
        raise ValueError("inconsistent field transfer scope")
    if owners:
        # Raw records carry compiler snapshots. In the durable form each
        # snapshot has already been matched to a file in Cargo's depfile.
        if "module_sources" in row:
            modules = row["module_sources"]
            if not isinstance(modules, list) or len(owners) > len(modules):
                raise ValueError("missing transfer module sources")
        elif (
            not json_integer(row.get("source_files"))
            or len(owners) >= row["source_files"]
            or not isinstance(row.get("module_sources_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", row["module_sources_sha256"])
        ):
            raise ValueError("missing transfer module bindings")


def workspace_contract(phases):
    """Both compiler modes must agree on every provider's move witnesses."""

    def transfers(phase):
        return {
            key: proof["linear_transfers"]
            for key, proof in phase.items()
            if "linear_transfers" in proof
        }

    # A warm worker may recheck fewer bodies. Its total proof inventory
    # must still be the same for both compilation modes.
    def inventory(phase):
        return {
            key: (proof["functions"], proof["blocks"], proof["scalar_inputs"])
            for key, proof in phase.items()
        }

    if inventory(phases["check"]) != inventory(phases["build"]):
        raise ValueError("proof inventory changed between check and build")
    found = transfers(phases["check"])
    if found != transfers(phases["build"]):
        raise ValueError("generic transfers changed between check and build")
    return TRANSFER_SCOPE if found else SCALAR_SCOPE


def proof_outputs(row, op, library):
    outputs = row.get("artifact_sha256")
    validate_transfers(row, library)
    scalars = row.get("scalar_inputs")
    if (
        not isinstance(scalars, dict)
        or set(scalars) != {"local", "imported", "evaluator_verified"}
        or scalars["evaluator_verified"] is not False
        or any(
            not json_integer(scalars[k]) or scalars[k] < 0
            for k in ("local", "imported")
        )
    ):
        raise ValueError("invalid scalar input inventory")
    if (
        row.get("backend_verified") is not False
        or row.get("mode") != op
        or not json_integer(row.get("functions"))
        or row["functions"] < 1
        or not json_integer(row.get("blocks"))
        or row["blocks"] < row["functions"]
        or not json_integer(row.get("checked"))
        or not 0 <= row["checked"] <= row["functions"]
        or not isinstance(outputs, list)
        or len(outputs) != (2 if library and op == "build" else 1)
        or any(
            not isinstance(h, str) or not re.fullmatch("[0-9a-f]{64}", h)
            for h in outputs
        )
    ):
        raise ValueError("malformed or mismatched proof")
    return outputs


def validate_proofs(record, messages, providers):
    # Proofs are emitted once per successful native compilation. Cargo's
    # fresh artifacts, SDK requests and rejected units emit no new proof.
    proofs = record["proofs"]
    if record["lane"] != "native":
        if proofs:
            raise ValueError("SDK emitted a native proof")
        return
    if [row.get("crate") for row in proofs] != record["built"]:
        raise ValueError("missing, extra or stale proof")
    op = record["operation"]
    artifacts = {}
    for message in messages:
        if message.get("reason") != "compiler-artifact":
            continue
        name = message["target"]["name"]
        files = [Path(f) for f in message["filenames"]]
        if name == "policy" and op == "build":
            archives = [f for f in files if f.suffix == ".rlib"]
            if len(archives) != 1:
                raise ValueError("missing verified archive")
            pair = [archives[0], archives[0].with_suffix(".rmeta")]
            if files not in (archives, pair):
                raise ValueError("unexpected provider files")
            files = pair
        outputs = [PAIR.digest(f) for f in files]
        artifacts[name] = outputs
        if message["fresh"]:
            source = record[
                "provider_sha256" if name == "policy" else "consumer_sha256"
            ]
            if providers.get((op, name)) != (source, outputs):
                raise ValueError("fresh artifact no longer matches its proof")
    for row in proofs:
        name, op = row["crate"], record["operation"]
        outputs = proof_outputs(row, op, name == "policy")
        source = record["provider_sha256" if name == "policy" else "consumer_sha256"]
        if row.get("root_source_sha256") != source:
            raise ValueError("proof covers different source bytes")
        dependencies = row.get("dependencies")
        if name == "policy":
            if dependencies != []:
                raise ValueError("unexpected dependency in policy")
        else:
            provider = providers.get(op)
            if (
                not provider
                or not isinstance(dependencies, list)
                or len(dependencies) != 1
            ):
                raise ValueError("no matching provider proof")
            edge = dependencies[0]
            if (
                not isinstance(edge, dict)
                or "archive_sha256" not in edge
                or edge["archive_sha256"] != (provider[0] if op == "build" else None)
                or edge.get("metadata_input_sha256") not in provider
            ):
                raise ValueError("proof edge differs from the verified provider")
        if artifacts[name] != outputs:
            raise ValueError("proof does not describe published bytes")
        providers[op, name] = source, outputs
        if name == "policy":
            providers[op] = outputs


def validate(record, messages, rejection, provider_changed, previous):
    native = record["lane"] == "native"
    noop = record["stage"] == "noop"
    rejected_provider = rejection == "provider-verification"
    if rejected_provider and not provider_changed:
        raise ValueError("provider rejection needs a provider edit")
    expected = ["policy"] if provider_changed and not rejected_provider else []
    if not rejection and not noop:
        expected.append("client")
    if record["status"] != (101 if rejection else 0) or record["built"] != expected:
        raise ValueError("unexpected Cargo status or rebuilt targets")
    targets = [
        m["target"]["name"] for m in messages if m.get("reason") == "compiler-artifact"
    ]
    completed = [] if rejected_provider else ["policy"]
    if targets != (completed if rejection else ["policy", "client"]):
        raise ValueError("unexpected Cargo artifacts")
    if native:
        if not PAIR.native_work(record, expected, record["operation"], bool(rejection)):
            raise ValueError("unexpected compiler dispatch or native work")
    elif record["entries"] or record["work"]:
        raise ValueError("SDK entered Lustr")
    if (rejection or noop) and (not previous or record["binary_sha256"] != previous):
        raise ValueError("last executable was lost or overwritten")
    errors = [
        m
        for m in messages
        if m.get("reason") == "compiler-message" and m["message"]["level"] == "error"
    ]
    if not rejection:
        if errors:
            raise ValueError("compiler errors on accepted input")
        return
    failed_unit = "policy" if rejected_provider else "client"
    if not errors or any(m["target"]["name"] != failed_unit for m in errors):
        raise ValueError(f"expected a {failed_unit} error")
    record["diagnostics"] = [m["message"]["message"] for m in errors]
    verification = any(
        re.search(r"\bverification\b", message, re.I)
        for message in record["diagnostics"]
    )
    record["verification_error"] = verification
    if rejection in ("verification", "provider-verification"):
        if not verification:
            raise ValueError("missing verification diagnostic")
        if rejected_provider and not any(
            "sufficient balance" in m for m in record["diagnostics"]
        ):
            raise ValueError("missing debit verification diagnostic")
    elif verification or ("L0110" if native else "E0308") not in record["error_codes"]:
        raise ValueError("missing type mismatch")


def exercise(toolchain, output, *, native):
    lane = "native" if native else "sdk"
    with tempfile.TemporaryDirectory(prefix="bluefe-pure-") as tmp:
        root = Path(tmp)
        (root / "policy/src").mkdir(parents=True)
        (root / "src").mkdir()
        package = '[package]\nname="client"\nversion="0.0.0"\nedition="2024"\n'
        (root / "Cargo.toml").write_text(
            package + '[workspace]\n[dependencies]\npolicy={path="policy"}\n'
        )
        (root / "policy/Cargo.toml").write_text(package.replace('"client"', '"policy"'))
        provider = root / "policy/src/lib.rs"
        consumer = root / "src/main.rs"
        binary = root / "target/debug/client"
        cargo = toolchain / "bin/cargo"
        env = PAIR.cargo_environment(toolchain, root, native=native)
        proof_log = root / "proofs.jsonl"
        if native:
            env["LUSTR_PROOF_PATH"] = str(proof_log)
            env["LUST_DAEMON_IDLE"] = "120"
            env["RUSTFLAGS"] = "--lustr-verify=pure"
        providers = {}
        for case in CASES:
            provider_changed = (
                not provider.exists() or provider.read_text() != case.provider
            )
            if provider_changed:
                provider.write_text(case.provider)
            if not consumer.exists() or consumer.read_text() != case.consumer:
                consumer.write_text(case.consumer)
            if case.stage == "prime":
                lock = PAIR.run([cargo, "generate-lockfile", "--offline"], root, env)
                if lock.returncode:
                    raise ValueError(
                        "cannot prepare verification workspace: " + lock.stderr.strip()
                    )
            rejection = case.rejection if native or case.rejection == "type" else ""
            for operation in ("check", "build"):
                previous = PAIR.digest(binary) if binary.is_file() else None
                proof_log.write_text("")
                request, messages, record = PAIR.cargo_request(
                    cargo, [operation], root, env
                )
                record.update(
                    lane=lane,
                    stage=case.stage,
                    operation=operation,
                    provider_sha256=PAIR.digest(provider),
                    consumer_sha256=PAIR.digest(consumer),
                    binary_sha256=PAIR.digest(binary) if binary.is_file() else None,
                )
                try:
                    if (
                        provider.read_text() != case.provider
                        or consumer.read_text() != case.consumer
                    ):
                        raise ValueError("compiler modified input")
                    validate(record, messages, rejection, provider_changed, previous)
                    record["proofs"] = [
                        PAIR.parse_json(line)
                        for line in proof_log.read_text().splitlines()
                    ]
                    validate_proofs(record, messages, providers)
                    if operation == "build" and not rejection:
                        execution = PAIR.run([binary], root, env)
                        record["stdout"] = execution.stdout
                        if execution.returncode or execution.stdout != (
                            "observed\n" if case.stage == "print" else ""
                        ):
                            raise ValueError("unexpected executable result")
                except (OSError, ValueError) as error:
                    record["failure"] = str(error)
                    (output / "failure.stderr").write_text(request.stderr)
                    (output / "failure.stdout").write_text(request.stdout)
                    raise ValueError(
                        f"{lane}/{operation}/{case.stage}: {error}"
                    ) from error
                finally:
                    with (output / "verification.jsonl").open("a") as log:
                        print(json.dumps(record, sort_keys=True), file=log)


def workspace_inventory(metadata):
    """Restrict the trusted Cargo input to ordinary default-feature Rust targets."""
    members = set(metadata["workspace_members"])
    normal = {
        node["id"]: {
            edge["pkg"]
            for edge in node["deps"]
            if any(kind["kind"] is None for kind in edge["dep_kinds"])
        }
        for node in metadata["resolve"]["nodes"]
    }
    reachable = set(members)
    pending = list(members)
    while pending:
        for dependency in normal[pending.pop()] - reachable:
            reachable.add(dependency)
            pending.append(dependency)
    required = {}
    for package in metadata["packages"]:
        if package["id"] not in reachable:
            continue
        has_library = any(
            target["kind"] in (["lib"], ["rlib"]) for target in package["targets"]
        )
        for target in package["targets"]:
            kinds = target["kind"]
            if any(k in ("custom-build", "proc-macro") for k in kinds):
                raise ValueError(
                    "verification excludes build scripts and procedural macros"
                )
            if kinds in (["example"], ["test"], ["bench"]):
                continue
            if kinds == ["bin"] and package["id"] not in members:
                continue
            if kinds not in (["lib"], ["rlib"], ["bin"]) or target.get(
                "required-features"
            ):
                raise ValueError("unsupported or feature-gated workspace target")
            deps = normal[package["id"]].copy()
            if has_library and kinds == ["bin"]:
                deps.add(package["id"])
            required[package["id"], target["name"], tuple(kinds)] = deps
    if not required or {key[0] for key in required} != reachable:
        raise ValueError("workspace has no ordinary library or binary targets")
    return required


def verify_archive_pair(files, name, outputs):
    """Check Cargo's link and its compiler sidecar within one observation."""
    archives = [f for f in files if f.suffix == ".rlib"]
    metadata = [f for f in files if f.suffix == ".rmeta"]
    if len(archives) != 1 or len(metadata) > 1 or len(files) != 1 + len(metadata):
        raise ValueError("missing or changed workspace archive")

    def generation(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    archive = archives[0]
    # Pin the inode while checking Cargo's other names. Reuse the digest
    # only for this same open file, never across targets or requests.
    with archive.open("rb") as stream:
        original = generation(os.fstat(stream.fileno()))
        if hashlib.file_digest(stream, "sha256").hexdigest() != outputs[0]:
            raise ValueError("missing or changed workspace archive")
        supplied = generation(metadata[0].stat()) if metadata else None
        if metadata and PAIR.digest(metadata[0]) != outputs[1]:
            raise ValueError("missing or changed workspace archive")
        candidates = (archive.parent / "deps").glob(f"lib{name}-*.rlib")
        for path in chain((archive,), candidates):
            sidecar = path.with_suffix(".rmeta")
            if not sidecar.is_file():
                continue
            candidate = generation(path.stat())
            if candidate != original and PAIR.digest(path) != outputs[0]:
                continue
            side = generation(sidecar.stat())
            if sidecar not in metadata and PAIR.digest(sidecar) != outputs[1]:
                continue
            if (
                generation(os.fstat(stream.fileno())) != original
                or generation(archive.stat()) != original
                or generation(path.stat()) != candidate
                or generation(sidecar.stat()) != side
                or (metadata and generation(metadata[0].stat()) != supplied)
            ):
                raise ValueError("workspace archive changed during validation")
            return archive, sidecar
    raise ValueError("no verified archive and metadata pair")


def bind_provider(
    operation, row, owner, library, outputs, required, providers, provider_scalars
):
    """Apply the same dependency and byte-pair rules to live and stored graphs."""
    inputs = row.get("dependencies")
    if not isinstance(inputs, list):
        raise ValueError("missing dependency proof inventory")
    dependencies = set()
    for edge in inputs:
        if (
            not isinstance(edge, dict)
            or "archive_sha256" not in edge
            or (edge.get("metadata_input_sha256"), edge["archive_sha256"])
            not in providers
        ):
            raise ValueError("dependency has no verified predecessor")
        if operation == "build" and not library and edge["archive_sha256"] is None:
            raise ValueError("no verified archive and metadata pair")
        package = providers[edge["metadata_input_sha256"], edge["archive_sha256"]]
        if package in dependencies:
            raise ValueError("duplicate dependency in proof")
        dependencies.add(package)
    if not required.issubset(dependencies):
        raise ValueError("proof omits a required Cargo dependency")
    allowed = {}
    for package in required:
        allowed.update(provider_scalars[package])
    if not dependencies.issubset(allowed):
        raise ValueError("dependency has no verified predecessor")
    scalars = row["scalar_inputs"]
    # Count each reachable provider only once. Private definitions can
    # contribute to the upper bound without appearing in the import.
    if scalars["imported"] > sum(allowed.values()):
        raise ValueError("scalar inputs exceed verified provider definitions")

    if not library:
        return

    def bind(metadata, archive):
        if providers.setdefault((metadata, archive), owner) != owner:
            raise ValueError("unexpected compilation target")

    if operation == "build":
        bind(outputs[1], None)
        bind(outputs[1], outputs[0])
        bind(outputs[0], outputs[0])
    else:
        bind(outputs[0], None)
    allowed[owner] = scalars["local"]
    provider_scalars[owner] = allowed


def verify_workspace_graph(operation, messages, proofs, required, *, capture=None):
    artifacts = [m for m in messages if m.get("reason") == "compiler-artifact"]
    if len(artifacts) != len(proofs) or any(m["fresh"] for m in artifacts):
        raise ValueError("each workspace artifact must have a fresh proof")
    reached, providers, provider_scalars = {}, {}, {}
    for message, row in zip(artifacts, proofs, strict=True):
        target = message["target"]
        name = target["name"].replace("-", "_")
        library = target["kind"] in (["lib"], ["rlib"])
        if not library and target["kind"] != ["bin"]:
            raise ValueError("unexpected compilation target")
        if row.get("crate") != name or row.get("root_source_sha256") != PAIR.digest(
            Path(target["src_path"])
        ):
            raise ValueError("proof does not match the selected source")
        outputs = proof_outputs(row, operation, library)
        key = (message["package_id"], target["name"], tuple(target["kind"]))
        if key not in required or key in reached:
            raise ValueError("unexpected compilation target")
        files = [Path(f) for f in message["filenames"]]
        if library and operation == "build":
            files = verify_archive_pair(files, name, outputs)
        else:
            if not files or [PAIR.digest(f) for f in files] != outputs:
                raise ValueError("changed workspace output")
        bind_provider(
            operation,
            row,
            message["package_id"],
            library,
            outputs,
            required[key],
            providers,
            provider_scalars,
        )
        if capture is not None:
            for digest, path in zip(outputs, files, strict=True):
                capture.setdefault(digest, path)
        reached[key] = row["root_source_sha256"]
    if required.keys() != reached.keys():
        raise ValueError("some ordinary workspace targets were never verified")
    return reached


def compiler_inputs(depfile, workspace):
    """Read Lustr's own dep-info, excluding Cargo's aggregate target rules."""
    sections = depfile.read_text().split("\n\n")
    prefix = f"{depfile}: "
    if not any(rule.startswith(prefix) for rule in sections):
        return None
    # The compiler repeats the entire input list on each output rule,
    # then writes one terminal rule per file, including paths with spaces.
    # Compare both representations so missing inputs cannot go unnoticed.
    terminal = next(
        (i for i, s in enumerate(sections) if s.endswith(":\n") or s.endswith(":")),
        None,
    )
    if not terminal or len(sections) > terminal + 2:
        raise ValueError("invalid compiler dependency inventory")
    leaves = sections[terminal].rstrip("\n").split("\n")
    if any(not line.endswith(":") for line in leaves):
        raise ValueError("invalid compiler source rule")
    inputs = [line[:-1] for line in leaves]
    suffix = ": " + " ".join(inputs)
    if (
        any(not rule.endswith(suffix) for rule in sections[:terminal])
        or sections[:terminal].count(prefix + " ".join(inputs)) != 1
    ):
        raise ValueError("inconsistent compiler dependency inventory")
    files = [workspace / name.replace("\\ ", " ") for name in inputs]
    environment = sections[terminal + 1] if len(sections) > terminal + 1 else ""
    if any(not line.startswith("# env-dep:") for line in environment.splitlines()):
        raise ValueError("invalid compiler environment inventory")
    outputs = [Path(line[: -len(suffix)]) for line in sections[:terminal]]
    return outputs, files, environment


def workspace_sources(target_dir, workspace, messages):
    """Join compiler source lists to Cargo's actual files, including hardlinks."""
    inventory = {}
    for depfile in target_dir.rglob("*.d"):
        rule = compiler_inputs(depfile, workspace)
        if rule is None:
            continue
        outputs, files, environment = rule
        for path in outputs:
            if path == depfile:
                continue
            stat = path.stat()
            identity = stat.st_dev, stat.st_ino
            if identity in inventory:
                raise ValueError("ambiguous compiler dependency inventory")
            inventory[identity] = files, environment

    snapshots, digests = {}, {}
    for artifact in messages:
        if artifact.get("reason") != "compiler-artifact":
            continue
        target = artifact["target"]
        key = artifact["package_id"], target["name"], tuple(target["kind"])
        stat = Path(artifact["filenames"][0]).stat()
        rule = inventory.get((stat.st_dev, stat.st_ino))
        if not rule or not rule[0] or not rule[0][0].samefile(target["src_path"]):
            raise ValueError("missing compiler dependencies for selected source")
        files, environment = rule
        for path in files:
            if path not in digests:
                digests[path] = PAIR.digest(path)
        snapshots[key] = (
            [(os.path.relpath(path, workspace), digests[path]) for path in files],
            environment,
            sorted(artifact["features"]),
        )
    return snapshots


def bind_module_sources(proof, files, workspace):
    """Check the compiler snapshots against the independently read Cargo depfile."""
    if "module_sources_sha256" in proof:
        raise ValueError("unexpected prebound module inventory")
    modules = proof.pop("module_sources", [])
    if not isinstance(modules, list) or len(modules) != len(files) - 1:
        raise ValueError("module inventory differs from the selected source")
    # Never open paths supplied by a proof log. Only compare them with files
    # already joined to a Cargo output. Strip names before exporting evidence.
    previous = 0
    bound = []
    for module, (name, digest) in zip(modules, files[1:], strict=True):
        if (
            not isinstance(module, dict)
            or set(module) != {"file", "path", "sha256"}
            or not json_integer(module["file"])
            or module["file"] <= previous
            or not isinstance(module["path"], str)
            or not module["path"]
            or os.path.relpath(workspace / module["path"], workspace) != name
            or module["sha256"] != digest
        ):
            raise ValueError("module proof does not match the selected source")
        previous = module["file"]
        bound.append((previous, name, digest))
    if bound:
        proof["module_sources_sha256"] = PAIR.fingerprint(bound)


def align_workspace_artifacts(messages, proofs):
    artifacts = {}
    for message in messages:
        if message.get("reason") != "compiler-artifact":
            continue
        name = message["target"]["name"].replace("-", "_")
        if name in artifacts:
            raise ValueError("unexpected compilation target")
        artifacts[name] = message
    ordered = []
    for proof in proofs:
        artifact = artifacts.pop(proof.get("crate"), None)
        if artifact is None:
            raise ValueError("each workspace artifact must have a fresh proof")
        ordered.append(artifact)
    if artifacts:
        raise ValueError("each workspace artifact must have a fresh proof")
    return ordered


def selected_targets(metadata, required, workspace):
    packages = {p["id"]: p for p in metadata["packages"]}
    identities = {}
    for package_id, name, kinds in required:
        package = packages[package_id]
        (target,) = [
            t
            for t in package["targets"]
            if (t["name"], tuple(t["kind"])) == (name, kinds)
        ]
        manifest = package["manifest_path"]
        normalized = dict(
            target, src_path=os.path.relpath(target["src_path"], workspace)
        )
        key = package_id, name, kinds
        identities[key] = (
            manifest,
            target,
            PAIR.fingerprint(
                [
                    package["name"],
                    package["version"],
                    package["source"],
                    os.path.relpath(manifest, workspace),
                    normalized,
                ]
            ),
        )
    return identities


def bind_targets(messages, proofs, required, targets):
    libraries = {
        key[0]: identity
        for key, (_, _, identity) in targets.items()
        if key[2] != ("bin",)
    }
    artifacts = (m for m in messages if m.get("reason") == "compiler-artifact")
    for message, proof in zip(artifacts, proofs, strict=True):
        target = message["target"]
        key = message["package_id"], target["name"], tuple(target["kind"])
        manifest, selected, identity = targets[key]
        if message["manifest_path"] != manifest or target != selected:
            raise ValueError("artifact differs from the selected Cargo target")
        proof.update(
            target_sha256=identity,
            profile_sha256=PAIR.fingerprint(message["profile"]),
            dependency_targets=sorted(libraries[dep] for dep in required[key]),
        )


def cargo_fingerprints(target, count):
    files = {}
    for path in target.rglob("fingerprint/*.json"):
        data = json.loads(path.read_text())
        if data["rustflags"] != ["--lustr-verify=pure"] or data["compile_kind"] != 0:
            raise ValueError("unexpected Cargo flags or compilation target")
        files[str(path.relative_to(target))] = PAIR.digest(path)
    if len(files) != count:
        raise ValueError("incomplete Cargo fingerprint inventory")
    return PAIR.fingerprint(files)


def admission_payload(summary):
    phases = {}
    for operation, phase in summary["phases"].items():
        if (
            set(phase) != {"proofs", "elapsed_ns"}
            or not json_integer(phase["elapsed_ns"])
            or phase["elapsed_ns"] < 0
        ):
            raise ValueError("invalid verification phase")
        proofs = {}
        for proof in phase["proofs"]:
            key = proof["target_sha256"]
            if key in proofs or not set(proof["dependency_targets"]).issubset(proofs):
                raise ValueError("invalid proof order or duplicate target")
            proofs[key] = proof
        phases[operation] = proofs
    return dict(summary, phases=phases)


def admission_digest(summary):
    return PAIR.fingerprint(admission_payload(summary))


def validate_generation_context(payload):
    """Recheck the bindings in a pinned replay without consulting a live compiler."""

    def digest(value, width=64):
        return (
            isinstance(value, str)
            and len(value) == width
            and re.fullmatch("[0-9a-f]+", value)
        )

    def hashes(mapping):
        return (
            isinstance(mapping, dict)
            and bool(mapping)
            and all(
                isinstance(key, str) and key and digest(value)
                for key, value in mapping.items()
            )
        )

    compiler = payload["compiler"]
    build, sdk = compiler["build"], compiler.get("metadata_sdk")
    if (
        build.get("schema") != "lustr-build-v1"
        or not all(
            digest(build.get(k), 40)
            for k in ("source_commit", "source_tree", "rust_source")
        )
        or not all(
            digest(compiler.get(k), 40) for k in ("bluefe_commit", "bluefe_tree")
        )
        or not all(
            digest(compiler.get(k))
            for k in ("runner_sha256", "pairing_script_sha256", "build_receipt_sha256")
        )
        or not hashes(compiler.get("runtime_sha256"))
        or not hashes(build.get("sha256"))
        or not digest(payload.get("compiler_sha256"))
        or payload["compiler_sha256"] != build["sha256"].get("bin/lust-core")
        or not isinstance(sdk, dict)
        or sdk.get("rust_revision") != build["rust_source"]
    ):
        raise ValueError("invalid generation compiler identity")
    request = payload.get("request")
    if (
        payload.get("tests_included") is not False
        or not isinstance(request, dict)
        or request.get("frozen") is not True
        or request.get("workspace") is not True
        or request.get("rustflags") != "--lustr-verify=pure"
        or not json_integer(request.get("jobs"))
        or request["jobs"] < 1
        or not isinstance(request.get("target"), str)
        or not request["target"]
        or request["target"] != sdk.get("target")
        or not digest(request.get("manifest_sha256"))
        or not all(
            digest(payload.get(k))
            for k in (
                "workspace_manifest_sha256",
                "cargo_lock_sha256",
                "manifests_sha256",
                "cargo_fingerprints_sha256",
            )
        )
        or not all(
            json_integer(payload.get(k)) and payload[k] > 0
            for k in ("graph_targets", "workspace_targets", "manifest_count")
        )
        or payload["workspace_targets"] > payload["graph_targets"]
    ):
        raise ValueError("invalid generation workspace request")
    for phase in payload["phases"].values():
        for proof in phase.values():
            if not all(
                digest(proof.get(k))
                for k in ("inputs_sha256", "root_source_sha256", "profile_sha256")
            ):
                raise ValueError("invalid generation target identity")


def generation_members(payload):
    """Derive the complete blob inventory from the replayed graph."""
    if (
        payload["schema"] != "bluefe-verified-workspace-v2"
        or payload["contract"] not in (SCALAR_SCOPE, TRANSFER_SCOPE)
        or payload["backend_verified"] is not False
        or payload["compiler"]["bluefe_dirty"] is not False
        or payload["compiler"]["build"]["rust_driver"] is not False
        or set(payload["phases"]) != {"check", "build"}
    ):
        raise ValueError("unsupported generation contract")
    validate_generation_context(payload)
    targets = set(payload["phases"]["check"])
    if (
        not targets
        or len(targets) != payload["graph_targets"]
        or targets != set(payload["phases"]["build"])
    ):
        raise ValueError("incomplete generation targets")
    check, build = payload["phases"]["check"], payload["phases"]["build"]
    dependencies = {}
    for key in targets:
        direct = check[key]["dependency_targets"]
        if (
            not re.fullmatch("[0-9a-f]{64}", key)
            or not isinstance(direct, list)
            or direct != sorted(set(direct))
            or not set(direct).issubset(targets)
            or any(
                check[key][field] != build[key][field]
                for field in (
                    "crate",
                    "root_source_sha256",
                    "inputs_sha256",
                    "profile_sha256",
                    "source_files",
                    "dependency_targets",
                )
            )
        ):
            raise ValueError("inconsistent generation target")
        for entry in (check[key], build[key]):
            files = entry["source_files"]
            if (
                not json_integer(files)
                or files < 1
                or "module_sources" in entry
                or (files > 1) != ("module_sources_sha256" in entry)
                or (
                    files > 1
                    and (
                        not isinstance(entry["module_sources_sha256"], str)
                        or not re.fullmatch(
                            "[0-9a-f]{64}", entry["module_sources_sha256"]
                        )
                    )
                )
            ):
                raise ValueError("invalid generation module inventory")
        if check[key].get("module_sources_sha256") != build[key].get(
            "module_sources_sha256"
        ):
            raise ValueError("generation module inventory changed between phases")
        dependencies[key] = set(direct)
    order = tuple(TopologicalSorter(dependencies).static_order())
    members = set()
    for operation, phase in payload["phases"].items():
        providers, provider_scalars = {}, {}
        for key in order:
            proof = phase[key]
            if key != proof["target_sha256"]:
                raise ValueError("inconsistent generation target")
            library = len(build[key]["artifact_sha256"]) == 2
            outputs = proof_outputs(proof, operation, library)
            bind_provider(
                operation,
                proof,
                key,
                library,
                outputs,
                dependencies[key],
                providers,
                provider_scalars,
            )
            members.update(outputs)
    if payload["contract"] != workspace_contract(payload["phases"]):
        raise ValueError("generation does not match the verified scope")
    return members


def generation_inventory(store, expected):
    """Compare with a trusted replay pin. The store cannot provide its own authority."""
    if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("invalid trusted admission digest")
    directory = store / expected
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("invalid generation directory")
    manifest = directory / "admission.json"
    if not stat.S_ISREG(manifest.lstat().st_mode):
        raise ValueError("invalid generation manifest")
    payload = PAIR.read_json(manifest)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    if (
        hashlib.sha256(canonical).hexdigest() != expected
        or manifest.read_bytes() != canonical
    ):
        raise ValueError("generation differs from the trusted admission")
    members = generation_members(payload)
    if {p.name for p in directory.iterdir()} != members | {manifest.name}:
        raise ValueError("generation member inventory changed")
    return directory, payload, members


def verify_generation(store, expected):
    directory, payload, members = generation_inventory(store, expected)
    for digest in members:
        blob = directory / digest
        if not stat.S_ISREG(blob.lstat().st_mode) or PAIR.digest(blob) != digest:
            raise ValueError("generation artifact changed")
    return payload


def copy_artifact(source, destination, digest, mode, failure):
    with source.open("rb") as src, destination.open("xb") as out:
        actual = hashlib.sha256()
        while chunk := src.read(256 * 1024):
            out.write(chunk)
            actual.update(chunk)
        if actual.hexdigest() != digest:
            raise ValueError(failure)
        out.flush()
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())


def restore_generation(store, expected, output):
    """Restore exactly one pinned graph, never mixing files across generations."""
    directory, payload, members = generation_inventory(store, expected)
    if os.path.lexists(output):
        raise FileExistsError("generation output already exists")
    if store.resolve() in output.resolve().parents:
        raise ValueError("output would modify the verified generation")
    with tempfile.TemporaryDirectory(prefix=".restoring-", dir=output.parent) as tmp:
        stage = Path(tmp)
        check, build = payload["phases"]["check"], payload["phases"]["build"]
        seen = set()
        for key, row in build.items():
            target = stage / key
            target.mkdir(mode=0o700)
            outputs = row["artifact_sha256"]
            names = ("lib.rlib", "lib.rmeta") if len(outputs) == 2 else ("executable",)
            for name, digest in zip(
                ("check.rmeta", *names),
                check[key]["artifact_sha256"] + outputs,
                strict=True,
            ):
                source = directory / digest
                if not stat.S_ISREG(source.lstat().st_mode):
                    raise ValueError("generation artifact changed")
                copy_artifact(
                    source,
                    target / name,
                    digest,
                    0o500 if name == "executable" else 0o400,
                    "generation artifact changed",
                )
                seen.add(digest)
            sync_directory(target)
        if seen != members:
            raise ValueError("incomplete generation restoration")
        copy_artifact(
            directory / "admission.json",
            stage / "admission.json",
            expected,
            0o400,
            "generation manifest changed during restoration",
        )
        sync_directory(stage)
        os.rename(stage, output)
    sync_directory(output.parent)
    return payload


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def retain_generation(store, payload, artifacts):
    """Publish independent bytes under one directory rename on a trusted local filesystem."""
    members = generation_members(payload)
    if artifacts.keys() != members:
        raise ValueError("replayed outputs differ from the generation inventory")
    identity = PAIR.fingerprint(payload)
    destination = store / identity
    store.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(store.lstat().st_mode):
        raise ValueError("invalid generation store")
    sync_directory(store.parent)
    if not os.path.lexists(destination):
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=store) as tmp:
            stage = Path(tmp)
            for digest in sorted(members):
                # Never share a writable inode with Cargo.
                copy_artifact(
                    artifacts[digest],
                    stage / digest,
                    digest,
                    0o400,
                    "artifact changed before generation publication",
                )
            with (stage / "admission.json").open("xb") as out:
                out.write(
                    json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
                )
                out.flush()
                os.fchmod(out.fileno(), 0o400)
                os.fsync(out.fileno())
            sync_directory(stage)
            try:
                os.rename(stage, destination)
            except OSError as exc:
                # Concurrent identical publishers converge on a complete
                # generation. Never silently accept a damaged winner.
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    sync_directory(store)
    verify_generation(store, identity)


def publish_workspace(output, summary, prior, *, store=None, artifacts=None):
    payload = admission_payload(summary)
    identity = PAIR.fingerprint(payload)
    if prior is not None:
        previous = PAIR.read_json(prior)
        if (
            previous.pop("admission_sha256", None) != identity
            or admission_digest(previous) != identity
            or summary["compiler"]["bluefe_dirty"]
        ):
            raise ValueError("workspace replay differs from the requested evidence")
    if store is not None:
        if prior is None or artifacts is None:
            raise ValueError("a generation requires independent workspace replay")
        retain_generation(store, payload, artifacts)
    # Publish exactly once. Failed writes leave no admission marker. Once
    # linked, retain the complete report even if directory sync fails.
    directory = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with tempfile.NamedTemporaryFile(dir=output, mode="w") as report:
            print(
                json.dumps(
                    dict(summary, admission_sha256=identity), sort_keys=True, indent=2
                ),
                file=report,
            )
            report.flush()
            os.fsync(report.fileno())
            os.link(
                Path(report.name).name,
                "verified-workspace.json",
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
        try:
            os.fsync(directory)
        except OSError as exc:
            raise OSError(
                f"workspace report linked but directory durability is unknown: {exc}"
            ) from exc
    finally:
        os.close(directory)


def verify_workspace(
    toolchain,
    manifest,
    output,
    *,
    sdk=None,
    source=None,
    revision=None,
    admit=None,
    store=None,
):
    """Verify a trusted workspace in a new target directory without running it."""
    compiler = compiler_identity(toolchain, sdk, source, revision)
    manifest = manifest.resolve(strict=True)
    output = output.resolve()
    cargo = toolchain / "bin/cargo"
    with tempfile.TemporaryDirectory(prefix="bluefe-workspace-") as tmp:
        env = PAIR.cargo_environment(toolchain, output)
        log = output / "proofs.jsonl"
        env.update(
            LUST_DAEMON_IDLE="120",
            LUST_DAEMON_SOCKET=str(Path(tmp) / "worker.sock"),
            LUSTR_PROOF_PATH=str(log),
            CARGO_ENCODED_RUSTFLAGS="--lustr-verify=pure",
        )
        args = ["--manifest-path", str(manifest)]
        platform = compiler["metadata_sdk"]["target"]
        discovery = PAIR.run(
            [
                cargo,
                "metadata",
                *args,
                "--frozen",
                "--format-version=1",
                "--filter-platform",
                platform,
            ],
            manifest.parent,
            env,
        )
        if discovery.returncode:
            raise ValueError(
                "frozen workspace discovery failed: " + discovery.stderr.strip()
            )
        metadata = json.loads(discovery.stdout)
        required = workspace_inventory(metadata)
        names = {name.replace("-", "_") for _, name, _ in required}
        jobs = 2 if len(names) == len(required) and len(names) > 1 else 1
        members = set(metadata["workspace_members"])
        workspace = Path(metadata["workspace_root"])
        targets = selected_targets(metadata, required, workspace)
        # Cargo omits a virtual root from packages. A member manifest can
        # still inherit settings from it in both phases.
        root_manifest = workspace / "Cargo.toml"
        manifests = {root_manifest, manifest}
        packages = {key[0] for key in required}
        manifests.update(
            Path(p["manifest_path"])
            for p in metadata["packages"]
            if p["id"] in packages
        )
        lockfile = workspace / "Cargo.lock"
        fingerprints = {path: PAIR.digest(path) for path in manifests | {lockfile}}
        sources = None
        phases = {}
        checked_artifacts = None
        capture = {} if store is not None else None
        for operation in ("check", "build"):
            log.write_text("")
            result, messages, record = PAIR.cargo_request(
                cargo,
                [operation, "--workspace", *args],
                manifest.parent,
                env,
                jobs=jobs,
            )
            (output / f"{operation}.stdout").write_text(result.stdout)
            (output / f"{operation}.stderr").write_text(result.stderr)
            if result.returncode:
                errors = [
                    m["message"]["message"]
                    for m in messages
                    if m.get("reason") == "compiler-message"
                    and m["message"]["level"] == "error"
                ]
                raise ValueError(
                    f"workspace {operation} rejected: "
                    + (errors[0] if errors else result.stderr.strip())
                )
            proofs = [PAIR.parse_json(line) for line in log.read_text().splitlines()]
            work = record
            crates = [p["crate"] for p in proofs]
            if jobs > 1:
                messages = align_workspace_artifacts(messages, proofs)
                work = dict(
                    record,
                    work=sorted(record["work"], key=lambda event: event["crate"]),
                )
                crates.sort()
            if not PAIR.native_work(work, crates, operation, False):
                raise ValueError(
                    "workspace dispatch did not agree with the proof inventory"
                )
            roots = verify_workspace_graph(
                operation, messages, proofs, required, capture=capture
            )
            bind_targets(messages, proofs, required, targets)
            observed = workspace_sources(
                Path(env["CARGO_TARGET_DIR"]), workspace, messages
            )
            if any(
                roots[key] != files[0][1] for key, (files, _, _) in observed.items()
            ):
                raise ValueError("proof does not match the selected source")
            current = roots, observed
            if (sources is not None and current != sources) or any(
                PAIR.digest(path) != value for path, value in fingerprints.items()
            ):
                raise ValueError("proof does not match the selected source")
            if compiler_identity(toolchain, sdk, source, revision) != compiler:
                raise ValueError(
                    "compiler or SDK changed during workspace verification"
                )
            sources = current
            # Do not export local paths or environment values in the report.
            for proof, (files, environment, features) in zip(
                proofs, observed.values(), strict=True
            ):
                bind_module_sources(proof, files, workspace)
                proof["source_files"] = len(files)
                proof["inputs_sha256"] = hashlib.sha256(
                    json.dumps(
                        [files, environment, features], separators=(",", ":")
                    ).encode()
                ).hexdigest()
            phases[operation] = dict(proofs=proofs, elapsed_ns=record["elapsed_ns"])
            if operation == "check":
                checked_artifacts = messages
        verify_workspace_graph(
            "check", checked_artifacts, phases["check"]["proofs"], required
        )
        manifest_inputs = sorted(
            (os.path.relpath(p, workspace), fingerprints[p]) for p in manifests
        )
        contract = workspace_contract(
            {
                op: {p["target_sha256"]: p for p in phase["proofs"]}
                for op, phase in phases.items()
            }
        )
        summary = dict(
            schema="bluefe-verified-workspace-v2",
            contract=contract,
            compiler=compiler,
            compiler_sha256=compiler["build"]["sha256"]["bin/lust-core"],
            cargo_fingerprints_sha256=cargo_fingerprints(
                Path(env["CARGO_TARGET_DIR"]), 2 * len(required)
            ),
            request=dict(
                target=platform,
                jobs=jobs,
                rustflags=env["CARGO_ENCODED_RUSTFLAGS"],
                frozen=True,
                workspace=True,
                manifest_sha256=PAIR.fingerprint(
                    [os.path.relpath(manifest, workspace), fingerprints[manifest]]
                ),
            ),
            workspace_targets=sum(key[0] in members for key in required),
            graph_targets=len(required),
            cargo_lock_sha256=fingerprints[lockfile],
            workspace_manifest_sha256=fingerprints[root_manifest],
            manifest_count=len(manifests),
            manifests_sha256=hashlib.sha256(
                json.dumps(manifest_inputs, separators=(",", ":")).encode()
            ).hexdigest(),
            phases=phases,
            backend_verified=False,
            tests_included=False,
        )
        publish_workspace(output, summary, admit, store=store, artifacts=capture)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", type=Path, help="independent SDK for the controls")
    parser.add_argument(
        "--lustr-source",
        type=Path,
        help="verify the clean Lustr checkout against the build receipt",
    )
    parser.add_argument("--lustr-revision", help="expected Lustr source commit")
    for name in ("toolchain", "output"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument(
        "--manifest-path",
        type=Path,
        help="verify a trusted Cargo workspace instead of the controls",
    )
    parser.add_argument(
        "--admit",
        type=Path,
        help="require fresh workspace replay to match this prior report",
    )
    parser.add_argument(
        "--generation-store",
        type=Path,
        help="retain outputs of an independently admitted replay",
    )
    parser.add_argument(
        "--verify-generation",
        metavar="TRUSTED_DIGEST",
        help="validate stored bytes against a trusted replay digest",
    )
    parser.add_argument(
        "--restore-to",
        type=Path,
        help="restore the pinned generation to a new directory",
    )
    args = parser.parse_args()
    if args.restore_to and args.verify_generation is None:
        parser.error("--restore-to requires --verify-generation")
    if args.verify_generation is not None:
        if not args.generation_store or any(
            (
                args.sdk,
                args.lustr_source,
                args.lustr_revision,
                args.toolchain,
                args.manifest_path,
                args.output,
                args.admit,
            )
        ):
            parser.error(
                "--verify-generation requires only --generation-store and the trusted digest"
            )
        try:
            if args.restore_to:
                restore_generation(
                    args.generation_store, args.verify_generation, args.restore_to
                )
            else:
                verify_generation(args.generation_store, args.verify_generation)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            parser.exit(1, f"blueFe generation validation failed: {exc}\n")
        print(f"Artifact bytes match admission {args.verify_generation}")
        return
    if not args.toolchain or not args.output:
        parser.error("--toolchain and --output are required for compilation")
    if args.generation_store and not args.admit:
        parser.error("--generation-store requires --admit for publication")
    if bool(args.lustr_source) != bool(args.lustr_revision):
        parser.error("--lustr-source and --lustr-revision must be supplied together")
    if args.admit and not args.manifest_path:
        parser.error("--admit requires --manifest-path")
    if not args.sdk and not args.manifest_path:
        parser.error("--sdk is required for differential controls")
    toolchain, sdk = args.toolchain.resolve(), args.sdk.resolve() if args.sdk else None
    inputs = dict(sdk=sdk, source=args.lustr_source, revision=args.lustr_revision)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        if args.manifest_path:
            verify_workspace(
                toolchain,
                args.manifest_path,
                args.output,
                admit=args.admit,
                store=args.generation_store,
                **inputs,
            )
            return
        compiler = compiler_identity(toolchain, **inputs)
        for kit, native in ((sdk, False), (toolchain, True)):
            exercise(kit, args.output, native=native)
            if compiler_identity(toolchain, **inputs) != compiler:
                raise ValueError("compiler or SDK changed during verification")
        result = dict(
            schema="bluefe-verification-controls-v1",
            compiler=compiler,
            records_sha256=PAIR.digest(args.output / "verification.jsonl"),
        )
        (args.output / "controls.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n"
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f"blueFe verification failed: {exc}\n")


if __name__ == "__main__":
    main()
