import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")


class RustArtifactTests(unittest.TestCase):
    def configure(self, repository, **options):
        # Exercise the same script used inside Docker. Capture its argv and
        # stop at configure, before make or any real compiler build.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            for name in ("curl", "sccache"):
                stub = work / name
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(0o700)
            configure = work / "configure"
            configure.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args\nexit 73\n')
            configure.chmod(0o700)
            env = dict(
                PATH=directory + os.pathsep + os.environ["PATH"],
                HOME=directory,
                NO_CHANGE_USER="1",
                SRC=".",
                GITHUB_REPOSITORY=repository,
                **options,
            )
            run = subprocess.run(
                ["bash", str(ROOT / "src/ci/run.sh")],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
            return (work / "args").read_text().splitlines()

    def test_bluefe_builds_pinned_toolchains_from_source(self):
        args = self.configure("glopyglerky/blueFe", ENABLE_GCC_CODEGEN="1")
        self.assertEqual(
            [a for a in args if a.startswith("llvm.download-ci-llvm=")],
            ["llvm.download-ci-llvm=false"],
        )
        self.assertEqual(
            [a for a in args if a.startswith("gcc.download-ci-gcc=")],
            ["gcc.download-ci-gcc=false"],
        )
        self.assertIn("rust.codegen-backends=llvm,cranelift,gcc", args)
        self.assertIn("--enable-llvm-assertions", args)

    def test_default_profiles_use_pinned_sources_only_on_bluefe(self):
        script = (
            ROOT
            / "src/ci/docker/host-x86_64/test-pr-check-1/check-default-config-profiles.sh"
        )
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "obj").mkdir()
            profiles = Path("src/bootstrap/defaults")
            shutil.copytree(ROOT / profiles, work / profiles)
            (work / "x.py").write_text(
                "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            configs = sorted((work / profiles).glob("*.toml"))
            self.assertTrue(configs)
            for repo in (
                "glopyglerky/blueFe",
                "glopyglerky/bluefe",
                "rust-lang/rust",
                "",
            ):
                with self.subTest(repo=repo):
                    expected = []
                    for config in configs:
                        args = [
                            "check",
                            "--config",
                            f"../{profiles}/{config.name}",
                            "--dry-run",
                            "--ci=false",
                        ]
                        if repo.lower() == "glopyglerky/bluefe":
                            args += [
                                "--set",
                                "llvm.download-ci-llvm=false",
                                "--set",
                                "rust.download-rustc=false",
                            ]
                        expected.append(args)
                    result = subprocess.check_output(
                        ["bash", str(script)],
                        cwd=work / "obj",
                        text=True,
                        timeout=15,
                        env=dict(os.environ, GITHUB_REPOSITORY=repo, LC_ALL="C"),
                    )
                    self.assertEqual(
                        [json.loads(line) for line in result.splitlines()], expected
                    )

    def test_upstream_selection_and_explicit_source_build(self):
        args = self.configure("rust-lang/rust")
        self.assertIn("llvm.download-ci-llvm=if-unchanged", args)
        self.assertIn("gcc.download-ci-gcc=true", args)
        args = self.configure(
            "glopyglerky/bluefe",
            NO_DOWNLOAD_CI_LLVM="1",
            RUST_CONFIGURE_ARGS="--set llvm.download-ci-llvm=false",
        )
        self.assertEqual(args.count("llvm.download-ci-llvm=false"), 1)
        self.assertNotIn("llvm.download-ci-llvm=if-unchanged", args)
        self.assertIn("gcc.download-ci-gcc=false", args)


class RustCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        (self.root / ".git").mkdir()
        shutil.copyfile(ROOT / ".gitmodules", self.root / ".gitmodules")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "git.jsonl"
        wrapper = self.bin / "git"
        wrapper.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            'if args[:2] == ["config", "--file"]:\n'
            '    sys.exit(subprocess.run([os.environ["TEST_REAL_GIT"], *args]).returncode)\n'
            'with open(os.environ["TEST_GIT_LOG"], "a") as stream:\n'
            '    stream.write(json.dumps(args) + "\\n")\n'
            'if args[:2] == ["submodule", "update"]:\n'
            '    if "lustr" in args or os.environ.get("TEST_FAIL_MODULE", "") in args:\n'
            "        sys.exit(1)\n"
            "sys.exit(0)\n"
        )
        wrapper.chmod(0o700)
        text = (ROOT / ".github/workflows/ci.yml").read_text()
        self.command = re.search(
            r"      - name: checkout submodules\n        run: ([^\n]+)\n", text
        ).group(1)
        script = ROOT / "src/ci/scripts/checkout-submodules.sh"
        self.command = self.command.replace(
            "src/ci/scripts/checkout-submodules.sh", "bash " + shlex.quote(str(script))
        )
        self.modules = subprocess.check_output(
            [
                GIT,
                "config",
                "--file",
                str(ROOT / ".gitmodules"),
                "--get-regexp",
                r"\.path$",
            ],
            text=True,
        ).splitlines()
        self.modules = [line.split(" ", 1)[1] for line in self.modules]

    def checkout(self, skip=None, failure=None):
        env = dict(
            os.environ,
            PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            TEST_REAL_GIT=GIT,
            TEST_GIT_LOG=str(self.log),
            RUST_CI_OVERRIDE_RELEASE_CHANNEL="nightly",
        )
        env.pop("SKIP_SUBMODULES", None)
        env.pop("TEST_FAIL_MODULE", None)
        if skip is not None:
            env["SKIP_SUBMODULES"] = skip
        if failure is not None:
            env["TEST_FAIL_MODULE"] = failure
        result = subprocess.run(
            ["bash", "-euc", self.command],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=35,
        )
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        return result, commands

    def assert_selection(self, skip=None):
        result, commands = self.checkout(skip)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        excluded = {"lustr", *(skip or "").split(",")}
        expected = [name for name in self.modules if name not in excluded]
        self.assertEqual(
            commands,
            [
                ["submodule", "deinit", "-f", *expected],
                ["submodule", "sync"],
                [
                    "submodule",
                    "update",
                    "-j",
                    "16",
                    "--init",
                    "--recursive",
                    "--depth",
                    "1",
                    *expected,
                ],
            ],
        )

    def test_default_selection_retains_every_rust_dependency(self):
        self.assert_selection()

    def test_empty_selection_retains_every_rust_dependency(self):
        self.assert_selection("")

    def test_tidy_retains_its_existing_exclusion(self):
        self.assert_selection("src/gcc")

    def test_multiple_existing_exclusions_are_preserved(self):
        self.assert_selection("src/gcc,src/tools/rustc-perf")

    def test_required_rust_dependency_failure_remains_fatal(self):
        result, commands = self.checkout(failure="src/tools/cargo")
        self.assertNotEqual(result.returncode, 0)
        updates = [args for args in commands if args[:2] == ["submodule", "update"]]
        self.assertEqual(len(updates), 5)
        for args in updates:
            self.assertNotIn("lustr", args)
            self.assertIn("src/tools/cargo", args)


if __name__ == "__main__":
    unittest.main()
