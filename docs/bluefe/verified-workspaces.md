# Verify a Cargo workspace with native Lustr

Use a trusted Rust workspace with an existing lockfile, a driver-free Lustr
package for Linux x86-64, and a new output directory outside the workspace.
This command requires no SDK argument. It uses the package's Cargo and Lustr.

```sh
python3 tools/bluefe-lustr-verification.py \
  --toolchain "$PACKAGE/toolchain" \
  --manifest-path "$PROJECT/Cargo.toml" \
  --output "$NEW_OUTPUT"
```

A zero exit and `verified-workspace.json` mean that both frozen Cargo check
and build passed for the selected graph. The executables are under
`target/debug` inside the output directory. The runner does not execute
them. On failure, keep the diagnostics private. A failed run can leave
individual compiler outputs and intermediate records. The runner syncs the
completed report before linking it under its final name and syncs the
output directory afterward. An existing report is never replaced. If
directory sync fails after the link, the command fails and leaves the
complete report in place with uncertain durability. Require a successful
exit and replay into a new directory before admission. This covers the
report within its output directory. Cargo files and ancestor directories
have separate lifetimes.

## Independently replay a report

Use a clean blueFe checkout and a second empty output location. Supply the
original workspace and toolchain again. To verify the Lustr checkout against
the build receipt, include `--lustr-source "$LUSTR" --lustr-revision "$COMMIT"`
in **both** commands. An optional `--sdk "$SDK"` also checks the separate
reference compiler and its standard library. Keep these options the same
between runs.

```sh
python3 tools/bluefe-lustr-verification.py \
  --toolchain "$PACKAGE/toolchain" \
  --manifest-path "$PROJECT/Cargo.toml" \
  --admit "$NEW_OUTPUT/verified-workspace.json" --output "$REPLAY_OUTPUT"
```

Replay starts a new worker, cache and target directory and repeats the
proof and output checks. The v2 report binds both phases to the same build
receipt, installed component digests, runtime trees, metadata SDK, blueFe
source and runner. Runtime inputs include installed Cargo objects and their
matching receipts, the Lust library, TinyCC and the available host C compiler,
linker and archiver executables. Host system libraries remain trusted.
Each target binds its package version, selected source,
profile, direct dependencies and actual outputs. The report also binds
Cargo's compilation fingerprints, flags and host target. Its
`admission_sha256` covers these fields and the complete proof records.
Independent targets may finish in a different order. Elapsed times are
excluded. Recomputed evidence must match before the new report appears.

Use only the newly verified outputs. Replay does not authorize old files,
accept a proof log as a compiler import, or guarantee atomic publication of
compiler artifacts. The report is unsigned. Its digest compares independently
checked runs and cannot establish who issued a report. A different input,
a nonreproducible artifact or an older report requires fresh qualification.

## What the gate checks

1. Verify the installed compiler component digests against the local package
   receipt and reject a Rust driver or a mismatched compiler alias. The
   package and its build provenance are trusted inputs. The installed
   metadata receipts and seven dependency files must match the reviewed
   [metadata SDK](../../upstream/metadata-sdk.pin). The runner checks the
   compiler again after each phase.
2. Discover the graph with frozen Cargo metadata. Reject host build scripts,
   procedural macros, unsupported artifact kinds and targets with required
   features. Select every ordinary library and binary member in the default
   configuration. Tests, examples, benches and other feature sets are out
   of scope. Dependencies must already be available to isolated Cargo.
3. Use a fresh target, isolated worker and encoded `--lustr-verify=pure` flag.
   Lustr checks typed scalar operations, termination and failure paths before
   emitting each crate. It accepts imports only with matching worker-held
   proof records. A file supplied by the caller cannot authorize an import.
4. Require one native compilation and one proof per fresh artifact. Match
   each root source digest and output digest. Check every recorded dependency
   against already proved metadata and the paired link archive, if present.
   Require all selected member targets and both phases before issuing the report.
   During each library check, keep the archive open while locating the
   matching metadata. Cargo's hardlink can reuse that file's digest within
   this one check. Hash separate copies independently and reject a change
   to either file during validation. No file identity authorizes a later run.
5. Match each Cargo artifact to its compiler dependency file by file identity.
   Compare every declared source and expansion input, tracked environment
   reads and selected features across phases. Editing a child module can
   invalidate the report even when the crate root stays identical. Each
   proof in the workspace report has a file count and a combined input
   digest. Paths and environment values stay out of that report.
6. Compare the lockfile, the workspace root manifest and every selected
   package manifest after each phase. This includes the virtual root when
   the command starts from a member manifest. The report records the
   lockfile and root manifest digests separately. `manifest_count` counts
   distinct manifests. `manifests_sha256` binds the sorted pairs of
   workspace-relative path and file digest, serialized with Python's
   `json.dumps` using separators `(',', ':')`, then hashed as UTF-8.
   The report omits the paths themselves.

The runner checks snapshots at phase boundaries. Keep the workspace stable
throughout the run. It assumes complete compiler dependency records and a
trusted filesystem. A transient edit restored between observations may escape
detection. The digest records evidence and cannot authorize an import.

The proof checks a restricted property of Lustr's typed intermediate code.
For example, unsigned division under an effective zero guard can pass.
An unsigned debit can pass when every path to the subtraction establishes
that the same two unchanged input parameters satisfy `charge <= balance`.
This proves that the subtraction fits. It cannot decide whether a charge
is authorized or whether another caller already spent that balance.

