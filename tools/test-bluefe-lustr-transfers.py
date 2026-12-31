"""Exercise native v2 proofs, independent replay and recovery with an installed kit."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class TransferAdmission(unittest.TestCase):
    def test_replay_requires_the_same_moves_and_a_clean_compiler(self):
        kit = Path(os.environ["BLUEFE_TEST_NATIVE"]).resolve(strict=True)
        sdk = Path(os.environ["BLUEFE_TEST_SDK"]).resolve(strict=True)
        verify = Path(__file__).with_name("bluefe-lustr-verification.py")
        with tempfile.TemporaryDirectory(prefix="bluefe-transfer-") as work:
            root = Path(work)
            manifest = root / "Cargo.toml"
            manifest.write_text(
                '[workspace]\nresolver="3"\nmembers=["policy","client"]\n'
            )
            for name in ("policy", "client"):
                (root / name / "src").mkdir(parents=True)
                dependency = (
                    '[dependencies]\npolicy={path="../policy"}\n'
                    if name == "client"
                    else ""
                )
                (root / name / "Cargo.toml").write_text(
                    f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2024"\n{dependency}'
                )
            lib = root / "policy/src/lib.rs"
            source = """#![no_std]
pub struct Pair<T> { pub first: T, pub second: T }
pub fn reversed<T>(a: T, b: T) -> Pair<T> { Pair { first: b, second: a } }
pub fn forward<T>(x: T) -> T { x }
pub const MAX: u32 = 20 + 20;
pub fn permitted(n: u32) -> bool { n <= MAX }
"""
            lib.write_text(source)
            (root / "client/src/main.rs").write_text(
                "fn main() { let _a = policy::permitted(policy::MAX); let _b = policy::permitted(policy::MAX); }\n"
            )
            subprocess.run(
                [kit / "bin/cargo", "generate-lockfile", "--offline"],
                cwd=root,
                check=True,
            )
            args = ["--toolchain", kit, "--sdk", sdk, "--manifest-path", manifest]
            store = root / "store"
            first = root / "first/verified-workspace.json"

            def run(*options, accept=True):
                result = subprocess.run(
                    [sys.executable, verify, *options],
                    cwd=root,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode == 0, accept, result.stderr)
                return result

            run(*args, "--output", first.parent)
            report = json.loads(first.read_text())
            digest = report["admission_sha256"]
            self.assertEqual(report["contract"], "scalar-ir-and-linear-transfers")
            self.assertIs(report["backend_verified"], False)
            for op in ("check", "build"):
                policy, client = report["phases"][op]["proofs"]
                self.assertEqual(policy["schema"], "lustr-purity-v2")
                self.assertEqual(policy["functions"], 3)
                self.assertEqual(
                    {w["name"]: w["moves"] for w in policy["linear_transfers"]},
                    {"reversed": [1, 0], "forward": [0]},
                )
                self.assertEqual(client["schema"], "lustr-purity-v1")
                self.assertEqual(
                    client["dependency_targets"], [policy["target_sha256"]]
                )
                self.assertEqual(
                    policy["scalar_inputs"],
                    dict(local=1, imported=0, evaluator_verified=False),
                )
                self.assertEqual(
                    client["scalar_inputs"],
                    dict(local=0, imported=1, evaluator_verified=False),
                )
            replay = [*args, "--admit", first, "--generation-store", store]
            run(*replay, "--output", root / "second")
            for label, edit in [
                ("moves", source.replace("first: b, second: a", "first: a, second: b")),
                ("constant", source.replace("20 + 20", "20 + 21")),
            ]:
                lib.write_text(edit)
                failure = run(*replay, "--output", root / label, accept=False)
                self.assertIn("replay differs", failure.stderr)
                self.assertFalse((root / label / "verified-workspace.json").exists())
                self.assertEqual(list(store.iterdir()), [store / digest])
            for field, value in [("imported", 2), ("evaluator_verified", True)]:
                payload = json.loads((store / digest / "admission.json").read_text())
                for phase in payload["phases"].values():
                    phase[client["target_sha256"]]["scalar_inputs"][field] = value
                data = json.dumps(
                    payload, sort_keys=True, separators=(",", ":")
                ).encode()
                changed = hashlib.sha256(data).hexdigest()
                shutil.copytree(
                    store / digest,
                    store / changed,
                    ignore=shutil.ignore_patterns("admission.json"),
                )
                (store / changed / "admission.json").write_bytes(data)
                failure = run(
                    "--generation-store",
                    store,
                    "--verify-generation",
                    changed,
                    "--restore-to",
                    root / field,
                    accept=False,
                )
                self.assertIn("scalar", failure.stderr)
                self.assertFalse((root / field).exists())
            output = root / "restored"
            run(
                "--generation-store",
                store,
                "--verify-generation",
                digest,
                "--restore-to",
                output,
            )
            (binary,) = output.glob("*/executable")
            subprocess.run([binary], check=True)


if __name__ == "__main__":
    unittest.main()
