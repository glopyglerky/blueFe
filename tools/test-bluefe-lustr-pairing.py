from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "pairing", Path(__file__).with_name("bluefe-lustr-pairing.py")
)
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class CacheTests(unittest.TestCase):
    def test_incremental_stage_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            cache.mkdir()
            path = root / "artifact"
            path.write_bytes(b"first")
            row = dict(path=path.name, size=5, sha256=P.digest(path))
            self.assertEqual(P.stage_artifacts(root, [row, row], cache), 5)
            path.unlink()
            self.assertEqual(P.stage_artifacts(root, [row], cache), 0)
            (cache / row["sha256"]).unlink()
            path.write_bytes(b"other")
            with self.assertRaises(ValueError):
                P.stage_artifacts(root, [row], cache)
            self.assertEqual(list(cache.iterdir()), [])
            (cache / row["sha256"]).write_bytes(b"other")
            with self.assertRaises(ValueError):
                P.stage_artifacts(root, [row], cache)


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.sdk = self.root / "sdk"
        self.tc = self.root / "toolchain"
        self.rev = "1" * 40
        self.tree = "2" * 40
        self.rust = "3" * 40
        pin = {"source": self.rust, "driver_file": "driver.so", "llvm_file": "llvm.so"}
        for name, path in {
            "rustc": "bin/rustc",
            "cargo": "bin/cargo",
            "driver": "lib/driver.so",
            "llvm": "lib/llvm.so",
        }.items():
            f = self.sdk / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(name)
            pin[name + "_sha256"] = P.digest(f)
        (self.source / "upstream").mkdir(parents=True)
        (self.source / "upstream/bluefe-core.pin").write_text(
            "\n".join(f'{k} = "{v}"' for k, v in pin.items())
        )
        self.receipt = dict(
            schema="lustr-build-v1",
            source_commit=self.rev,
            source_tree=self.tree,
            rust_source=self.rust,
            sha256={},
        )
        for name in P.REQUIRED_COMPONENTS:
            f = self.tc / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("cargo" if name == "bin/cargo" else name)
            self.receipt["sha256"][name] = P.digest(f)
        (self.tc / "bin/rustc").symlink_to("lustr")
        self.save()

    def save(self):
        (self.tc / "lib/lustr-build.json").write_text(json.dumps(self.receipt))

    def check(self, dirty=False):
        def git(root, *args):
            if args[0] == "status":
                return " M Cargo.toml" if dirty else ""
            return self.tree if args[-1] == "HEAD^{tree}" else self.rev

        with (
            patch.object(P, "git", git),
            patch.object(
                P,
                "run",
                return_value=SimpleNamespace(
                    returncode=0, stdout="commit-hash: " + self.rust
                ),
            ),
        ):
            return P.read_receipt(self.source, self.tc, self.sdk, self.rev)

    def test_actual_source_pin_and_ambiguous_revision(self):
        pin = Path(__file__).resolve().parents[1] / "upstream/rust.pin"
        self.assertRegex(P.bluefe_revision(pin), r"^[0-9a-f]{40}$")
        copy = self.root / "duplicate.pin"
        copy.write_text(pin.read_text() + f'\nrevision = "{self.rev}"\n')
        with self.assertRaises(ValueError):
            P.bluefe_revision(copy)

    def test_matching_receipt(self):
        self.assertEqual(self.check()["rust_source"], self.rust)

    def test_source_revision_tree_and_dirty_changes_rejected(self):
        with self.assertRaises(ValueError):
            self.check(True)
        for key in ("source_commit", "source_tree", "rust_source"):
            original = self.receipt[key]
            self.receipt[key] = "4" * 40
            self.save()
            with self.assertRaises(ValueError):
                self.check()
            self.receipt[key] = original

    def test_redirected_compiler_entry_rejected(self):
        (self.tc / "bin/rustc").unlink()
        (self.tc / "bin/rustc").symlink_to(self.sdk / "bin/rustc")
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_driver_hash_rejected(self):
        del self.receipt["sha256"][
            "libexec/lustr-host-proc-macro/bin/lustr-rustc-host-proc-macro"
        ]
        self.save()
        with self.assertRaises(ValueError):
            self.check()

    def test_native_only_receipt_must_match_the_actual_installation(self):
        self.assertTrue(self.check()["rust_driver_installed"])
        self.receipt["rust_driver"] = False
        self.save()
        with self.assertRaisesRegex(ValueError, "driver component"):
            self.check()
        del self.receipt["sha256"][P.HOST_COMPILER]
        self.save()
        with self.assertRaisesRegex(ValueError, "driver component"):
            self.check()
        (self.tc / P.HOST_COMPILER).unlink()
        self.assertFalse(self.check()["rust_driver_installed"])
        (self.tc / "lib/driver.so").symlink_to(self.sdk / "lib/driver.so")
        with self.assertRaisesRegex(ValueError, "driver component"):
            self.check()

    def test_native_only_does_not_relax_compiler_hashes(self):
        self.receipt["rust_driver"] = False
        (self.tc / P.HOST_COMPILER).unlink()
        del self.receipt["sha256"][P.HOST_COMPILER]
        del self.receipt["sha256"]["bin/lust-core"]
        self.save()
        with self.assertRaisesRegex(ValueError, "required compiler files"):
            self.check()

    def test_driver_mode_must_be_explicitly_boolean(self):
        self.receipt["rust_driver"] = 0
        self.save()
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.check()

    def test_modified_binary_rejected(self):
        (self.tc / "bin/lustr").write_text("different executable")
        with self.assertRaises(ValueError):
            self.check()

    def test_ambiguous_matching_and_stale_sdk_versions_rejected(self):
        def git(root, *args):
            if args[0] == "status":
                return ""
            return self.tree if args[-1] == "HEAD^{tree}" else self.rev

        version = "commit-hash: " + self.rust + "\ncommit-hash: " + "f" * 40
        with (
            patch.object(P, "git", git),
            patch.object(
                P, "run", return_value=SimpleNamespace(returncode=0, stdout=version)
            ),
            self.assertRaisesRegex(ValueError, "SDK version"),
        ):
            P.read_receipt(self.source, self.tc, self.sdk, self.rev)

    def test_metadata_sdk_checks_host_and_full_version(self):
        pin = dict(
            cfg_version="1.102.0-nightly (333333333 2026-11-08)",
            target="x86_64-unknown-linux-gnu",
        )
        version = f"rustc {pin['cfg_version']}\ncommit-hash: {self.rust}\nhost: {pin['target']}"
        with patch.object(
            P, "run", return_value=SimpleNamespace(returncode=0, stdout=version)
        ):
            P.check_sdk_version(self.sdk, self.rust, pin)
        for changed in (
            version.replace("1.102", "1.101"),
            version.replace("x86_64", "aarch64"),
            version.replace(self.rust, "f" * 40),
            version + "\nhost: x86_64-unknown-linux-gnu",
        ):
            with (
                patch.object(
                    P, "run", return_value=SimpleNamespace(returncode=0, stdout=changed)
                ),
                self.assertRaisesRegex(ValueError, "SDK version"),
            ):
                P.check_sdk_version(self.sdk, self.rust, pin)

    def test_protected_tree_is_independent_of_metadata_and_solver(self):
        source = P.bluefe_source(__file__)
        solver = P.read_json(P.SOLVER / "isolation.json")
        self.assertNotEqual(source["bluefe_rust_source"], solver["rust_source"])
        self.assertNotEqual(
            source["bluefe_protected"]["compiler"], solver["donor_compiler_tree"]
        )
        with self.assertRaisesRegex(ValueError, "metadata SDK"):
            P.metadata_identity(source["bluefe_rust_source"], toolchain=self.tc)
        with (
            patch.object(P, "git", return_value="0" * 40),
            self.assertRaisesRegex(ValueError, "protected source"),
        ):
            P.bluefe_source(__file__)

    def test_metadata_dependency_detects_same_size_substitution(self):
        path = self.sdk / "lib/driver.so"
        item = dict(
            path="lib/driver.so", size=path.stat().st_size, sha256=P.digest(path)
        )
        self.assertEqual(
            P.checked_files(self.sdk, [item]), {item["path"]: item["sha256"]}
        )
        path.write_text("change")
        with self.assertRaisesRegex(ValueError, "metadata dependency"):
            P.checked_files(self.sdk, [item])

    def test_runtime_identity_requires_paired_objects_and_receipts(self):
        lib = self.tc / "lib"
        hashes = self.receipt["sha256"]
        (lib / "lustr-native.id").write_text(hashes["lib/liblustr_native_core.so"])
        (lib / "lustr-selection-tools.txt").write_text(
            "\n".join(
                [
                    "lustr-native-selection-toolchain-v2",
                    "source=" + self.rust,
                    "host=target",
                    hashes["bin/cargo"] + "  bin/cargo",
                    hashes["bin/lustr"] + "  bin/lustr",
                    hashes["bin/lustr"] + "  bin/rustc",
                ]
            )
        )
        (lib / "liblustr_test_runtime.a").touch()
        for name in ("lust/library", "tcc", "lust/tcc"):
            (lib / name).mkdir(parents=True)
            (lib / name / "input").touch()
        runtime = lib / "lustr-cargo-runtime"
        runtime.mkdir()
        obj = runtime / "unit-test.o"
        obj.write_bytes(b"object")
        receipt = obj.with_suffix(".receipt")

        def identity():
            return P.runtime_identity(
                self.tc, hashes, dict(rust_revision=self.rust, target="target")
            )

        receipt.write_text(P.digest(obj) + "\n" + "1" * 64 + "\n")
        expected = identity()
        obj.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            identity()
        receipt.write_text(P.digest(obj) + "\n" + "2" * 64 + "\n")
        self.assertNotEqual(expected, identity())
        obj.unlink()
        with self.assertRaises(ValueError):
            identity()

    def test_pairing_rechecks_inputs_even_without_timing(self):
        output = self.root / "report"
        args = [
            "pairing",
            "--lustr-source",
            str(self.source),
            "--lustr-revision",
            self.rev,
            "--sdk",
            str(self.sdk),
            "--toolchain",
            str(self.tc),
            "--output",
            str(output),
        ]
        identity = self.check()
        changed = dict(
            identity, sdk_sha256=dict(identity["sdk_sha256"], driver="f" * 64)
        )
        mixed = dict(
            compatibility=True, independent_mixed=True, strict_mixed_build=True
        )
        with (
            patch.object(sys, "argv", args),
            patch.object(P, "read_receipt", side_effect=[identity, changed]),
            patch.object(P, "exercise", return_value=mixed),
            patch.object(P, "projection", return_value=True),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(P.main(), 1)
        report = P.read_json(output / "pairing.json")
        self.assertIn("changed", report["error"])
        self.assertFalse(report["independent_mixed"])
        self.assertFalse(report["independent_projection"])

    def test_modified_sdk_rejected(self):
        (self.sdk / "lib/driver.so").write_text("different library")
        with self.assertRaises(ValueError):
            self.check()

    def test_receipt_escape_rejected(self):
        self.receipt["sha256"]["../escape"] = "f" * 64
        self.save()
        with self.assertRaises(ValueError):
            self.check()

    def test_native_only_requires_a_driver_free_receipt(self):
        output = self.root / "report"
        args = [
            "pairing",
            "--native-only",
            "--lustr-source",
            str(self.source),
            "--lustr-revision",
            self.rev,
            "--sdk",
            str(self.sdk),
            "--toolchain",
            str(self.tc),
            "--output",
            str(output),
        ]
        with (
            patch.object(sys, "argv", args),
            patch.object(P, "read_receipt", return_value=self.check()),
            patch.object(P, "projection") as projection,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(P.main(), 1)
            projection.assert_not_called()
        report = json.loads((output / "pairing.json").read_text())
        self.assertIn("driver", report["error"])
        self.assertFalse(report["independent_native"])

    def rejected_async(
        self, *flags, code="L0405", engine="lust-failed", event=None, library_error=None
    ):
        self.receipt["rust_driver"] = False
        del self.receipt["sha256"][P.HOST_COMPILER]
        (self.tc / P.HOST_COMPILER).unlink()
        self.save()
        output = self.root / "report"
        args = [
            "pairing",
            *flags,
            "--lustr-source",
            str(self.source),
            "--lustr-revision",
            self.rev,
            "--sdk",
            str(self.sdk),
            "--toolchain",
            str(self.tc),
            "--output",
            str(output),
        ]

        def command(argv, cwd=None, env=None):
            self.assertEqual(argv[0], self.tc / "bin/cargo")
            self.assertEqual(Path(env["RUSTC"]), self.tc / "bin/rustc")
            self.assertEqual(
                env.get("LUSTR_DENY_RUST_DRIVER"),
                "1" if "--native-only" in flags else None,
            )
            self.assertEqual((cwd / "src/main.rs").read_text(), P.source(10))
            if "generate-lockfile" in argv:
                return SimpleNamespace(returncode=0)
            self.assertEqual(argv[1], "check")
            Path(env["LUSTR_TRACE_PATH"]).write_text(
                json.dumps(dict(engine=engine, entry="daemon"))
            )
            if event:
                Path(env["LUSTR_WORK_PATH"]).write_text(
                    json.dumps(dict(schema="lustr-work-v1", event=event))
                )
            error = dict(
                reason="compiler-message",
                message=dict(level="error", code=dict(code=code)),
            )
            return SimpleNamespace(returncode=101, stdout=json.dumps(error), stderr="")

        with (
            patch.object(sys, "argv", args),
            patch.object(P, "read_receipt", return_value=self.check()),
            patch.object(P, "git", return_value=self.rev),
            patch.object(P, "run", command),
            patch.object(P, "projection", return_value=True) as projection,
            patch.object(
                P, "native_library", return_value=True, side_effect=library_error
            ) as library,
            redirect_stdout(io.StringIO()),
        ):
            status = P.main()
        projection.assert_called_once_with(self.tc, self.sdk, output)
        self.assertEqual(library.call_count, int("--native-only" in flags))
        record = json.loads((output / "operations.jsonl").read_text())
        self.assertEqual(record["status"], 101)
        self.assertEqual(record["error_codes"], [code])
        report = json.loads((output / "pairing.json").read_text())
        for field in (
            "compatibility",
            "independent_mixed",
            "strict_mixed_build",
            "full_rust_coverage",
            "performance_qualified",
        ):
            self.assertFalse(report[field])
        return status, report

    def test_native_only_retains_async_rejection(self):
        status, report = self.rejected_async("--native-only")
        self.assertEqual(status, 0)
        self.assertTrue(report["independent_native"])
        self.assertEqual(report["async_status"], "unsupported")
        self.assertIn("L0405", report["async_error"])
        self.assertIn("L0405", (self.root / "report/async.stdout").read_text())

    def test_default_still_fails_on_unsupported_async(self):
        status, report = self.rejected_async()
        self.assertEqual(status, 1)
        self.assertEqual(report["async_status"], "failed")

    def test_require_independent_still_requires_async(self):
        self.assertEqual(
            self.rejected_async("--native-only", "--require-independent")[0], 1
        )

    def test_native_only_reports_async_even_if_library_fails(self):
        status, report = self.rejected_async(
            "--native-only", library_error=ValueError("library")
        )
        self.assertEqual(status, 1)
        self.assertFalse(report["independent_native"])
        self.assertEqual(report["library_error"], "library")
        self.assertEqual(report["async_status"], "unsupported")

    def test_native_only_rejects_other_async_failures(self):
        self.assertEqual(self.rejected_async("--native-only", code="L0110")[0], 1)

    def test_native_only_rejects_async_driver_work(self):
        self.assertEqual(
            self.rejected_async("--native-only", event="rust-driver")[0], 1
        )

    def test_native_only_rejects_conflicting_async_route(self):
        self.assertEqual(self.rejected_async("--native-only", engine="lustr")[0], 1)

    def test_fresh_library_inventory_covers_metadata_and_link_input(self):
        paths = [
            self.root / name for name in ("p.rlib", "p.rmeta", "Cargo.toml", "lib.rs")
        ]
        for path in paths:
            path.write_text(path.name)
        message = dict(
            reason="compiler-artifact",
            fresh=True,
            filenames=list(map(str, paths[:2])),
            manifest_path=str(paths[2]),
            features=[],
            profile={},
            target=dict(name="p", kind=["lib"], src_path=str(paths[3])),
        )
        initial = P.library_inputs([message])
        self.assertEqual(len(initial), 1)
        for path in paths:
            path.write_text("changed")
            self.assertNotEqual(P.library_inputs([message]), initial)
            path.write_text(path.name)

    def test_library_needs_matching_native_dispatch_and_work(self):
        crates = ["branch", "reader"]
        record = dict(
            entries=[dict(engine="lust", entry="daemon") for _ in crates],
            work=[
                dict(schema="lustr-work-v1", event="native", role="build", crate=c)
                for c in crates
            ],
        )
        self.assertTrue(P.native_work(record, crates, "build", False))
        for field, value in (
            ("role", "check"),
            ("crate", "branch"),
            ("event", "rust-driver"),
            ("event", "driver-denied"),
            ("schema", "other"),
        ):
            changed = [record["work"][0], {**record["work"][1], field: value}]
            self.assertFalse(
                P.native_work(dict(record, work=changed), crates, "build", False)
            )
        self.assertFalse(
            P.native_work(dict(record, entries=[]), crates, "build", False)
        )
        self.assertFalse(P.native_work(dict(record, work=[]), crates, "build", False))
        self.assertFalse(P.native_work(dict(entries=[], work=[]), [], "build", True))

    def test_library_repair_must_agree_with_sdk(self):
        with patch.object(
            P, "library_run", side_effect=[["before", "after"], ["before", "wrong"]]
        ):
            with self.assertRaisesRegex(ValueError, "independent SDK"):
                P.native_library(self.tc, self.sdk, self.root)

    @unittest.skipUnless(os.environ.get("BLUEFE_TEST_SDK"), "requires BLUEFE_TEST_SDK")
    def test_invalid_edit_cannot_replace_last_executable(self):
        real_run = P.run

        def corrupt_output(argv, cwd=None, env=None):
            result = real_run(argv, cwd, env)
            if result.returncode == 101:
                (cwd / "target/debug/reader").write_bytes(b"changed")
            return result

        with (
            patch.object(P, "run", corrupt_output),
            self.assertRaisesRegex(ValueError, "overwrote"),
        ):
            P.library_run(
                Path(os.environ["BLUEFE_TEST_SDK"]).resolve(), self.root, native=False
            )

    @unittest.skipUnless(os.environ.get("BLUEFE_TEST_SDK"), "requires BLUEFE_TEST_SDK")
    def test_record_compatibility_under_an_unchanged_async_consumer(self):
        P.record_run(
            Path(os.environ["BLUEFE_TEST_SDK"]).resolve(), self.root, native=False
        )
        rows = list(
            map(json.loads, (self.root / "records.jsonl").read_text().splitlines())
        )
        self.assertEqual(len(rows), 6)
        self.assertEqual(len({row["consumer_sha256"] for row in rows}), 1)
        self.assertEqual(len({row["provider_sha256"] for row in rows}), 3)
        for check, build in zip(rows[::2], rows[1::2]):
            self.assertEqual(
                (check["operation"], build["operation"]), ("check", "build")
            )
            if build["stage"] == "invalid":
                for row in (check, build):
                    self.assertIn("E0308", row["error_codes"])
                    self.assertEqual(row["binary_sha256"], rows[1]["binary_sha256"])
            else:
                self.assertEqual(
                    build["stdout"], "42\n" if build["stage"] == "prime" else "43\n"
                )
        self.assertNotEqual(rows[1]["binary_sha256"], rows[-1]["binary_sha256"])

    @unittest.skipUnless(os.environ.get("BLUEFE_TEST_SDK"), "requires BLUEFE_TEST_SDK")
    def test_distinct_impl_owners_and_method_type_edit_across_suspension(self):
        P.record_run(
            Path(os.environ["BLUEFE_TEST_SDK"]).resolve(),
            self.root,
            native=False,
            frames=True,
        )
        rows = list(
            map(json.loads, (self.root / "frames.jsonl").read_text().splitlines())
        )
        expected = ["prime", "invalid-const", "invalid-owner", "invalid", "repair"]
        self.assertEqual(
            [row["stage"] for row in rows],
            [stage for stage in expected for _ in range(2)],
        )
        self.assertEqual(len({row["consumer_sha256"] for row in rows}), 1)
        self.assertEqual(len({row["provider_sha256"] for row in rows}), 5)
        self.assertEqual((rows[1]["stdout"], rows[-1]["stdout"]), ("42\n", "38\n"))
        for row in rows[2:8]:
            self.assertIn(
                "E0015" if row["stage"] == "invalid-const" else "E0308",
                row["error_codes"],
            )
            self.assertEqual(row["binary_sha256"], rows[1]["binary_sha256"])

    @unittest.skipUnless(
        os.environ.get("BLUEFE_TEST_SDK") and os.environ.get("BLUEFE_TEST_NATIVE"),
        "requires BLUEFE_TEST_NATIVE and BLUEFE_TEST_SDK",
    )
    def test_paired_record_timings_require_changed_native_consumer_outputs(self):
        sdk = Path(os.environ["BLUEFE_TEST_SDK"]).resolve()
        native = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve()
        report = P.record_edits(native, sdk, self.root, 2)
        rows = list(
            map(json.loads, (self.root / "record-edits.jsonl").read_text().splitlines())
        )
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({row["provider_sha256"] for row in rows}), 1)
        self.assertEqual(len({row["consumer_sha256"] for row in rows}), 3)
        for operation in ("check", "build"):
            timed = [
                row for row in rows if row["operation"] == operation and row["pair"]
            ]
            self.assertEqual(
                [row["lane"] for row in timed], ["native", "sdk", "sdk", "native"]
            )
            self.assertTrue(all(row["built"] == ["decode"] for row in timed))
            if operation == "build":
                self.assertEqual(
                    [row["stdout"] for row in timed],
                    ["963\n", "963\n", "960\n", "960\n"],
                )
            elapsed = {
                k: sum(row["elapsed_ns"] for row in timed if row["lane"] == k)
                for k in ("sdk", "native")
            }
            self.assertEqual(
                report[operation]["sdk_over_native"], elapsed["sdk"] / elapsed["native"]
            )

    @unittest.skipUnless(os.environ.get("BLUEFE_TEST_SDK"), "requires BLUEFE_TEST_SDK")
    def test_sdk_runs_library_and_rejects_invalid_edit(self):
        values = P.library_run(
            Path(os.environ["BLUEFE_TEST_SDK"]).resolve(), self.root, native=False
        )
        self.assertEqual(
            values,
            ["2147483648\n2147483652\n4294967286\n1\n", "4\n36\n4294967286\n1\n"],
        )
        test, prime, invalid, repair = map(
            json.loads, (self.root / "library.jsonl").read_text().splitlines()
        )
        self.assertIn(
            "Packet { tag: Tag { marker: PhantomData<u32> } }", test["stdout"]
        )
        self.assertEqual(invalid["error_codes"], ["E0308"])
        self.assertEqual(prime["binary_sha256"], invalid["binary_sha256"])
        self.assertNotEqual(prime["binary_sha256"], repair["binary_sha256"])

    def test_projection_rejects_an_unreported_compiler_or_driver(self):
        def command(argv, cwd, env):
            self.assertEqual(env["LUSTR_DENY_RUST_DRIVER"], "1")
            if "generate-lockfile" in argv:
                self.assertTrue((cwd / "schema/src/lib.rs").is_file())
                return SimpleNamespace(returncode=0)
            Path(env["LUSTR_TRACE_PATH"]).write_text(
                '{"engine":"lust","entry":"daemon"}\n' * 2
            )
            Path(env["LUSTR_WORK_PATH"]).write_text(
                '{"schema":"lustr-work-v1","event":"rust-driver","crate":"schema","role":"check"}\n'
                '{"schema":"lustr-work-v1","event":"native","crate":"reader","role":"check"}\n'
            )
            artifacts = [
                dict(
                    reason="compiler-artifact",
                    target=dict(name=c),
                    fresh=False,
                    filenames=[],
                )
                for c in ("schema", "reader")
            ]
            return SimpleNamespace(
                returncode=0, stdout="\n".join(map(json.dumps, artifacts)), stderr=""
            )

        with (
            patch.object(P, "run", command),
            self.assertRaisesRegex(ValueError, "independent projection work"),
        ):
            P.projection(self.tc, self.sdk, self.root)

    def exercise(self, event, wrong_runtime=False, conflict=False):
        out = self.root / "output"
        out.mkdir()
        last = {}

        def command(argv, cwd=None, env=None):
            if "generate-lockfile" in argv:
                self.assertEqual((cwd / "src/main.rs").read_text(), P.source(10))
                return SimpleNamespace(returncode=0)
            if len(argv) == 1:
                return SimpleNamespace(
                    returncode=0,
                    stdout=str(999 if wrong_runtime else 7 ^ last["value"]),
                )
            text = (cwd / "src/main.rs").read_text()
            invalid = "x ^ true" in text
            value = "true" if invalid else int(text.split("x ^ ")[1].split(" }")[0])
            fresh = last.get("text") == text and last.get("op") == argv[1]
            last.update(text=text, op=argv[1], value=value)
            self.assertEqual(Path(env["RUSTC"]), self.tc / "bin/rustc")
            forbid = env.get("LUSTR_DENY_RUST_DRIVER") == "1"
            if forbid:
                self.assertTrue(env["CARGO_TARGET_DIR"].endswith("/strict-target"))
                if event != "native" or conflict:
                    Path(env["LUSTR_WORK_PATH"]).write_text(
                        json.dumps(dict(schema="lustr-work-v1", event="driver-denied"))
                    )
                    return SimpleNamespace(returncode=101, stdout="", stderr="")
            route = (
                dict(engine="lust", entry="daemon")
                if event == "native" and not conflict
                else dict(engine="lustr", entry="rust-complement")
            )
            Path(env["LUSTR_TRACE_PATH"]).write_text(
                "" if fresh else json.dumps(route) + "\n"
            )
            Path(env["LUSTR_WORK_PATH"]).write_text(
                ""
                if fresh
                else json.dumps(
                    dict(
                        schema="lustr-work-v1",
                        event=event,
                        crate="bluefe_pairing",
                        role=argv[1],
                    )
                )
                + "\n"
            )
            events = (
                [
                    dict(
                        reason="compiler-message",
                        message=dict(level="error", message="expected u64, found bool"),
                    )
                ]
                if invalid
                else [
                    dict(
                        reason="compiler-artifact",
                        target=dict(name="bluefe_pairing"),
                        fresh=fresh,
                    )
                ]
            )
            return SimpleNamespace(
                returncode=101 if invalid else 0,
                stdout="\n".join(map(json.dumps, events)),
                stderr="",
            )

        with patch.object(P, "run", command):
            return P.exercise(self.tc, out)

    def test_full_driver_is_compatible_and_independence_fails(self):
        result = self.exercise("rust-driver")
        self.assertTrue(result["compatibility"])
        self.assertEqual(result["async_status"], "compatibility_only")
        self.assertFalse(result["independent_mixed"])
        self.assertFalse(result["strict_mixed_build"])
        self.assertFalse(result["full_rust_coverage"])
        self.assertFalse(result["performance_qualified"])

    def test_native_work_qualifies_only_this_workload(self):
        self.assertTrue(self.exercise("native")["independent_mixed"])

    def test_native_event_with_driver_dispatch_cannot_qualify(self):
        self.assertFalse(self.exercise("native", conflict=True)["independent_mixed"])

    def test_wrong_executable_output_rejected(self):
        with self.assertRaises(ValueError):
            self.exercise("native", wrong_runtime=True)


if __name__ == "__main__":
    unittest.main()