A type mismatch, inverted guard, unchecked division, output operation,
unproved cycle or unknown effect blocks certification. Unsigned loops
can count up or down. Each path back to the guard has to take one
positive constant step in the same direction, within the available
range. The remaining graph must terminate. This does not establish the
program's business rules, safety of a deployed service, correctness of
lowering or correctness of the machine code. Cargo configuration and the
local filesystem must be trusted. The compiler and checkers are described
in [Lustr's verification record](https://github.com/glopyglerky/lustr/blob/next/docs/compiler-set/native-verification.md).

## Exercise the controls

With no manifest argument, pass `--sdk "$SDK"` to run an independent SDK
comparison on the small two-crate controls. The native lane must reject
effects even when the SDK correctly accepts them as ordinary Rust. The
countdown control calls its function with zero. Replacing its decrement
by subtraction of zero cannot affect that execution, but creates a stalled
loop for every positive input. Only the verification lane must reject the
edit. The repair also executes the loop from 255. The stride control
subtracts seven under `n >= 7`. It separately weakens the guard to six
and increases the step to eight. The native verifier must refuse both
edits even though the caller passes zero. The repair exercises `6 < n`
from 255. Increasing loops also test overflow, changes in direction and a
`continue` that skips progress.

The debit control changes the guard in the library while leaving its
client unchanged. A rejected library must produce no new artifact or
proof, and the client must retain its prior executable. Repairing the
guard must produce new evidence for both crates.

The partition control uses a constant function with short-circuit guards.
A reservation must fit the unused capacity and cannot exceed half the
total rounded up. The native verifier must reject both a reversed guard
and a subtraction using the wrong operand, even when the selected runtime
inputs would succeed. The unchanged client must build again after repair.

Both lanes reject invalid types, preserve the previous binary on failures and
execute repaired programs. A Cargo no-op must dispatch no compiler and
emit no new proof. Both lanes write records to `verification.jsonl`. Successful runs bind
that file to both compiler identities in `controls.json`.

The Lustr pairing workflow runs these controls when both `native_only` and
`verify_pure` are enabled. Its strict async qualification remains independent.
A passing scalar verification run cannot satisfy the full language gate.

## Retain and validate replayed outputs

On a trusted local Linux filesystem, add `--generation-store` to the
second run. The verifier compares the prior evidence with a fresh check
and build before collecting the new artifacts. The store's parent must
exist. Keep it outside the source and Cargo target directories.

```sh
python3 tools/bluefe-lustr-verification.py \
  --toolchain "$PACKAGE/toolchain" --manifest-path "$PROJECT/Cargo.toml" \
  --admit "$NEW_OUTPUT/verified-workspace.json" --output "$REPLAY_OUTPUT" \
  --generation-store "$STORE"
```

Save the successful replay's `admission_sha256` in a separate trusted
record. Later, including after a worker restart, validate that generation
without invoking the compiler.

```sh
python3 tools/bluefe-lustr-verification.py \
  --generation-store "$STORE" --verify-generation "$TRUSTED_DIGEST"
```

The verifier copies each distinct check and build output into a separate
read-only file named by its digest. This includes library metadata
sidecars. Cargo can replace its own files independently. The store syncs
the files and the canonical admission record, then publishes the directory
under the admission digest with a single rename and syncs its parent.
Concurrent publishers validate the winning generation. A failed final
sync leaves durability uncertain. Rerun admission before trusting it.
Incomplete temporary directories are outside the digest namespace.
Damaged generations fail validation and are never repaired in place.

The offline command checks the pinned graph and all stored bytes. The
digest must come from the trusted replay. It cannot establish provenance
on its own. This check neither certifies changed source nor issues new
compiler import authority. The store assumes cooperating writers, local
rename semantics and trustworthy filesystem access. It provides no
protection against a writer changing files after validation.

### Recover artifacts after a restart

Add `--restore-to "$NEW_DIRECTORY"` to the offline command to copy the
admitted outputs. The destination must be new, outside the generation
store, with an existing parent. Each subdirectory uses the Cargo target's
`target_sha256` and contains `check.rmeta` plus either `lib.rlib` and
`lib.rmeta` or `executable`. The top-level `admission.json` maps these
identities to crates. The check output of a binary can be empty.

The reader reconstructs the dependency order, checks each provider's
metadata and archive identities, and hashes the bytes while copying.
A single directory rename publishes the results after all checks pass.
Restoring requires no compiler. It recovers the exact admission graph
and outputs for comparison or reuse by a trusted local consumer. It
does not rerun verification, grant a compiler proof or check whether a
different workspace still matches. Only run executables from a trusted
build with a compatible runtime.

### Generic move witnesses

A provider may return an input directly or move its inputs into a named
record. For these checked generic bodies, Lustr uses `lustr-purity-v2`
with the scope `scalar-ir-and-linear-transfers`. Each entry under
`linear_transfers` names the function, gives its input count and lists
the zero-based input slot moved to each destination in declaration order.
For example, the two destinations of a reversed pair receive `[1, 0]`.

A provider that also unpacks a by-value receiver uses `lustr-purity-v3`
with the same scope. For these methods, `inputs` is one and the additional
`receiver_fields` count gives the size of the permutation. For instance,
`Joint::take` with two fields and `moves` of `[1, 0]` consumes both fields
in reverse order. This form requires a nominal owner and one to 64 fields.
An entry without `receiver_fields` in the same provider continues to use
input slots. Readers reject a field witness under the earlier schema and
a v3 record with no field witness.

blueFe checks that every input or receiver field occurs exactly once, that each function
has a distinct name, and that check and build agree on the witnesses.
The admission digest includes the exact move order. A generation
containing any such provider must declare the extended scope. Existing
scalar-only generations keep the original contract. Both require fresh
independent replay before retention.

The witness establishes a permutation. The native compiler separately
checks the rigid generic types, borrow rules and supported operations.
blueFe does not derive a witness from source, prove arbitrary generic
bodies or certify generated machine instructions.
