import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

SPEC = importlib.util.spec_from_file_location(
    "project", Path(__file__).with_name("bluefe-lustr-project.py")
)
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.output = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                dict(
                    reason="compiler-artifact",
                    fresh=False,
                    target=dict(name="example_lib"),
                )
            ),
        )
        self.entries = [dict(engine="lust", entry="daemon")]
        self.work = [
            dict(
                schema="lustr-work-v1",
                event="native",
                crate="example_lib",
                role="check",
            )
        ]

    def test_requires_actual_owner(self):
        def check():
            return P.observe(
                "example-lib", "edit", self.output, self.entries, self.work, False
            )

        self.assertTrue(check()["independent_edit"])
        self.work[0]["crate"] = "dep"
        self.assertFalse(check()["independent_edit"])
        self.work[0]["crate"] = "example_lib"
        self.work.append(dict(schema="lustr-work-v1", event="rust-driver"))
        self.assertFalse(check()["independent_edit"])
        self.work.clear()
        with self.assertRaises(ValueError):
            check()

    def test_rejects_ambiguous_or_unknown_native_routes(self):
        def independent():
            return P.observe(
                "example-lib", "edit", self.output, self.entries, self.work, False
            )["independent_edit"]

        self.entries[0]["entry"] = "unknown"
        self.assertFalse(independent())
        self.entries[0]["entry"] = "daemon"
        self.work += self.work
        self.assertFalse(independent())

    def test_rejects_noop_work_wrong_target_and_broken_build(self):
        for step, status in [("noop", 0), ("edit", 0), ("clean", 101)]:
            self.output.returncode = status
            with self.assertRaises(ValueError):
                P.observe("another", step, self.output, self.entries, self.work, False)

    def test_scratch_edit_is_unique_and_local(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "src"
            root.mkdir()
            (root / "file.rs").write_text("a b a")
            (root.parent / "outside").write_text("b")
            self.assertEqual(
                P.change(root, dict(source="file.rs", before="b", after="c"))[2],
                b"a c a",
            )
            for name, value in [("file.rs", "a"), ("../outside", "b")]:
                with self.assertRaises(ValueError):
                    P.change(root, dict(source=name, before=value, after="c"))


if __name__ == "__main__":
    unittest.main()
