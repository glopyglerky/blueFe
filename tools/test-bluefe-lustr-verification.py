import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "verification", Path(__file__).with_name("bluefe-lustr-verification.py")
)
V = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(V)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.record = dict(
            lane="native",
            stage="print",
            operation="build",
            status=101,
            built=[],
            work=[],
            entries=[dict(engine="lust-failed", entry="daemon")],
            error_codes=[None],
            binary_sha256="saved",
        )
        self.messages = [
            dict(reason="compiler-artifact", target=dict(name="policy"), fresh=True),
            dict(
                reason="compiler-message",
                target=dict(name="client"),
                message=dict(level="error", message="verification"),
            ),
        ]

    def test_requires_one_native_rejection_and_preserved_output(self):
        V.validate(self.record, self.messages, "verification", False, "saved")
        for key, value in [
            ("entries", []),
            ("entries", self.record["entries"] * 2),
            ("entries", [dict(engine="lustr", entry="rust-complement")]),
            ("work", [dict(event="driver-denied")]),
            ("work", [dict(event="rust-driver")]),
            ("status", 0),
            ("built", ["client"]),
            ("binary_sha256", None),
            ("binary_sha256", "new"),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                V.validate(
                    dict(self.record, **{key: value}),
                    self.messages,
                    "verification",
                    False,
                    "saved",
                )

    def test_requires_verification_in_the_consumer_error(self):
        error = self.messages[-1]
        for field, update in [
            ("target", dict(name="policy")),
            ("message", dict(level="warning")),
            ("message", dict(message="unverified", rendered="verification")),
        ]:
            modified = dict(error, **{field: {**error[field], **update}})
            with self.subTest(update=update), self.assertRaises(ValueError):
                V.validate(
                    self.record,
                    [self.messages[0], modified],
                    "verification",
                    False,
                    "saved",
                )

    def test_rejected_provider_cannot_publish_or_blame_client(self):
        error = dict(
            reason="compiler-message",
            target=dict(name="policy"),
            message=dict(
                level="error", message="verification failed: sufficient balance"
            ),
        )
        V.validate(self.record, [error], "provider-verification", True, "saved")
        for messages in (
            self.messages,
            [self.messages[0], error],
            [dict(error, target=dict(name="client"))],
            [dict(error, message=dict(level="error", message="verification failed"))],
        ):
            with self.assertRaises(ValueError):
                V.validate(
                    self.record, messages, "provider-verification", True, "saved"
                )
        with self.assertRaises(ValueError):
            V.validate(self.record, [error], "provider-verification", False, "saved")

    def test_type_and_verification_rejections_are_distinct(self):
        self.record["error_codes"] = ["L0110"]
        with self.assertRaises(ValueError):
            V.validate(self.record, self.messages, "type", False, "saved")
        self.messages[-1]["message"]["message"] = "bool"
        V.validate(self.record, self.messages, "type", False, "saved")
        with self.assertRaises(ValueError):
            V.validate(self.record, self.messages, "verification", False, "saved")

    def test_noop_requires_fresh_artifacts_and_no_dispatch(self):
        record = dict(self.record, status=0, stage="noop", entries=[], error_codes=[])
        messages = [
            self.messages[0],
            dict(reason="compiler-artifact", target=dict(name="client"), fresh=True),
        ]
        V.validate(record, messages, "", False, "saved")
        for changed in (
            dict(entries=self.record["entries"]),
            dict(built=["client"]),
            dict(work=[dict(event="native")]),
        ):
            with self.assertRaises(ValueError):
                V.validate(dict(record, **changed), messages, "", False, "saved")
        with self.assertRaises(ValueError):
            V.validate(record, messages[:1], "", False, "saved")

    def test_native_check_is_isolated_and_retains_failure_evidence(self):
        result = subprocess.CompletedProcess(
            [], 0, stdout="", stderr="missing artifacts"
        )
        with (
            patch.dict(
                os.environ,
                RUSTFLAGS="host",
                CARGO_ENCODED_RUSTFLAGS="host",
                RUSTC_WRAPPER="host",
                LUST_DAEMON_SOCKET="host",
                LUST_CACHE_DIR="host",
                CARGO_TARGET_DIR="host",
            ),
            patch.object(V.PAIR, "run", return_value=result) as command,
            self.assertRaisesRegex(ValueError, "native/check/prime"),
        ):
            V.exercise(self.root, self.root, native=True)
        self.assertEqual((self.root / "failure.stderr").read_text(), result.stderr)
        self.assertIn(
            "failure", json.loads((self.root / "verification.jsonl").read_text())
        )
        self.assertEqual(
            command.call_args.args[0][:2], [self.root / "bin/cargo", "check"]
        )
        cwd, env = command.call_args.kwargs["cwd"], command.call_args.kwargs["env"]
        self.assertEqual(env["RUSTC"], str(self.root / "bin/rustc"))
        self.assertEqual(env["RUSTFLAGS"], "--lustr-verify=pure")
        self.assertEqual(env["LUSTR_DENY_RUST_DRIVER"], "1")
        self.assertNotIn("CARGO_ENCODED_RUSTFLAGS", env)
        self.assertNotIn("RUSTC_WRAPPER", env)
        for key in (
            "CARGO_TARGET_DIR",
            "CARGO_HOME",
            "LUST_DAEMON_SOCKET",
            "LUST_CACHE_DIR",
        ):
            self.assertTrue(Path(env[key]).is_relative_to(cwd))

    def test_installed_kit_must_be_driver_free(self):
        kit = self.root / "kit"
        (kit / "lib").mkdir(parents=True)
        (kit / "bin").mkdir()
        (kit / "bin/lustr").touch()
        (kit / "bin/rustc").symlink_to("lustr")
        (self.root / "bin").mkdir()
        (self.root / "bin/rustc").touch()
        receipt = kit / "lib/lustr-build.json"
        for driver in (True, None, 0):
            receipt.write_text(
                json.dumps(dict(schema="lustr-build-v1", rust_driver=driver))
            )
            with self.assertRaises(ValueError):
                V.require_native(kit, self.root)
        hashes = {}
        for name in V.PAIR.REQUIRED_COMPONENTS - {V.PAIR.HOST_COMPILER}:
            (kit / name).touch()
            hashes[name] = V.PAIR.digest(kit / name)
        receipt.write_text(
            json.dumps(dict(schema="lustr-build-v1", rust_driver=False, sha256=hashes))
        )
        V.require_native(kit, self.root)
        (kit / "bin/lust").write_text("modified")
        with self.assertRaises(ValueError):
            V.require_native(kit, self.root)
        (kit / "bin/lust").write_text("")
        (kit / "lib/librustc_driver-test.so").touch()
        with self.assertRaises(ValueError):
            V.require_native(kit, self.root)

    def test_proof_matches_successful_unit_and_bytes(self):
        output = self.root / "client"
        output.write_bytes(b"linked")
        message = dict(
            reason="compiler-artifact",
            target=dict(name="client"),
            filenames=[str(output)],
            fresh=False,
        )
        providers = {"build": ["a" * 64, "b" * 64]}
        edge = dict(
            archive_sha256=providers["build"][0],
            metadata_input_sha256=providers["build"][1],
        )
        proof = dict(
            root_source_sha256="c" * 64,
            dependencies=[edge],
            schema="lustr-purity-v1",
            scope="scalar-ir-total-pure",
            backend_verified=False,
            scalar_inputs=dict(local=0, imported=0, evaluator_verified=False),
            crate="client",
            mode="build",
            functions=1,
            blocks=2,
            checked=1,
            artifact_sha256=[V.PAIR.digest(output)],
        )
        record = dict(
            lane="native",
            built=["client"],
            operation="build",
            proofs=[proof],
            consumer_sha256="c" * 64,
        )
        V.validate_proofs(record, [message], providers)
        for changed in [
            [],
            [proof, proof],
            [dict(proof, crate="other")],
            [dict(proof, mode="check")],
            [dict(proof, scope="other")],
            [dict(proof, backend_verified=True)],
            [dict(proof, dependencies=[])],
            [dict(proof, root_source_sha256="f" * 64)],
            [dict(proof, dependencies=[dict(edge, archive_sha256="1" * 64)])],
            [dict(proof, dependencies=[dict(edge, metadata_input_sha256="2" * 64)])],
            [dict(proof, functions=0)],
            [dict(proof, blocks=0)],
        ]:
            with self.assertRaises(ValueError):
                V.validate_proofs(dict(record, proofs=changed), [message], providers)
        output.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            V.validate_proofs(record, [message], providers)

    def test_fresh_provider_must_still_match_proved_metadata_and_archive(self):
        archive = self.root / "libpolicy.rlib"
        metadata = archive.with_suffix(".rmeta")
        archive.write_bytes(b"archive")
        metadata.write_bytes(b"metadata")
        message = dict(
            reason="compiler-artifact",
            target=dict(name="policy"),
            filenames=[str(archive)],
            fresh=False,
        )
        proof = dict(
            root_source_sha256="c" * 64,
            dependencies=[],
            schema="lustr-purity-v1",
            scalar_inputs=dict(local=0, imported=0, evaluator_verified=False),
            scope="scalar-ir-total-pure",
            backend_verified=False,
            crate="policy",
            mode="build",
            functions=1,
            blocks=1,
            checked=1,
            artifact_sha256=list(map(V.PAIR.digest, (archive, metadata))),
        )
        record = dict(
            lane="native",
            built=["policy"],
            operation="build",
            proofs=[proof],
            provider_sha256="c" * 64,
        )
        providers = {}
        V.validate_proofs(record, [message], providers)
        fresh = [dict(message, fresh=True)]
        noop = dict(record, built=[], proofs=[])
        V.validate_proofs(noop, fresh, providers)
        with self.assertRaises(ValueError):
            V.validate_proofs(dict(noop, provider_sha256="d" * 64), fresh, providers)
        for path in (metadata, archive):
            with self.subTest(path=path):
                saved = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    V.validate_proofs(noop, fresh, providers)
                path.write_bytes(saved)

    def test_workspace_rejects_external_code_and_incomplete_coverage(self):
        target = dict(name="demo", kind=["bin"])

        def inventory(t):
            return dict(
                workspace_members=["demo"],
                packages=[dict(id="demo", targets=[t])],
                resolve=dict(nodes=[dict(id="demo", deps=[])]),
            )

        for unsupported in ("custom-build", "proc-macro", "cdylib"):
            with self.assertRaises(ValueError):
                V.workspace_inventory(inventory(dict(target, kind=[unsupported])))
        with self.assertRaises(ValueError):
            V.workspace_inventory(
                inventory(dict(target, **{"required-features": ["extra"]}))
            )
        required = V.workspace_inventory(inventory(target))
        with self.assertRaises(ValueError):
            V.verify_workspace_graph("check", [], [], required)

    def test_inventory_covers_reachable_dependencies_outside_the_workspace(self):
        def package(name, kind):
            return dict(id=name, targets=[dict(name=name, kind=[kind])])

        def node(name, *deps):
            return dict(
                id=name,
                deps=[dict(pkg=pkg, dep_kinds=[dict(kind=kind)]) for pkg, kind in deps],
            )

        metadata = dict(
            workspace_members=["client"],
            packages=[
                package("client", "bin"),
                package("relay", "lib"),
                package("gate", "lib"),
                package("testonly", "lib"),
            ],
            resolve=dict(
                nodes=[
                    node("client", ("relay", None), ("testonly", "dev")),
                    node("relay", ("gate", None)),
                    node("gate"),
                    node("testonly"),
                ]
            ),
        )
        inventory = V.workspace_inventory(metadata)
        self.assertEqual(
            inventory,
            {
                ("client", "client", ("bin",)): {"relay"},
                ("relay", "relay", ("lib",)): {"gate"},
                ("gate", "gate", ("lib",)): set(),
            },
        )

    def test_archive_pair_hashes_one_open_hardlink_and_validates_copies(self):
        archive = self.root / "libbudget.rlib"
        archive.write_bytes(b"archive")
        dep = self.root / "deps" / "libbudget-1.rlib"
        dep.parent.mkdir()
        os.link(archive, dep)
        meta = dep.with_suffix(".rmeta")
        meta.write_bytes(b"metadata")
        expected = [V.PAIR.digest(path) for path in (archive, meta)]
        digest = V.hashlib.file_digest
        with patch.object(V.hashlib, "file_digest", wraps=digest) as calls:
            V.verify_archive_pair([archive], "budget", expected)
            self.assertEqual(calls.call_count, 2)
        dep.unlink()
        dep.write_bytes(archive.read_bytes())
        with patch.object(V.hashlib, "file_digest", wraps=digest) as calls:
            V.verify_archive_pair([archive], "budget", expected)
            self.assertEqual(calls.call_count, 3)
        dep.write_bytes(b"incorrect")
        with self.assertRaisesRegex(ValueError, "metadata pair"):
            V.verify_archive_pair([archive], "budget", expected)
        dep.write_bytes(archive.read_bytes())
        meta.write_bytes(b"old")
        with self.assertRaisesRegex(ValueError, "metadata pair"):
            V.verify_archive_pair([archive], "budget", expected)

    def test_archive_pair_rejects_replacement_during_validation(self):
        archive = self.root / "libbudget.rlib"
        meta = archive.with_suffix(".rmeta")
        archive.write_bytes(b"archive")
        meta.write_bytes(b"metadata")
        expected = [V.PAIR.digest(path) for path in (archive, meta)]
        digest = V.PAIR.digest
        for changed in (archive, meta):

            def replace(path, changed=changed):
                value = digest(path)
                temp = self.root / "replacement"
                temp.write_bytes(changed.read_bytes())
                temp.replace(changed)
                return value

            with patch.object(V.PAIR, "digest", side_effect=replace):
                with self.assertRaisesRegex(ValueError, "changed during validation"):
                    V.verify_archive_pair([archive, meta], "budget", expected)
            V.verify_archive_pair([archive, meta], "budget", expected)

    def test_workspace_graph_joins_edges_to_prior_outputs(self):
        src = self.root / "src.rs"
        src.write_text("fn main() {}")
        metadata = self.root / "libpolicy.rmeta"
        metadata.write_text("provider")
        exe = self.root / "client.rmeta"
        exe.touch()
        messages, proofs = [], []
        for name, kind, output in [("policy", "lib", metadata), ("client", "bin", exe)]:
            messages.append(
                dict(
                    reason="compiler-artifact",
                    package_id=name,
                    target=dict(name=name, kind=[kind], src_path=str(src)),
                    filenames=[str(output)],
                    fresh=False,
                )
            )
            proofs.append(
                dict(
                    schema="lustr-purity-v1",
                    scope="scalar-ir-total-pure",
                    backend_verified=False,
                    scalar_inputs=dict(local=0, imported=0, evaluator_verified=False),
                    crate=name,
                    mode="check",
                    functions=1,
                    checked=1,
                    blocks=1,
                    root_source_sha256=V.PAIR.digest(src),
                    dependencies=[],
                    artifact_sha256=[V.PAIR.digest(output)],
                )
            )
        proofs[1]["dependencies"].append(
            dict(metadata_input_sha256=V.PAIR.digest(metadata), archive_sha256=None)
        )
        expected = {
            ("client", "client", ("bin",)): {"policy"},
            ("policy", "policy", ("lib",)): set(),
        }
        V.verify_workspace_graph("check", messages, proofs, expected)
        proofs[1]["scalar_inputs"]["imported"] = 1
        with self.assertRaisesRegex(ValueError, "scalar"):
            V.verify_workspace_graph("check", messages, proofs, expected)
        proofs[0]["scalar_inputs"]["local"] = 1
        V.verify_workspace_graph("check", messages, proofs, expected)
        proofs[1]["scalar_inputs"]["imported"] = 0
        aligned = V.align_workspace_artifacts(messages[::-1], proofs)
        self.assertEqual(aligned, messages)
        V.verify_workspace_graph("check", aligned, proofs, expected)
        reordered = V.align_workspace_artifacts(messages, proofs[::-1])
        with self.assertRaisesRegex(ValueError, "predecessor"):
            V.verify_workspace_graph("check", reordered, proofs[::-1], expected)
        for rows, receipts in [
            (messages, proofs[:-1]),
            (messages[:-1], proofs),
            (messages, proofs[:1] * 2),
            (messages[:1] * 2, proofs),
        ]:
            with self.assertRaises(ValueError):
                V.align_workspace_artifacts(rows, receipts)
        for rows, receipts in [
            (messages[::-1], proofs[::-1]),
            (messages, proofs[:-1]),
            ([dict(messages[0], fresh=True), messages[1]], proofs),
        ]:
            with self.assertRaises(ValueError):
                V.verify_workspace_graph("check", rows, receipts, expected)
        with self.assertRaisesRegex(ValueError, "omits"):
            V.verify_workspace_graph(
                "check",
                messages,
                [proofs[0], dict(proofs[1], dependencies=[])],
                expected,
            )
        with self.assertRaises(ValueError):
            V.verify_workspace_graph("check", messages * 2, proofs * 2, expected)
        other = dict(messages[0], package_id="other")
        with self.assertRaises(ValueError):
            V.verify_workspace_graph(
                "check",
                [messages[0], other, messages[1]],
                [proofs[0], proofs[0], proofs[1]],
                {**expected, ("other", "policy", ("lib",)): set()},
            )
        with self.assertRaises(ValueError):
            V.verify_workspace_graph(
                "check", messages, proofs, {key: set() for key in expected}
            )
        repeated = dict(proofs[1], dependencies=proofs[1]["dependencies"] * 2)
        with self.assertRaises(ValueError):
            V.verify_workspace_graph("check", messages, [proofs[0], repeated], expected)
        proofs[1]["dependencies"][0]["metadata_input_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            V.verify_workspace_graph("check", messages, proofs, expected)

    def sample_generation(self):
        artifacts = {}
        for label in ("checked", "archive", "metadata"):
            path = self.root / label
            path.write_bytes(label.encode())
            artifacts[V.PAIR.digest(path)] = path
        checked, archive, metadata = artifacts

        def phase(op, outputs):
            row = dict(
                schema="lustr-purity-v1",
                scope="scalar-ir-total-pure",
                backend_verified=False,
                scalar_inputs=dict(local=0, imported=0, evaluator_verified=False),
                target_sha256="a" * 64,
                dependency_targets=[],
                artifact_sha256=outputs,
                dependencies=[],
                crate="provider",
                root_source_sha256="1" * 64,
                inputs_sha256="2" * 64,
                profile_sha256="3" * 64,
                source_files=1,
                mode=op,
                functions=1,
                blocks=1,
                checked=1,
            )
            return dict(proofs=[row], elapsed_ns=10)

        report = dict(
            schema="bluefe-verified-workspace-v2",
            contract="scalar-ir-total-pure",
            compiler=dict(
                bluefe_dirty=False,
                bluefe_commit="a" * 40,
                bluefe_tree="b" * 40,
                build=dict(
                    schema="lustr-build-v1",
                    source_commit="c" * 40,
                    source_tree="d" * 40,
                    rust_source="e" * 40,
                    rust_driver=False,
                    sha256={"bin/lust-core": "4" * 64},
                ),
                metadata_sdk=dict(
                    target="x86_64-unknown-linux-gnu", rust_revision="e" * 40
                ),
                runner_sha256="5" * 64,
                pairing_script_sha256="6" * 64,
                build_receipt_sha256="7" * 64,
                runtime_sha256={"host/ar": "f" * 64},
            ),
            compiler_sha256="4" * 64,
            request=dict(
                target="x86_64-unknown-linux-gnu",
                frozen=True,
                workspace=True,
                jobs=1,
                rustflags="--lustr-verify=pure",
                manifest_sha256="8" * 64,
            ),
            workspace_targets=1,
            tests_included=False,
            cargo_lock_sha256="9" * 64,
            workspace_manifest_sha256="a" * 64,
            manifest_count=1,
            manifests_sha256="b" * 64,
            cargo_fingerprints_sha256="c" * 64,
            graph_targets=1,
            backend_verified=False,
            phases=dict(
                check=phase("check", [checked]),
                build=phase("build", [archive, metadata]),
            ),
        )
        return report, artifacts, self.root / "generations"

    def test_recovery_requires_bound_toolchain_request_and_phase_identities(self):
        report, artifacts, store = self.sample_generation()
        original = V.admission_payload(report)
        for keys, value in [
            (("graph_targets",), True),
            (("workspace_targets",), 2),
            (("manifest_count",), 0),
            (("tests_included",), True),
            (("compiler_sha256",), "f" * 64),
            (("compiler", "metadata_sdk", "rust_revision"), "f" * 40),
            (("compiler", "build", "source_tree"), "bad"),
            (("compiler", "runtime_sha256"), {}),
            (("request", "target"), "another-host"),
            (("request", "jobs"), True),
            (("request", "rustflags"), ""),
            (("cargo_lock_sha256",), "bad"),
            (("phases", "build", "a" * 64, "profile_sha256"), "a" * 64),
        ]:
            changed = json.loads(json.dumps(original))
            obj = changed
            for key in keys[:-1]:
                obj = obj[key]
            obj[keys[-1]] = value
            with self.subTest(path=keys), self.assertRaises(ValueError):
                V.generation_members(changed)
        for field in ["root_source_sha256", "inputs_sha256", "profile_sha256"]:
            changed = json.loads(json.dumps(original))
            for phase in changed["phases"].values():
                phase["a" * 64][field] = "invalid"
            with self.subTest(field=field), self.assertRaises(ValueError):
                V.retain_generation(store, changed, artifacts)
        self.assertFalse(store.exists())

    def test_scalar_inventory_requires_typed_counts_and_excludes_evaluator_claims(self):
        report, _, _ = self.sample_generation()
        row = report["phases"]["check"]["proofs"][0]
        inputs = row.pop("scalar_inputs")
        with self.assertRaisesRegex(ValueError, "scalar"):
            V.proof_outputs(row, "check", True)
        for invalid in (
            None,
            [],
            {},
            dict(inputs, evaluator_verified=True),
            dict(inputs, evaluator_verified=0),
            dict(inputs, imported=False),
            dict(inputs, imported=-1),
            dict(inputs, local=True),
            dict(inputs, local=1.0),
            dict(inputs, local=-1),
            dict(inputs, extra=0),
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(ValueError, "scalar"),
            ):
                V.proof_outputs(dict(row, scalar_inputs=invalid), "check", True)

    def test_scalar_inventory_must_match_across_phases_and_have_verified_origins(self):
        report, artifacts, store = self.sample_generation()
        checked, built = [
            report["phases"][op]["proofs"][0]["scalar_inputs"]
            for op in ("check", "build")
        ]
        checked["local"] = 1
        with self.assertRaisesRegex(ValueError, "inventory"):
            V.retain_generation(store, V.admission_payload(report), artifacts)
        self.assertFalse(store.exists())
        built["local"] = 1
        self.assertEqual(
            V.generation_members(V.admission_payload(report)), set(artifacts)
        )
        checked["imported"] = built["imported"] = 1
        with self.assertRaisesRegex(ValueError, "scalar"):
            V.retain_generation(store, V.admission_payload(report), artifacts)
        self.assertFalse(store.exists())

    def test_diamond_counts_only_distinct_reachable_scalar_definitions(self):
        providers, inventory = {}, {}

        def bind(owner, local, imported, *deps):
            edges = [
                dict(metadata_input_sha256=dep, archive_sha256=None) for dep in deps
            ]
            row = dict(
                dependencies=edges,
                scalar_inputs=dict(
                    local=local, imported=imported, evaluator_verified=False
                ),
            )
            V.bind_provider(
                "check", row, owner, True, [owner], set(deps), providers, inventory
            )

        bind("base", 1, 0)
        bind("unrelated", 3, 0)
        bind("left", 0, 1, "base")
        bind("right", 0, 1, "base")
        with self.assertRaisesRegex(ValueError, "scalar"):
            bind("top", 1, 2, "left", "right")
        bind("top", 1, 1, "left", "right")

    def test_generation_checks_coverage_across_fresh_and_retained_phases(self):
        report, artifacts, _ = self.sample_generation()
        row = report["phases"]["build"]["proofs"][0]
        row["checked"] = 0
        self.assertEqual(
            V.generation_members(V.admission_payload(report)), set(artifacts)
        )
        for change in (
            dict(functions=2, blocks=2),
            dict(blocks=2),
            dict(checked=2),
            dict(checked=True),
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "inventory|malformed"),
            ):
                report["phases"]["build"]["proofs"][0] = dict(row, **change)
                V.generation_members(V.admission_payload(report))

    def test_generic_transfers_are_explicit_and_linear(self):
        report, artifacts, _ = self.sample_generation()
        report["contract"] = V.TRANSFER_SCOPE
        for phase in report["phases"].values():
            phase["proofs"][0].update(
                schema="lustr-purity-v2",
                scope=V.TRANSFER_SCOPE,
                linear_transfers=[dict(name="pair", inputs=2, moves=[1, 0])],
            )
        self.assertEqual(
            V.generation_members(V.admission_payload(report)), set(artifacts)
        )
        row = report["phases"]["build"]["proofs"][0]
        for slots in (
            [1, 1],
            [0, 0],
            [0, 2],
            [0],
            [False, 1],
            [0, 1.0],
            [-1, 0],
            [0, 1, 2],
        ):
            row["linear_transfers"][0]["moves"] = slots
            with self.assertRaisesRegex(ValueError, "witness"):
                V.proof_outputs(row, "build", True)
        row["linear_transfers"][0]["moves"] = [0, 1]
        with self.assertRaisesRegex(ValueError, "changed between"):
            V.generation_members(V.admission_payload(report))
        with self.assertRaisesRegex(ValueError, "scope"):
            V.proof_outputs(row, "build", False)
        row["linear_transfers"][0]["moves"] = [1, 0]
        report["contract"] = V.SCALAR_SCOPE
        with self.assertRaisesRegex(ValueError, "scope"):
            V.generation_members(V.admission_payload(report))
        row.update(schema="lustr-purity-v1", scope=V.SCALAR_SCOPE)
        with self.assertRaisesRegex(ValueError, "scalar"):
            V.proof_outputs(row, "build", True)

    def test_field_transfers_bind_one_receiver_and_every_field(self):
        report, artifacts, _ = self.sample_generation()
        report["contract"] = V.TRANSFER_SCOPE
        fields = dict(name="Joint::take", inputs=1, receiver_fields=2, moves=[1, 0])
        create = dict(name="Joint::new", inputs=2, moves=[0, 1])
        for phase in report["phases"].values():
            phase["proofs"][0].update(
                schema="lustr-purity-v3",
                scope=V.TRANSFER_SCOPE,
                functions=2,
                blocks=2,
                linear_transfers=[create.copy(), fields.copy()],
            )
        self.assertEqual(
            V.generation_members(V.admission_payload(report)), set(artifacts)
        )
        row = report["phases"]["build"]["proofs"][0]
        for mutation in (
            dict(inputs=2),
            dict(inputs=True),
            dict(receiver_fields=True, moves=[0]),
            dict(receiver_fields=0, moves=[]),
            dict(receiver_fields=65, moves=list(range(65))),
            dict(moves=[1, 1]),
            dict(moves=[1]),
            dict(moves=[True, 0]),
            dict(moves=[0, 2]),
            dict(name="take"),
            dict(name="module::take"),
            dict(assumed=True),
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(
                    dict(row, linear_transfers=[create, dict(fields, **mutation)]),
                    "build",
                    True,
                )
        for invalid in (
            dict(row, schema="lustr-purity-v2"),
            dict(row, linear_transfers=[create]),
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(invalid, "build", True)
        row["linear_transfers"][1]["moves"] = [0, 1]
        with self.assertRaisesRegex(ValueError, "changed between"):
            V.generation_members(V.admission_payload(report))

    def test_generic_transfer_inventory_requires_distinct_bounded_definitions(self):
        report, _, _ = self.sample_generation()
        row = report["phases"]["check"]["proofs"][0]
        row.update(
            schema="lustr-purity-v2", scope=V.TRANSFER_SCOPE, functions=2, blocks=2
        )
        valid = dict(name="pair", inputs=2, moves=[1, 0])
        for items in (
            [],
            [valid, valid],
            [dict(valid, inputs=True)],
            [dict(valid, inputs=0, moves=[])],
            [dict(valid, inputs=65, moves=list(range(65)))],
            [dict(valid, assumed=True)],
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(dict(row, linear_transfers=items), "check", True)

    def test_associated_transfer_distinguishes_owner_from_module(self):
        report, _, _ = self.sample_generation()
        row = report["phases"]["check"]["proofs"][0]
        left = dict(name="Offer::pair", inputs=2, moves=[1, 0])
        right = dict(left, name="Grant::pair", moves=[0, 1])
        row.update(
            schema="lustr-purity-v2",
            scope=V.TRANSFER_SCOPE,
            functions=2,
            blocks=2,
            linear_transfers=[left, right],
        )
        V.proof_outputs(row, "check", True)
        for name in (
            "Offer::pair",
            "offer::pair",
            "Offer::Grant::pair",
            "Offer::",
            "Offer::Pair",
            "store::Grant::pair",
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(
                    dict(row, linear_transfers=[left, dict(right, name=name)]),
                    "check",
                    True,
                )
        row.update(source_files=2, module_sources_sha256="a" * 64)
        right["name"] = "store::Grant::pair"
        V.proof_outputs(row, "check", True)
        left["name"] = "network::Offer::pair"
        with self.assertRaisesRegex(ValueError, "module"):
            V.proof_outputs(row, "check", True)

    def test_transfer_identity_uses_the_defining_module_and_bound_sources(self):
        report, _, _ = self.sample_generation()
        row = report["phases"]["check"]["proofs"][0]
        left = dict(name="storage::carry", inputs=1, moves=[0])
        right = dict(left, name="compute::carry")
        row.update(
            schema="lustr-purity-v2",
            scope=V.TRANSFER_SCOPE,
            functions=2,
            blocks=2,
            linear_transfers=[left, right],
        )
        with self.assertRaisesRegex(ValueError, "module"):
            V.proof_outputs(row, "check", True)
        row.update(source_files=3, module_sources_sha256="a" * 64)
        V.proof_outputs(row, "check", True)
        for name in (
            "storage::carry",
            "::carry",
            "data::inner::carry",
            "storage::",
            "../carry",
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(
                    dict(row, linear_transfers=[left, dict(right, name=name)]),
                    "check",
                    True,
                )
        for changes in (
            dict(source_files=2),
            dict(module_sources=[]),
            dict(module_sources_sha256="!"),
        ):
            with self.assertRaises(ValueError):
                V.proof_outputs(dict(row, **changes), "check", True)
        with self.assertRaisesRegex(ValueError, "prebound"):
            V.bind_module_sources(row, [("src/lib.rs", "a" * 64)], self.root)

    def test_durable_generation_rejects_inconsistent_module_snapshots(self):
        report, _, _ = self.sample_generation()
        for op in ("check", "build"):
            report["phases"][op]["proofs"][0].update(
                source_files=2, module_sources_sha256="a" * 64
            )
        V.generation_members(V.admission_payload(report))
        entry = report["phases"]["build"]["proofs"][0]
        for digest in (None, "b" * 64, "a" * 63):
            entry["module_sources_sha256"] = digest
            with self.assertRaisesRegex(ValueError, "module"):
                V.generation_members(V.admission_payload(report))

    def test_generation_requires_replay_and_independent_files(self):
        report, artifacts, store = self.sample_generation()
        identity = V.admission_digest(report)
        prior = self.root / "prior"
        with self.assertRaisesRegex(ValueError, "requires independent"):
            V.publish_workspace(
                self.root, report, None, store=store, artifacts=artifacts
            )
        prior.write_text(json.dumps(dict(report, admission_sha256="0" * 64)))
        with self.assertRaisesRegex(ValueError, "replay differs"):
            V.publish_workspace(
                self.root, report, prior, store=store, artifacts=artifacts
            )
        self.assertFalse(store.exists())
        prior.write_text(json.dumps(dict(report, admission_sha256=identity)))
        V.publish_workspace(self.root, report, prior, store=store, artifacts=artifacts)
        for digest, original in artifacts.items():
            self.assertFalse(original.samefile(store / identity / digest))
            original.write_text("changed")
        self.assertEqual(
            V.verify_generation(store, identity), V.admission_payload(report)
        )
        with self.assertRaises(ValueError):
            V.verify_generation(store, "../untrusted")
        manifest = store / identity / "admission.json"
        manifest.chmod(0o600)
        manifest.write_text("{}")
        with self.assertRaisesRegex(ValueError, "trusted admission"):
            V.verify_generation(store, identity)

    def test_generation_rejects_partial_changed_and_linked_outputs(self):
        report, artifacts, store = self.sample_generation()
        identity = V.admission_digest(report)
        payload = V.admission_payload(report)
        with self.assertRaisesRegex(ValueError, "inventory"):
            V.retain_generation(store, payload, {})
        key = next(iter(artifacts))
        with self.assertRaisesRegex(ValueError, "changed before"):
            V.retain_generation(
                store, payload, dict(artifacts, **{key: self.root / "metadata"})
            )
        with patch.object(V.os, "rename", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                V.retain_generation(store, payload, artifacts)
        self.assertEqual(list(store.iterdir()), [])
        V.retain_generation(store, payload, artifacts)
        directory = store / identity
        member = directory / key
        member.unlink()
        with self.assertRaisesRegex(ValueError, "inventory"):
            V.verify_generation(store, identity)
        member.symlink_to(artifacts[key])
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            V.verify_generation(store, identity)
        member.unlink()
        member.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            V.retain_generation(store, payload, artifacts)
        self.assertEqual(member.read_bytes(), b"corrupt")

    def test_recovery_validates_bytes_while_copying_and_publishes_all_or_nothing(self):
        report, artifacts, store = self.sample_generation()
        identity = V.admission_digest(report)
        payload = V.admission_payload(report)
        V.retain_generation(store, payload, artifacts)
        output = self.root / "fresh"
        with patch.object(V.os, "rename", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                V.restore_generation(store, identity, output)
        self.assertFalse(output.exists())
        self.assertFalse(list(self.root.glob(".restoring-*")))
        with self.assertRaisesRegex(ValueError, "modify"):
            V.restore_generation(store, identity, store / "bad")
        copy = V.copy_artifact

        def change_after_read(source, *args):
            if source.name == next(iter(artifacts)):
                source.chmod(0o600)
                source.write_bytes(b"changed")
            copy(source, *args)

        with patch.object(V, "copy_artifact", side_effect=change_after_read):
            with self.assertRaisesRegex(ValueError, "artifact changed"):
                V.restore_generation(store, identity, output)
        self.assertFalse(output.exists())

    def test_recover_library_and_executable_after_independent_replay(self):
        report, artifacts, store = self.sample_generation()
        binary = self.root / "program"
        binary.write_bytes(b"program contents")
        digest = V.PAIR.digest(binary)
        artifacts[digest] = binary
        report["graph_targets"] = 2
        for operation, phase in report["phases"].items():
            library = phase["proofs"][0]
            outputs = library["artifact_sha256"]
            edge = dict(
                metadata_input_sha256=outputs[-1],
                archive_sha256=outputs[0] if operation == "build" else None,
            )
            phase["proofs"].append(
                dict(
                    library,
                    crate="client",
                    target_sha256="b" * 64,
                    dependency_targets=[library["target_sha256"]],
                    dependencies=[edge],
                    artifact_sha256=[digest],
                )
            )
        payload = V.admission_payload(report)
        identity = V.admission_digest(report)
        V.retain_generation(store, payload, artifacts)
        output = self.root / "fresh"
        V.restore_generation(store, identity, output)
        self.assertEqual(V.PAIR.digest(output / "admission.json"), identity)
        for path in output.glob("*/*"):
            original = artifacts[V.PAIR.digest(path)]
            self.assertFalse(path.samefile(original))
            self.assertFalse(path.samefile(store / identity / V.PAIR.digest(original)))
            self.assertEqual(
                stat.S_IMODE(path.stat().st_mode),
                0o500 if path.name == "executable" else 0o400,
            )
        self.assertEqual(
            (output / ("b" * 64) / "executable").read_bytes(), binary.read_bytes()
        )
        self.assertEqual((output / ("a" * 64) / "lib.rlib").read_bytes(), b"archive")
        self.assertEqual((output / ("a" * 64) / "lib.rmeta").read_bytes(), b"metadata")
        self.assertEqual((output / ("a" * 64) / "check.rmeta").read_bytes(), b"checked")
        with self.assertRaises(FileExistsError):
            V.restore_generation(store, identity, output)
        row = payload["phases"]["build"]["b" * 64]
        row["dependencies"][0]["archive_sha256"] = digest
        with self.assertRaisesRegex(ValueError, "verified predecessor"):
            V.generation_members(payload)
        row["dependency_targets"] = []
        with self.assertRaisesRegex(ValueError, "generation target"):
            V.generation_members(payload)
        for phase in payload["phases"].values():
            phase["a" * 64]["dependency_targets"] = ["b" * 64]
            phase["b" * 64]["dependency_targets"] = ["a" * 64]
        with self.assertRaisesRegex(ValueError, "cycle"):
            V.generation_members(payload)

    def test_generation_concurrent_replay_and_postcommit_recovery(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        report, artifacts, store = self.sample_generation()
        identity = V.admission_digest(report)
        payload = V.admission_payload(report)
        original = os.rename
        barrier = Barrier(2, timeout=10)

        def concurrent(*args):
            barrier.wait()
            original(*args)

        with (
            patch.object(V.os, "rename", side_effect=concurrent),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            futures = [
                workers.submit(V.retain_generation, store, payload, artifacts)
                for _ in range(2)
            ]
            for future in futures:
                future.result()
        self.assertEqual(list(store.iterdir()), [store / identity])
        self.assertEqual(V.verify_generation(store, identity), payload)
        fresh = self.root / "fresh"
        sync = V.sync_directory

        def interrupted(path):
            if path == fresh:
                raise OSError("directory sync failed")
            sync(path)

        with patch.object(V, "sync_directory", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "directory sync failed"):
                V.retain_generation(fresh, payload, artifacts)
        V.retain_generation(fresh, payload, artifacts)
        self.assertEqual(V.verify_generation(fresh, identity), payload)

    def test_admission_replays_all_targets_and_rejects_stale_claims(self):
        first = dict(
            target_sha256="a",
            dependency_targets=[],
            inputs_sha256="src",
            artifact_sha256=["out"],
        )
        second = dict(
            target_sha256="b",
            dependency_targets=["a"],
            inputs_sha256="client",
            checked=1,
        )
        independent = dict(target_sha256="c", dependency_targets=[])
        phase = dict(proofs=[first, second, independent], elapsed_ns=1)
        summary = dict(
            compiler=dict(bluefe_dirty=False, library="one"),
            request=dict(rustflags="pure"),
            phases=dict(check=phase, build=phase),
        )
        prior = self.root / "previous.json"
        identity = V.admission_digest(summary)

        def candidate(previous, digest=identity):
            prior.write_text(json.dumps(dict(previous, admission_sha256=digest)))

        reordered = dict(phase, elapsed_ns=50, proofs=[independent, first, second])
        candidate(dict(summary, phases=dict(check=reordered, build=phase)))
        V.publish_workspace(self.root, summary, prior)
        published = self.root / "verified-workspace.json"
        self.assertEqual(V.PAIR.read_json(published)["admission_sha256"], identity)
        with self.assertRaises(FileExistsError):
            V.publish_workspace(self.root, summary, prior)
        published.unlink()
        for changed in [
            dict(summary, compiler=dict(bluefe_dirty=False, library="other")),
            dict(summary, request=dict(rustflags="other")),
            dict(summary, phases=dict(build=phase)),
        ]:
            candidate(changed, V.admission_digest(changed))
            with self.assertRaises(ValueError):
                V.publish_workspace(self.root, summary, prior)
        for rows in (
            [second, first],
            [first, second, first],
            [first, dict(second, checked=0), independent],
            [dict(first, inputs_sha256="old"), second, independent],
            [dict(first, artifact_sha256=["old"]), second, independent],
            [first, dict(second, dependency_targets=[]), independent],
        ):
            candidate(
                dict(summary, phases=dict(check=dict(phase, proofs=rows), build=phase))
            )
            with self.assertRaises(ValueError):
                V.publish_workspace(self.root, summary, prior)
        candidate(summary)
        prior.write_text('{"admission_sha256": "stale",' + prior.read_text()[1:])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            V.publish_workspace(self.root, summary, prior)
        self.assertFalse(published.exists())

    @unittest.skipUnless(
        hasattr(os, "O_DIRECTORY"),
        "workspace publication requires POSIX directory descriptors",
    )
    def test_workspace_publication_syncs_before_and_after_commit(self):
        summary = dict(compiler=dict(bluefe_dirty=False), phases={})
        final = self.root / "verified-workspace.json"
        calls = []
        sync = os.fsync

        def observe(fd):
            calls.append((stat.S_ISDIR(os.fstat(fd).st_mode), final.exists()))
            sync(fd)

        with patch.object(V.os, "fsync", side_effect=observe):
            V.publish_workspace(self.root, summary, None)
        self.assertEqual(calls, [(False, False), (True, True)])
        before = final.read_bytes()
        with self.assertRaises(FileExistsError):
            V.publish_workspace(self.root, dict(summary, second=True), None)
        self.assertEqual(final.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [final])

    @unittest.skipUnless(
        hasattr(os, "O_DIRECTORY"),
        "workspace publication requires POSIX directory descriptors",
    )
    def test_workspace_publication_reports_the_exact_failure_boundary(self):
        summary = dict(compiler=dict(bluefe_dirty=False), phases={})
        final = self.root / "verified-workspace.json"
        with patch.object(V.os, "fsync", side_effect=OSError("file sync")):
            with self.assertRaisesRegex(OSError, "file sync"):
                V.publish_workspace(self.root, summary, None)
        self.assertEqual(list(self.root.iterdir()), [])
        with patch.object(V.os, "fsync", side_effect=[None, OSError("dir sync")]):
            with self.assertRaisesRegex(OSError, "durability is unknown"):
                V.publish_workspace(self.root, summary, None)
        self.assertEqual(list(self.root.iterdir()), [final])
        self.assertEqual(
            V.PAIR.read_json(final)["admission_sha256"], V.admission_digest(summary)
        )

    def test_cargo_fingerprints_bind_flags_and_profile(self):
        directory = self.root / "unit/fingerprint"
        directory.mkdir(parents=True)
        path = directory / "lib-unit.json"

        def write(flags, profile=1, target=0):
            path.write_text(
                json.dumps(dict(rustflags=flags, compile_kind=target, profile=profile))
            )

        pure = ["--lustr-verify=pure"]
        write(pure)
        expected = V.cargo_fingerprints(self.root, 1)
        write(pure, profile=2)
        self.assertNotEqual(expected, V.cargo_fingerprints(self.root, 1))
        for flags, target in (([], 0), (pure, 1), (pure + ["--cfg=stale"], 0)):
            write(flags, target=target)
            with self.assertRaises(ValueError):
                V.cargo_fingerprints(self.root, 1)
        path.unlink()
        with self.assertRaises(ValueError):
            V.cargo_fingerprints(self.root, 1)

    def test_cargo_target_identity_includes_version_and_source(self):
        target = dict(name="app", kind=["bin"], src_path=str(self.root / "app.rs"))
        package = dict(
            id="app",
            name="app",
            version="1.2.3",
            source=None,
            targets=[target],
            manifest_path=str(self.root / "Cargo.toml"),
        )
        required = {("app", "app", ("bin",)): set()}

        def select(pkg):
            return V.selected_targets(dict(packages=[pkg]), required, self.root)

        selected = select(package)
        self.assertNotEqual(selected, select(dict(package, version="1.2.2")))
        artifact = dict(
            reason="compiler-artifact",
            package_id="app",
            target=target,
            profile={},
            manifest_path=package["manifest_path"],
        )
        V.bind_targets([artifact], [{}], required, selected)
        for stale in (
            dict(artifact, manifest_path="elsewhere"),
            dict(artifact, target=dict(target, src_path="old")),
        ):
            with self.assertRaises(ValueError):
                V.bind_targets([stale], [{}], required, selected)

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_stale_installed_metadata_is_rejected_before_cargo(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        metadata = self.root / "lib/lustr-metadata"
        metadata.mkdir(parents=True)
        installed = tc / "lib/lustr-metadata"
        for name in (
            "sdk-receipt.json",
            "standard-sdk-receipt.json",
            "artifact-tools.json",
        ):
            (metadata / name).write_bytes((installed / name).read_bytes())
        revision = V.PAIR.read_json(installed / "sdk-receipt.json")["rust_revision"]
        with patch.object(V.PAIR, "run") as run:
            for name, field, stale in (
                ("sdk-receipt.json", "rust_revision", "f" * 40),
                ("standard-sdk-receipt.json", "metadata_version", 11),
                ("artifact-tools.json", "target", "x86_64-apple-darwin"),
            ):
                path = metadata / name
                data = V.PAIR.read_json(path)
                data[field] = stale
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "installed metadata receipt"):
                    V.PAIR.metadata_identity(revision, toolchain=self.root)
                path.write_bytes((installed / name).read_bytes())
            run.assert_not_called()

    def test_mismatched_lustr_commit_or_tree_cannot_satisfy_verification(self):
        receipt = dict(
            source_commit="a" * 40, source_tree="b" * 40, rust_source="c" * 40
        )
        with (
            patch.object(V, "require_native", return_value=receipt),
            patch.object(V.PAIR, "lustr_tree", return_value="d" * 40),
        ):
            for revision in ("a" * 40, "e" * 40):
                with self.assertRaisesRegex(ValueError, "Lustr source differs"):
                    V.compiler_identity(self.root, source=self.root, revision=revision)

    def test_module_records_must_match_order_paths_and_actual_source_bytes(self):
        root = [("crate/lib.rs", "c" * 64)]
        files = root + [
            ("crate/child file.rs", "a" * 64),
            ("crate/nested.rs", "b" * 64),
        ]
        child = dict(file=1, path=str(self.root / files[1][0]), sha256=files[1][1])
        nested = dict(file=3, path=files[2][0], sha256=files[2][1])
        proof = dict(module_sources=[child, nested])
        V.bind_module_sources(proof, files, self.root)
        self.assertEqual(set(proof), {"module_sources_sha256"})
        equivalent = dict(module_sources=[dict(child, path=files[1][0]), nested])
        V.bind_module_sources(equivalent, files, self.root)
        self.assertEqual(proof, equivalent)
        for records in [
            None,
            [],
            [child],
            [nested, child],
            [child, child],
            [child, nested, nested],
            [dict(child, file=True), nested],
            [child, dict(nested, file=1)],
            [dict(child, path=files[2][0]), nested],
            [dict(child, sha256="f" * 64), nested],
            [dict(child, extra="stale"), nested],
        ]:
            with (
                self.subTest(records=records),
                self.assertRaisesRegex(ValueError, "selected source"),
            ):
                V.bind_module_sources(dict(module_sources=records), files, self.root)
        with self.assertRaisesRegex(ValueError, "selected source"):
            V.bind_module_sources({}, files, self.root)
        with self.assertRaisesRegex(ValueError, "selected source"):
            V.bind_module_sources(dict(module_sources=[child]), root, self.root)
        V.bind_module_sources({}, root, self.root)

    def test_source_inventory_checks_all_rules_and_tracks_expansion_inputs(self):
        target = self.root / "target"
        target.mkdir()
        source = self.root / "main.rs"
        source.write_text("fn main() {}")
        side = self.root / "child file.rs"
        side.write_text("fn run() {}")
        output = target / "libapp.rmeta"
        output.write_bytes(b"metadata")
        depfile = target / "app.d"
        messages = [
            dict(
                reason="compiler-artifact",
                package_id="app",
                features=["example"],
                target=dict(kind=["bin"], name="app", src_path=str(source)),
                filenames=[str(output)],
            )
        ]
        files = r"main.rs child\ file.rs"
        rule = (
            f"{depfile}: {files}\n\n{output}: {files}\n\n"
            "main.rs:\nchild\\ file.rs:\n\n# env-dep:PROFILE=alpha\n"
        )
        depfile.write_text(rule)
        snapshot = V.workspace_sources(target, self.root, messages)
        side.write_text("fn run() { let _ = 1; }")
        changed = V.workspace_sources(target, self.root, messages)
        self.assertNotEqual(snapshot, changed)
        depfile.write_text(rule.replace("alpha", "beta"))
        self.assertNotEqual(changed, V.workspace_sources(target, self.root, messages))
        for invalid in (
            rule.replace("child\\ file.rs:\n", ""),
            rule.replace(files, "main.rs", 1),
            rule.replace(str(output), str(depfile)),
            "",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                depfile.write_text(invalid)
                V.workspace_sources(target, self.root, messages)

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_ambiguous_native_scalar_input_log_cannot_publish(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            '[package]\nname="limits"\nversion="0.1.0"\nedition="2024"\n[workspace]\n'
        )
        (self.root / "src").mkdir()
        (self.root / "src/lib.rs").write_text(
            "#![no_std]\npub const MAX: u32 = 20;\npub fn fits(n: u32) -> bool { n <= MAX }\n"
        )
        env = V.PAIR.cargo_environment(tc, self.root)
        result = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        original = V.PAIR.cargo_request
        output = self.root / "ambiguous"
        output.mkdir()

        def duplicate_claim(*args, **kwargs):
            result = original(*args, **kwargs)
            log = output / "proofs.jsonl"
            proof = log.read_text()
            self.assertIn('"evaluator_verified":false', proof)
            log.write_text(
                proof.replace(
                    '"evaluator_verified":false',
                    '"evaluator_verified":true,"evaluator_verified":false',
                )
            )
            return result

        with (
            patch.object(V.PAIR, "cargo_request", side_effect=duplicate_claim),
            self.assertRaisesRegex(ValueError, "duplicate"),
        ):
            V.verify_workspace(tc, manifest, output)
        self.assertFalse((output / "verified-workspace.json").exists())

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_parallel_workspace_binds_each_library_to_its_own_inputs(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            '[workspace]\nresolver="3"\nmembers=["alpha", "beta", "gamma"]\n'
        )
        roots = {}
        for i, name in enumerate(("alpha", "beta", "gamma")):
            lib = self.root / name / "src/lib.rs"
            lib.parent.mkdir(parents=True)
            (self.root / name / "Cargo.toml").write_text(
                f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2024"\n'
            )
            lib.write_text(f"#![no_std]\npub fn value() -> u32 {{ {i} }}\n")
            roots[name] = V.PAIR.digest(lib)
        env = V.PAIR.cargo_environment(tc, self.root)
        result = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.root / "parallel"
        out.mkdir()
        V.verify_workspace(tc, manifest, out)
        phases = json.loads((out / "verified-workspace.json").read_text())["phases"]
        for op in ("check", "build"):
            rows = phases[op]["proofs"]
            self.assertEqual({r["crate"]: r["root_source_sha256"] for r in rows}, roots)
            self.assertEqual(len({r["inputs_sha256"] for r in rows}), 3)
        lib.write_text("#![no_std]\npub fn value(x:u32) -> u32 { 12 / x }\n")
        bad = self.root / "rejected"
        bad.mkdir()
        with self.assertRaisesRegex(ValueError, "verification"):
            V.verify_workspace(tc, manifest, bad)
        self.assertFalse((bad / "verified-workspace.json").exists())

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_member_invocation_tracks_the_virtual_workspace_manifest(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        root = self.root / "Cargo.toml"
        root.write_text('[workspace]\nresolver="3"\nmembers=["member"]\n')
        member = self.root / "member/Cargo.toml"
        lib = member.parent / "src/lib.rs"
        lib.parent.mkdir(parents=True)
        member.write_text('[package]\nname="rules"\nversion="0.1.0"\nedition="2024"\n')
        lib.write_text("#![no_std]\npub fn quota() -> u32 { 42 }\n")
        env = V.PAIR.cargo_environment(tc, self.root)
        lock = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(lock.returncode, 0, lock.stderr)
        original = V.PAIR.cargo_request

        def edit_before_build(cargo, args, *rest, **options):
            if args[0] == "build":
                root.write_text(
                    root.read_text() + "\n[workspace.metadata]\nrevision=2\n"
                )
            return original(cargo, args, *rest, **options)

        changed = self.root / "changed"
        changed.mkdir()
        with (
            patch.object(V.PAIR, "cargo_request", side_effect=edit_before_build),
            self.assertRaisesRegex(ValueError, "selected source"),
        ):
            V.verify_workspace(tc, member, changed)
        self.assertIn("revision=2", root.read_text())
        self.assertFalse((changed / "verified-workspace.json").exists())
        stable = self.root / "stable"
        stable.mkdir()
        V.verify_workspace(tc, member, stable)
        report = json.loads((stable / "verified-workspace.json").read_text())
        self.assertEqual(report["workspace_manifest_sha256"], V.PAIR.digest(root))
        self.assertEqual(report["manifest_count"], 2)
        inventory = [
            ["Cargo.toml", V.PAIR.digest(root)],
            ["member/Cargo.toml", V.PAIR.digest(member)],
        ]
        expected = hashlib.sha256(
            json.dumps(inventory, separators=(",", ":")).encode()
        ).hexdigest()
        self.assertEqual(report["manifests_sha256"], expected)
        self.assertNotIn(str(self.root), json.dumps(report))

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_same_root_does_not_cover_different_module_contents(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            '[package]\nname="rules"\nversion="0.1.0"\nedition="2024"\n[workspace]\n'
        )
        module = self.root / "src/policy.rs"
        module.parent.mkdir()
        (self.root / "src/main.rs").write_text(
            "mod policy;\nfn main() { let _n = policy::quota(5); }\n"
        )
        module.write_text("pub fn quota(n:u32)->u32 { if n==0 {0} else {84/n} }\n")
        env = V.PAIR.cargo_environment(tc, self.root)
        lock = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(lock.returncode, 0)
        original = V.PAIR.cargo_request

        def edit_before_build(cargo, args, *rest, **options):
            if args[0] == "build":
                module.write_text(module.read_text().replace("84", "79"))
            return original(cargo, args, *rest, **options)

        changed = self.root / "changed"
        changed.mkdir()
        with (
            patch.object(V.PAIR, "cargo_request", side_effect=edit_before_build),
            self.assertRaisesRegex(ValueError, "selected source"),
        ):
            V.verify_workspace(tc, manifest, changed)
        self.assertIn("79", module.read_text())
        self.assertFalse((changed / "verified-workspace.json").exists())
        stable = self.root / "stable build"
        stable.mkdir()
        V.verify_workspace(tc, manifest, stable)
        report = (stable / "verified-workspace.json").read_text()
        self.assertNotIn(str(self.root), report)
        self.assertNotIn("policy.rs", report)
        phases = json.loads(report)["phases"]
        checked, built = [phases[op]["proofs"][0] for op in ("check", "build")]
        self.assertEqual(checked["source_files"], 2)
        self.assertRegex(checked["module_sources_sha256"], "^[0-9a-f]{64}$")
        self.assertEqual(
            checked["module_sources_sha256"], built["module_sources_sha256"]
        )
        self.assertEqual(checked["inputs_sha256"], built["inputs_sha256"])

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_real_workspace_with_transitive_nonmember_and_invalid_edits(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            '[workspace]\nmembers=["relay","app"]\nexclude=["gate"]\nresolver="3"\n'
        )
        for name, dep in [("gate", None), ("relay", "gate"), ("app", "relay")]:
            (self.root / name / "src").mkdir(parents=True)
            package = f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2024"\n'
            if dep:
                package += f'[dependencies]\n{dep}={{path="../{dep}"}}\n'
            (self.root / name / "Cargo.toml").write_text(package)
        (self.root / "gate/src/lib.rs").write_text(
            "#![no_std]\n#![forbid(unsafe_code)]\npub fn granted(f:bool,c:char)->bool { f && c != 'X' }\n"
        )
        (self.root / "relay/src/lib.rs").write_text(
            "#![no_std]\npub fn deliver(f:bool,c:char)->bool { gate::granted(f,c) }\n"
        )
        main = self.root / "app/src/main.rs"
        src = (
            "fn quota(n:u32)->u32 { if n == 0 { 0 } else { 84 / n } }\n"
            "fn main() { let _v = if relay::deliver(true,'Y') { quota(12) } else { 0 }; }\n"
        )
        main.write_text(src)
        env = V.PAIR.cargo_environment(tc, self.root)
        result = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.root / "valid"
        output.mkdir()
        V.verify_workspace(tc, manifest, output)
        report = json.loads((output / "verified-workspace.json").read_text())
        self.assertEqual((report["workspace_targets"], report["graph_targets"]), (2, 3))
        self.assertEqual(
            report["cargo_lock_sha256"], V.PAIR.digest(self.root / "Cargo.lock")
        )
        for phase in ("check", "build"):
            witnesses = report["phases"][phase]["proofs"]
            self.assertEqual([r["crate"] for r in witnesses], ["gate", "relay", "app"])
            self.assertEqual([len(r["dependencies"]) for r in witnesses], [0, 1, 2])
        for before, after, error in [
            ("n == 0", "n != 0", "verification"),
            ("true", "3u8", "mismatched types"),
        ]:
            main.write_text(src.replace(before, after))
            output = self.root / error
            output.mkdir()
            with self.assertRaisesRegex(ValueError, error):
                V.verify_workspace(tc, manifest, output)
            self.assertFalse((output / "verified-workspace.json").exists())

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_NATIVE"), "requires a driver-free Lustr kit"
    )
    def test_real_workspace_verifies_a_guard_and_rejects_an_unsafe_edit(self):
        tc = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        V.require_native(tc, None)
        (self.root / "src").mkdir()
        manifest = self.root / "Cargo.toml"
        manifest.write_text(
            '[package]\nname="guard"\nversion="0.1.0"\nedition="2024"\n[workspace]\n'
        )
        main = self.root / "src/main.rs"
        src = (
            "fn ratio(x:u32) -> u32 { if x == 0 { 0 } else { 84 / x } }\n"
            "fn main() { let _n = ratio(2); }\n"
        )
        main.write_text(src)
        env = V.PAIR.cargo_environment(tc, self.root)
        result = V.PAIR.run(
            [tc / "bin/cargo", "generate-lockfile", "--offline"], self.root, env
        )
        self.assertEqual(result.returncode, 0)
        for name in ("valid", "invalid"):
            if name == "invalid":
                main.write_text(src.replace("x == 0", "x != 0"))
            output = self.root / name
            output.mkdir()
            receipt = output / "verified-workspace.json"
            if name == "valid":
                V.verify_workspace(tc, manifest, output)
                self.assertEqual(
                    set(json.loads(receipt.read_text())["phases"]), {"check", "build"}
                )
            else:
                with self.assertRaisesRegex(ValueError, "verification"):
                    V.verify_workspace(tc, manifest, output)
                self.assertFalse(receipt.exists())

    @unittest.skipUnless(os.environ.get("BLUEFE_TEST_SDK"), "requires BLUEFE_TEST_SDK")
    def test_sdk_accepts_effects_and_rejects_type_edits(self):
        V.exercise(
            Path(os.environ["BLUEFE_TEST_SDK"]).resolve(), self.root, native=False
        )
        records = list(
            map(json.loads, (self.root / "verification.jsonl").read_text().splitlines())
        )
        self.assertEqual(len(records), 2 * len(V.CASES))
        for operation in ("check", "build"):
            stages = {r["stage"]: r for r in records if r["operation"] == operation}
            self.assertEqual(stages["noop"]["built"], [])
            for stage in (
                "print",
                "division",
                "print-repair",
                "division-repair",
                "countdown",
                "stride",
                "stride-overshoot",
                "stride-weakened",
                "stride-repair",
                "branched",
                "branch-stall",
                "branch-bypass",
                "branch-overshoot",
                "branch-repair",
                "ledger",
                "ledger-overdraft",
                "ledger-repair",
                "partition",
                "partition-reversed",
                "partition-other",
                "partition-repair",
                "debit",
                "debit-reversed",
                "debit-bypass",
                "debit-repair",
                "ascending",
                "ascending-overflow",
                "ascending-weakened",
                "ascending-reverse",
                "ascending-stall",
                "ascending-repair",
                "countdown-stalled",
                "countdown-repair",
                "argument-repair",
                "provider-repair",
            ):
                self.assertEqual(stages[stage]["status"], 0)
            for stage in ("argument-type", "provider-type"):
                self.assertEqual(stages[stage]["error_codes"], ["E0308"])
            for edits in [
                ("ledger", "ledger-overdraft", "ledger-repair"),
                (
                    "partition",
                    "partition-reversed",
                    "partition-other",
                    "partition-repair",
                ),
            ]:
                for stage in edits:
                    self.assertEqual(
                        stages[stage]["consumer_sha256"],
                        stages[edits[0]]["consumer_sha256"],
                    )
                    self.assertEqual(stages[stage]["built"], ["policy", "client"])
            self.assertEqual(stages["provider-type"]["built"], ["policy"])
            self.assertEqual(
                stages["provider-type"]["consumer_sha256"],
                stages["argument-repair"]["consumer_sha256"],
            )
            self.assertEqual(stages["provider-repair"]["built"], ["policy", "client"])
        self.assertEqual(stages["print"]["stdout"], "observed\n")
        self.assertEqual(
            stages["argument-repair"]["binary_sha256"],
            stages["provider-type"]["binary_sha256"],
        )


if __name__ == "__main__":
    unittest.main()
