import importlib.util
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "solver", Path(__file__).with_name("bluefe-solver-isolation.py")
)
S = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(S)


class ClosureTests(unittest.TestCase):
    def metadata(self):
        names = sorted(S.EXPECTED) + ["solver-dependency-audit"]
        return dict(
            packages=[dict(id=name, name=name, version="0.0.0") for name in names],
            resolve=dict(
                nodes=[dict(id=name, features=[], dependencies=[]) for name in names]
            ),
        )

    def test_external_features_and_edges_are_bound(self):
        evidence = (
            Path(__file__).resolve().parents[1]
            / "docs/bluefe/measurements/2026-12-26-solver-isolation"
        )
        pin = json.loads((evidence / "isolation.json").read_text())
        graph = json.loads((evidence / "graph.json").read_text())

        def verify():
            S.verify_snapshot(
                graph,
                pin["rust_source"],
                pin["donor_compiler_tree"],
                pin["lock_sha256"],
            )

        verify()
        for field in ("features", "dependencies"):
            graph[0][field].append("unexpected")
            with self.assertRaises(ValueError):
                verify()
            graph[0][field].pop()
        pin["rust_source"] = "f" * 40
        with self.assertRaises(ValueError):
            verify()

    def test_stale_solver_sdk_or_donor_rejected_before_build(self):
        known = S.PAIR.read_json(S.PAIR.SOLVER / "isolation.json")
        values = [known[k] for k in ("rust_source", "rustc_sha256", "cargo_sha256")]
        snapshot = S.PAIR.solver_snapshot(*values)
        self.assertEqual(snapshot["donor_compiler_tree"], known["donor_compiler_tree"])
        for i, value in enumerate(values):
            stale = values.copy()
            stale[i] = "0" * len(value)
            with self.assertRaisesRegex(ValueError, "solver donor"):
                S.PAIR.solver_snapshot(*stale)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "upstream").mkdir()
            (source / "upstream/bluefe-core.pin").write_text(
                f'source="{values[0]}"\nrustc_sha256="{values[1]}"\ncargo_sha256="{values[2]}"\n'
            )
            with (
                patch.object(
                    S.PAIR, "git", side_effect=["", values[0] + "\n" + "0" * 40]
                ),
                self.assertRaisesRegex(ValueError, "compiler tree"),
            ):
                S.donor_identity(source, source, source)

    def test_donor_bytes_and_untracked_files_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            donor = Path(tmp)
            path = donor / "LICENSE-MIT"
            path.write_bytes(b"")
            listing = (
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391\tLICENSE-MIT"
            )
            with patch.object(S.PAIR, "git", return_value=listing):
                S.verify_donor(donor, "1" * 40, donor)
                (donor / "extra").touch()
                with self.assertRaisesRegex(ValueError, "inventory"):
                    S.verify_donor(donor, "1" * 40, donor)
                path.write_bytes(b"edit")
                with self.assertRaisesRegex(ValueError, "bytes"):
                    S.verify_donor(donor, "1" * 40, donor)

    def test_exact_compiler_closure(self):
        self.assertEqual(len(S.graph(self.metadata())), 9)

    def test_driver_and_middle_are_rejected(self):
        for name in ("rustc_driver", "rustc_middle"):
            data = self.metadata()
            data["packages"].append(dict(id=name, name=name, version="0.0.0"))
            data["resolve"]["nodes"].append(dict(id=name, features=[], dependencies=[]))
            with self.assertRaises(ValueError):
                S.graph(data)

    def test_nightly_feature_is_rejected(self):
        data = self.metadata()
        data["resolve"]["nodes"][0]["features"].append("nightly")
        with self.assertRaises(ValueError):
            S.graph(data)

    def test_removed_compiler_crate_is_rejected(self):
        data = self.metadata()
        del data["resolve"]["nodes"][0]
        with self.assertRaises(ValueError):
            S.graph(data)


if __name__ == "__main__":
    unittest.main()
