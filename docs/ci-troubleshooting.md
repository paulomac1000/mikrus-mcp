---
afds_schema_version: 2
description: Recurring hosted-CI and bot-gate friction on this repository with verified working mitigations
doc_id: guide.ci-troubleshooting
type: guide
status: active
rigor: operational
owners: [repository-maintainers]
verification:
  kind: command
  value: Re-apply the documented mitigation for the affected gate and confirm the gate passes on the exact final revision (provider CI or `scripts/ci.py` locally).
---
# CI and bot-gate friction runbook

Five operational problems recurred during the 2.1.0 delivery (PR #25) and the
2.2.2 cycle (issue #56) and are expected to recur on future pushes. Each
section states the symptom, the root cause, and the mitigation verified
working during that delivery. Steward issue `MIKRUS-2D96A6-3` tracks this
runbook.

## 1. Dependency refresh versus candidate lock verification

**Symptom.** A candidate with unchanged dependency inputs fails because a newer
matching package appeared on public PyPI after the candidate was created, or a
locally regenerated lock differs from what the CI runner resolves.

**Root cause.** Two different questions were historically mixed inside ordinary
candidate CI:

1. *Can this candidate be installed and validated from the committed
   platform-exact hash locks?* — deterministic, offline, candidate-local.
2. *Would a fresh re-resolution against mutable upstream package state produce
   the same lock today?* — a dependency-refresh event whose result depends on
   the current state of public PyPI, not on the candidate.

A stale local pip HTTP cache can additionally serve outdated artifacts during
any re-resolution (during PR #25 a local cache served `pyjwt 2.13.0` while the
runners resolved `pyjwt 2.14.0`).

**Verified mitigation.** The two questions are now separate lanes:

- Ordinary candidate CI (`ci.yml`) installs the committed lock for the exact
  Python/platform tuple with `--require-hashes`, runs `pip check`, and never
  re-resolves dependencies. `scripts/check_lock_policy.py` validates lock
  presence, hash pinning, and pip toolchain consistency without network I/O,
  and fails if any workflow other than the refresh lane re-resolves
  dependencies. Committed locks are never rewritten by candidate CI.
- Deliberate dependency refresh runs through
  `.github/workflows/dependency-refresh.yml` (weekly schedule plus manual
  dispatch) with pinned resolver tooling (`pip==26.2.1`,
  `pip-tools==7.6.1`), a fresh isolated `PIP_CACHE_DIR` per run, all three
  supported Python variants, and renders candidate locks via
  `scripts/build_platform_lock.py --no-verify-committed`. The result is
  uploaded as a reviewable diff plus recorded resolver/toolchain/runner
  identity. Nothing is committed automatically: applying a refresh is an
  explicit dependency-update event that changes the candidate identity and
  therefore requires fresh exact-candidate evidence (see section 2).

A refresh diff is the current dependency-update candidate, not proof that a
previously committed lock was unreproducible. Public PyPI is mutable upstream
state; declaring a bit-for-bit reproducible refresh would require an immutable
snapshot/mirror/wheelhouse identity, which this lane does not claim.

## 2. Evidence-freshness binding invalidated by candidate drift

**Symptom.** `scripts/check_evidence_freshness.py` fails after an ordinary
implementation commit with a message about the assessed revision no longer
being an ancestor of `HEAD`.

**Root cause.** `docs/compliance-status.md` frontmatter binds
`assessed_revision` (a full 40-character SHA) that must be an ancestor of
`HEAD` with only evidence-path drift after it. Any implementation commit after
the last evidence binding invalidates the gate. This is intentional:
evidence for candidate C1 must never silently approve candidate C2.

**Canonical mitigation.** Do not hand-edit evidence frontmatter after every
transient commit, and do not relax the gate. The freshness gate stays
fail-closed; the candidate-selection moment owns the rebind:

1. iterate on the branch without touching evidence frontmatter;
2. select the exact acceptance candidate and freeze it;
3. run the required provider and structural evidence for that exact SHA
   (a green hosted CI run for the candidate, plus local `core_gate.py` and
   `ci.py`);
4. run `python scripts/rebind_evidence.py --revision <candidate-SHA>
   --require-provider-run` — it verifies a successful provider run exists for
   the exact SHA and atomically rewrites only the `assessed_revision` line;
5. commit the evidence-only rebind (the freshness gate allows evidence-path
   drift after the assessed revision by policy);
6. if the candidate changes, the old binding becomes stale: repeat steps 3-5
   for the new candidate. The helper never relabels stale evidence.

**Squash/integration transforms.** A squash merge creates a new revision
identity; evidence bound to the reviewed branch candidate does not transfer.
After the merge, run fresh provider evidence for the integrated SHA and rebind
through the same helper. Release/publication tooling must call
`python scripts/rebind_evidence.py --verify-only --revision <accepted-SHA>`
before accepting a candidate so a stale or drifted binding fails closed.
Weakening exact-candidate freshness is not a supported recovery path.

## 3. CodeRabbit free-tier review quota

**Symptom.** CodeRabbit reviews are delayed or skipped after consecutive
pushes; a review cycle can take 30–60 minutes.

**Root cause.** The free tier burns quota per push with a roughly 30–60 minute
rolling reset, which blocks timely bot-review cycles on active branches.

**Verified mitigation.** Pace pushes so each review cycle completes before the
next push, and batch unrelated review-triggering commits.

**Durable options.** Paid CodeRabbit tier or a self-hosted review bot removes
the quota constraint; neither is configured for this repository.

## 4. No external TCP/22 forward to the mikr.us VPS

**Symptom.** Standard SSH (TCP/22) cannot reach the production mikr.us VPS
from outside the platform, so the production host is not reachable as a
real-system test target over the conventional port.

**Root cause.** The mikr.us platform port-forward set for this VPS does not
expose TCP/22 (verified refused from two independent networks during PR #25).
The SSH daemon runs internally on TCP/22 only. Any external SSH access exists
solely through operator-assigned platform forwards (for example a non-standard
port), and is available only as actually configured for the specific server.

**Verified mitigation.** Collect real-system evidence on a dedicated
operator-directed target, reached through whatever operator-assigned endpoint
that target provides. `tests/real_system/` carries the deferred tests with
concrete `TODO(real-system)` reasons; they stay skipped without dedicated
credentials, explicit target selection, write policy, and approval records.
Never repurpose production infrastructure as a test target. Every real-system
evidence record states which target it was collected against
(see `docs/compliance-status.md`, "real-system evidence").

**Durable options.** A working TCP/22 forward from the platform, or a
permanently provisioned dedicated test host.

## 5. Test-session inode exhaustion on tmpfs despite free bytes

**Symptom.** A development or CI session running the mikrus-mcp test suite
fails with `OSError: [Errno 28] No space left on device` while `df -h` still
shows gigabytes free. The v2.2.2 cycle observed 100% inode utilization on a
temporary filesystem with ~5.1 GB of free bytes and ~593k inodes inside a
pytest temporary directory (issue #56).

**Root cause.** The unit suite allocates ~170k filesystem entries per pytest
session (measured at base `f4fefbe`: a full `tests/unit` run retained 169,237
inodes; the four corpus-heavy GC/legacy regressions alone allocate 60k+).
Temporary filesystems used for `/tmp` are often tmpfs with a fixed inode
budget (commonly ~1M), so inodes — not bytes — are the binding limit. The
pytest default `tmp_path_retention_policy` (`"all"`) keeps the last 3
sessions' directories, multiplying one session's footprint threefold
(~500k inodes steady state), and each owned wrapper left by a failing or
interrupted run persists as bounded retained evidence until it is
reclaimed exactly per the recovery procedure below — later green
sessions never prune another session's wrapper.

**Verified mitigation.** Three standard-mechanism controls shipped with
issue #56:

1. `tmp_path_retention_policy = "failed"` in `pyproject.toml`. Verified
   disposition model (measured on the pinned toolchain; applies to the
   pytest-managed numbered basetemp under the default temporary root — an
   explicit `--basetemp` follows different semantics and is intentionally
   left alone at session finish): a green session removes its whole basetemp
   at session finish (pytest's cleanup is best-effort; observed as zero
   retained residue across consecutive green runs, not an absolute
   guarantee); a failing session keeps its numbered directory as debug
   residue (`tmp_path_retention_count` default 3 is a pruning target, not
   an absolute bound; directories with live lock files are protected for 3
   days against concurrent sessions); a killed or crashed session leaves
   one numbered directory that persists inside that session's owned
   wrapper — the wrapper is retained as bounded evidence and is reclaimed
   only by the exact-identity procedure below (later green sessions do
   not prune it). Cleanup does not rely on
   `finally` blocks, so crashes never make retention worse than the default
   policy. Fixture corpus sizes and all assertions are unchanged.
2. Owned-session isolation (`tests/conftest.py`): pytest's shared
   per-user root is not a project ownership boundary — its cleanup
   classifies directories only by prefix, numbering and lock expiry, so a
   green session could prune another same-UID consumer's directories.
   Every session therefore installs a repo-namespaced wrapper root
   `mikrus-mcp-pytest-<pid>-<epoch-ms>` (created by, and owned by, that exact
   session) as its `PYTEST_DEBUG_TEMPROOT`. An operator-provided
   `PYTEST_DEBUG_TEMPROOT` override is respected as the wrapper's PARENT
   (the owned wrapper is created inside it, not bypassing it); the original
   override value is restored at release unless the operator replaced it
   mid-session. An explicit `--basetemp` destination is different: no
   owned wrapper is created there, and a PRE-EXISTING destination is
   refused fail-closed (exit code 4) because pytest removes a pre-existing
   destination at session start — always point `--basetemp` at a fresh
   path you created. The wrapper is removed at session finish only
   when it holds no retained numbered directories and nothing unrecognized
   (unknown content, substituted symlinks and retained debug residue fail
   the cleanup closed).
3. A session-start admission gate (`tests/conftest.py`) refuses to start the
   suite (exit code 4, message prefixed `ENVIRONMENT-ADMISSION:`) when the
   effective temporary filesystem — an explicit `--basetemp` destination if
   given, otherwise the default temporary root — has fewer than 262,144
   free inodes, OR when the number of `mikrus-mcp-pytest-*`
   session wrappers under that root exceeds the retention budget
   (`MAX_SESSION_WRAPPERS`, default 4 — pytest's default retention count
   of 3 numbered directories plus the active session). The budget bounds
   ALL owned wrappers — retained evidence from failing/interrupted
   sessions PLUS active sessions — which is what keeps it enforceable
   under concurrent admissions: each session's wrapper is created by an
   exclusive `mkdir` during admission and only then counted, so an
   over-budget session releases its own just-created wrapper and refuses
   (simultaneous admissions may over-refuse; the committed total never
   exceeds the budget). The gate never prunes retained evidence
   automatically. The budget bounds
   accumulation independently of inode reporting: filesystems that never
   report an inode limit (`f_files == 0`, e.g. btrfs dynamic allocation)
   pass the inode floor but still enforce the wrapper budget, so
   retained-evidence growth stays finite there. The gate performs no
   cleanup and never deletes or modifies
   existing resources; its filesystem observations are a `statvfs` call
   and a read-only directory listing
   (plus Python's standard one-time temporary-directory discovery, which
   may create a transient probe file). Unreadable or unenumerable
   filesystems refuse
   fail-closed. Both checks classify an insufficient-environment condition
   as a distinct precondition failure instead of a misleading product
   test failure. The gate is an admission-time observation, not a
   reservation: concurrent consumers can still exhaust the filesystem
   mid-run.
4. Regression tests (`tests/unit/test_test_resources.py` and
   `tests/unit/test_temproot_isolation.py`) pin the policy, the threshold
   constant, the gate's lifecycle integration (refusal exit code,
   explicit-basetemp precedence, collect-only bypass, fail-closed error
   handling), and the owned-session boundary — same-UID foreign numbered
   directories, foreign garbage, unknown-owned content, symlink
   substitution and active foreign wrappers are never mutated — with
   deterministic fault injection; the shared host is never driven to real
   ENOSPC.

**Recovery.** When admission refuses, the refusal message names the exact
temporary filesystem that was probed — recover space **there**, not on
`/tmp` by assumption (an explicit `--basetemp` destination or a
`PYTEST_DEBUG_TEMPROOT` override may live on a different filesystem).
Ownership is established per resource, not per user: the shared
`pytest-of-<user>` root is used by every pytest consumer of that user on
the host, so UID match, directory age, absence of running processes, or
having created the root earlier never prove that the numbered directories
inside it belong to this repository.

Every mikrus-mcp session instead isolates its pytest lifecycle inside a
repo-namespaced wrapper root that the session itself creates:

```text
<temporary-root>/mikrus-mcp-pytest-<pid>-<epoch-ms>/
```

The session removes its own wrapper at finish (only while it holds no
retained `pytest-*` directories and contains nothing it did not create —
pytest's own `pytest-current` symlink inside `pytest-of-<user>` is
recognized and removed with the wrapper). Reclaim residue ONLY by this
procedure:

1. Read the probed filesystem from the `ENVIRONMENT-ADMISSION:` message.
   Recovery applies to THAT filesystem (the temproot actually used) — an
   operator-provided `PYTEST_DEBUG_TEMPROOT` override or an explicit
   `--basetemp` destination is NOT repository-owned merely because this
   repository used it; reclaim directories inside such overrides only if
   you created them for this repository's sessions.
2. List `mikrus-mcp-pytest-<pid>-<epoch-ms>` directories directly under that
   filesystem's temporary root — these are the only candidates; ignore the
   shared `pytest-of-<user>` root entirely.
3. Establish DELETION AUTHORITY per candidate — quiescence, UID match,
   pathname, age and pytest-only structure are ADDITIONAL safety
   conditions and never substitutes for ownership:
   * STRONGEST: exact creation custody — the `(device, inode)` identity
     recorded by the session that created the wrapper (the conftest
     records it; child sessions can publish it as an identity receipt).
     Re-verify with `stat -c '%d %i'` immediately before removal (decimal — matching Python st_dev and the creation receipt) and
     abort on any mismatch.
   * Otherwise: another QUALIFIED, AUTHORITATIVE attribution of the
     resource to your own sessions (e.g. your own orchestration audit
     records binding the wrapper pathname and creation time to a session
     you ran). Assertions about pid liveness, UID or directory structure
     alone do NOT establish this.
   * ADDITIONAL conditions, all required on top of ownership: the
     embedded `<pid>` is no longer the original owning process (dead, or
     a recycled pid that started after the `<epoch-ms>` token) and no
     surviving child process still uses the directory (check child pids /
     open files); the path is owned by your UID; it is not a symlink
     (use `ls -ld`, not `ls -l`); contents are structurally
     pytest-produced — only `pytest-of-<user>` directories, numbered
     `pytest-<N>` directories, `pytest-current` symlinks, the wrapper's
     own top-level `creation-receipt.json` regular file (validated
     against the directory identity as above), the publication tmp
     `creation-receipt.json.tmp` regular file WHEN its (device, inode)
     equals the verified receipt's (it is a deliberate second hardlink
     of the same inode left by successful publication; a mismatching or
     stale tmp is unknown content → retain), and pytest's own
     test-artifact entries inside numbered directories.
     The CANONICAL receipt is the durable custody evidence: the
     publication companion is OPTIONAL recovery content, and a wrapper
     holding a valid canonical receipt WITHOUT a companion is fully
     recoverable under this procedure.
   * FAILED RESTORATION CONTENT: a wrapper whose restoration failed may
     contain incomplete or substituted receipt content retained as
     UNVERIFIED (the session never deletes its own partial restoration
     output — a pathname unlink can never be identity-conditioned, and
     failed observation is UNKNOWN, not absence). Such content is
     evidence, not deletion authority: reclaim it only under the same
     exact-identity verification as the wrapper itself.
   * UNCERTAINTY = RETAIN: if ownership cannot be established or any
     condition is inconclusive, do NOT remove that wrapper. Unknown
     entries mean unknown ownership.
4. Re-verify the recorded identity (or qualified attribution) with one
   final `stat` immediately before removal; remove exactly the verified
   wrapper directories (a plain `rm -rf <one verified wrapper>` is
   acceptable at this point BECAUSE deletion authority AND the safety
   conditions passed for that exact path); then perform a POSITIVE
   ABSENCE readback — independently re-read the directory listing and
   confirm the wrapper is gone. NEVER delete the shared `pytest-of-<user>`
   root itself.

Never delete the whole `pytest-of-<user>` root, any `pytest-<N>` numbered
directory inside it, or any directory whose ownership you cannot attribute
to this repository's own sessions. A wrapper whose retained numbered
directories belong to a failing session you still need to debug is
retained evidence — keep it until its diagnostics are no longer needed.

**Durable options.** A larger tmpfs inode budget
(`mount -o remount,size=...,nr_inodes=...`) for CI hosts, or a dedicated
disk-backed test filesystem; neither is configured for this repository.
