# Native Lustr integration

Lustr must be a complete rustc replacement containing unchanged upstream Lust.
Lust must compile everything it supports; Lustr-owned native code must supply
the missing language, standard-library and crate support. blueFe packages that
compiler. A Cargo coordinator or a tuned rustc build does not complete it.

## Source baseline

The root `lustr` gitlink selects
[`99110977a60f3f478daa89746ae011e832d8a149`](https://github.com/glopyglerky/lustr/commit/99110977a60f3f478daa89746ae011e832d8a149).
That preview binding remains historical. Current Lustr work tracks a separate
source revision and its own pinned Rust SDK. A blueFe source preservation check
does not establish that the installed Lustr compiler came from either revision.

The [pairing workflow](../../.github/workflows/lustr-pairing.yml) constructs a
specified complete Lustr commit and verifies its installed build receipt,
compiler and Cargo digests, source tree and Rust SDK against that source's pin.
First it compiles a two-crate associated-type projection with the Rust driver
disabled, changes the provider's referent and checks rejection and repair.
The separate SDK reader has to consume the emitted metadata and link the
library. A failed consumer must preserve the last valid executable.
The record reports this result as `independent_projection`.

It then checks and builds an async Cargo program through an initial
build, no-op, body edit, type error and repair. Every successful executable must
produce the expected value. The machine-readable record reports compatibility,
independent mixed compilation and performance qualification separately.

A second build changes the helper and uses an empty target directory, cache
and worker with driver entry forbidden. It records the attempted operation
even if the compiler refuses it. An existing executable cannot satisfy this
check. The workflow requires independent mixed compilation by default. A complete
Rust driver event fails that requirement even when all artifacts are correct.
Disabling the requirement permits a compatibility observation while preserving
the failed independence field. Neither setting establishes full Rust coverage
or a performance claim. The async fixture has no Cargo dependencies and covers one
host profile. Broader application, macro, library, debug and target qualification
remains necessary.

### Pair a driver-free installation

Use the clean Lustr checkout that produced the package, its pinned SDK and a
new output directory. The receipt must explicitly set `rust_driver` to
`false`. Every candidate Cargo request forbids Rust driver entry.

```sh
python3 tools/bluefe-lustr-pairing.py --native-only \
  --lustr-source "$LUSTR" --lustr-revision "$(git -C "$LUSTR" rev-parse HEAD)" \
  --toolchain "$PACKAGE/toolchain" --sdk "$SDK" --output "$NEW_OUTPUT"
```

In `pairing.json`, `independent_native` requires both the projection above
and the library checks. The latter run a Rust unit test for nested generic
`Debug` derives with `PhantomData<T>`, then build a binary that calls the
library across a crate boundary. A type error must leave the last executable
intact. The repair changes the rotation after a wrapping shift, so the output
must change. A separate SDK workspace runs the same test and edits. Both
executables must agree before and after the repair. The records in
`library.jsonl` include dispatch, compiler work, binary digests and output.
Each elapsed time is a single observation and cannot establish a speedup.

**Strict native pairing.** Pass both `--native-only` and `--require-independent`
to require the async workload, a second fresh build with the driver denied,
and a public record consumed across a crate boundary by an async function.
The record test keeps the client unchanged while changing one public field
from `u32` to `bool`. Both check and build must reject the consumer, preserve
the prior executable and accept the repaired provider with reordered fields.
The provider also changes a returned value on repair. The SDK and native
runs must both print 42 before the error and 43 after repair. See `records.jsonl` and
`independent_records` in the report. This is a type and execution check.
The consumer binds a nested async call's output to a typed local after
polling its child. The scalar purity checker does not certify async frames
or record layouts.

Strict pairing also exercises a generic record and an inherent method
in the same async consumer. The client polls two children. Each child
returns pending once. Between them the client stores a counter inside
a generic message, then consumes the counter through its imported method.
The provider changes the method argument from `u32` to `bool` while the
client stays unchanged. Both compilers must reject the consumer and keep
the previous binary. The repair changes addition to subtraction, so a stale
executable cannot pass. The expected outputs in `frames.jsonl` are 42 and
38. This gate requires the Lustr changes in [dfa29490](https://github.com/glopyglerky/lustr/commit/dfa29490ec879961a5d890fc39a80d3e03346d5b).

To time the original record provider and consumer, pass `--record-edits 24` with
`--native-only --require-independent`. This adds a separate check and build
experiment after the correctness gates. Each compiler uses a fresh workspace
per operation. A prime excluded from the summary builds the provider and
consumer. Each timed edit changes one literal in the consumer and must
recompile exactly that target. The two compiler orders alternate. Every
new executable runs outside the timer and must print its own expected value.
The `record_edits` section in `pairing.json` reports medians and total
SDK time divided by native time. `record-edits.jsonl` includes the prime
requests at pair zero, source digests, dispatch and compiler work. This
experiment leaves `performance_qualified` false.

For historical packages, only the native `L0405` refusal on the initial
async check can yield a successful non-strict native-only exit with `async_status` set to
`unsupported`. The report retains `async_error`, `async.stdout` and
`async.stderr`. Compatibility, mixed independence, full coverage and
performance qualification stay false. Adding `--require-independent` still
requires the full mixed workload to pass. Select `native_only` in the pairing workflow
to construct this package and run the same checks. The independent mixed
requirement stays on by default. Disabling it allows a scoped result while
retaining the async diagnostic and the failed independence field.

Run `BLUEFE_TEST_SDK="$SDK" python3 tools/test-bluefe-lustr-pairing.py` to
include the SDK fixture and the check for executable replacement after an error.

### Source and SDK provenance

The [metadata SDK pin](../../upstream/metadata-sdk.pin) selects Rust
`5b7b37aefcb5b2fba3c2392bc9065b9e4602d494` and metadata format 12.
The approved core and standard receipts and artifact tool inventory come
from Lustr. Pairing checks these files against the clean Lustr checkout
and the package, checks the actual SDK files and compiler version, then
rechecks the inputs after the changed Cargo requests. Independent pairing
also requires a clean blueFe checkout. Keep the output directory outside
both repositories.

The solver donor uses this SDK revision and compiler tree
`9bb98adca40010656ac057f2c4103cf72f5cdc6f`. The protected blueFe compiler
has its own [Rust source pin](../../upstream/rust.pin). Each runner checks
the five protected scopes against blueFe HEAD independently of the donor.
The `solver_snapshot` field identifies the reviewed graph and lock. Only
the isolation command checks an extracted donor and compiles its harness.

### Solver isolation

The [recorded isolation result](measurements/2026-12-26-solver-isolation/isolation.json)
and [resolved graph](measurements/2026-12-26-solver-isolation/graph.json)
identify the checked donor, SDK and dependency lock. The independent solver step archives the exact compiler source selected by
Lustr's SDK pin and builds a separate package with
`rustc_next_trait_solver` default features disabled. Its locked dependency
check requires the reviewed eight compiler crates and rejects added compiler
crates or enabled nightly features. This demonstrates an isolated build
boundary. Solving Lustr obligations, mapping inference and lifetime facts and
integrating the provider and consumer remain separate work.

### Replay real project edits

Use [the project runner](../../tools/bluefe-lustr-project.py) on trusted local
Git repositories. Each case needs a full commit ID, a library package name,
a relative source path and a unique string replacement that should compile.
The runner extracts the commit into an empty directory and uses frozen
Cargo inputs. Build scripts and proc macros execute with local permissions.
Keep the case file and failure logs private. Prime the Cargo registry for
these commits first.

```json
[{
  "repository": "/absolute/path/to/repository",
  "revision": "0000000000000000000000000000000000000000",
  "package": "example-lib",
  "source": "src/lib.rs",
  "before": "input.len() == 64",
  "after": "input.len() == 0x40"
}]
```

```sh
python3 tools/bluefe-lustr-project.py --cases "$CASES" \
  --lustr-source "$LUSTR" --lustr-revision "$(git -C "$LUSTR" rev-parse HEAD)" \
  --toolchain "$PACKAGE/toolchain" --sdk "$SDK" --output "$NEW_OUTPUT" \
  --require-independent
```

The matched SDK and Lustr each perform a clean library check, a no-op, the
edit and its reversal. The SDK side sets its own library search path for
nested rustc-dev queries. Lustr uses its installed loader paths. The edited
target must rebuild exactly once, with no unrelated rebuilds. The summary
and per-operation records distinguish successful checks from native ownership.
One observation per stage cannot establish a speed advantage.

## Rust source baseline

The protected Rust implementation now matches upstream
`5767825cb4234bf1bfd01ed4786ff33a53464208`. The compiler tree is
`299994e3d34bfac5f40804811272735c1fc9102e`; the library tree is
`d4ac412e3ec42df9d95c405295b93ecabd463b15`. Bootstrap and stage0 are also
restored to upstream. The [preservation gate](upstream-preservation.md) binds
all five protected scopes and rejects unqualified source divergence. Existing
releases keep their earlier source and binary identities.

## Actual implementation

The root Lustr compiler entry now routes representable whole-file requests
through unchanged Lust and supplies bounded source-library additions for naming
constants, borrowed paths and OS-string/path capacity reservation. Cold C ABI
and retained native-daemon paths are qualified on the recorded Linux host.
The separate compatibility coordinator's `auto` mode still selects Cargo/rustc.
Full native language coverage, Rust rlib/metadata emission and general native
Cargo interoperability remain incomplete. Unsupported requests use the official
unmodified full Rust compiler; that compatibility does not count as native
coverage. See the [native preview record](releases/native-preview-2026.11.15-1.md).

A fresh pristine Lust build passed 391 upstream unit tests with Cargo 1.99.1,
plus isolated relocated check/build/run and invalid-type rejection probes.
The build-script reader failed with Cargo 1.101 nightly's newer artifact layout;
the first failure is retained. This is a compatibility constraint, not a reason
to patch Lust without the required admission evidence. These checks establish
the exercised native subset, not a full compiler or a speedup.

## Release distinction

`preview-2026.11.09-2` remains a rustc-based compatibility package. It contains
no native Lust. Its source and binary bindings remain those in its versioned
release record; updating this gitlink does not rebuild or replace those assets.

The complete replacement must still demonstrate complete supported-request
routing, mixed-feature programs, real crate artifacts, correct rejection,
ownership/panic/drop behavior and warm/cold edit consistency. Compare the actual
native compiler against stock Rust on equivalent work, preserving every
regression. Upstream subset speed cannot be multiplied into a full-project
speed claim without measuring covered work and integration cost. No universal
non-regression or memory-safety claim is made.
