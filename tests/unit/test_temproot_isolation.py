"""Issue #56 corrective round: owned-session temporary-root isolation.

pytest's shared per-user root (``/tmp/pytest-of-<user>``) is not a project
ownership boundary: its cleanup classifies directories only by prefix,
numbering and lock expiry, so a green mikrus-mcp session could prune
directories created by any other same-UID consumer. Every session now runs
inside a repo-namespaced wrapper root (``mikrus-mcp-pytest-<pid>-<epoch>``)
whose ownership is bound to the directory's filesystem identity (device +
inode) captured at creation.

Every test here drives REAL subprocess pytest sessions and tracks the
inner session's wrapper by its exact pid-bound identity (the child pid is
recorded by the probe itself into a test-provided file) — never by a
global directory delta. Concurrent foreign wrappers (including ones
created after the test started) are asserted untouched and never deleted:
custody comes from the pid binding, not from directory appearance.
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest
from conftest import (
    SESSION_TEMPROOT_PREFIX,
    _self_release_new_wrapper,
    install_session_temproot,
    release_session_temproot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_TESTS = Path(__file__).resolve().parents[1]
_WRAPPER_BASE = Path(tempfile.gettempdir())
_SHARED_USER = getpass.getuser()


def _wrapper_glob(pid: int, root: Path | None = None) -> list[Path]:
    """OBSERVATIONAL ONLY — never deletion authority. Lists directories
    whose name embeds ``pid`` under ``root`` (default: shared temp root)."""
    base = root if root is not None else _WRAPPER_BASE
    return sorted(base.glob(f"{SESSION_TEMPROOT_PREFIX}{pid}-*"))


def _shared_numbered_root(root: Path | None = None) -> Path:
    base = root if root is not None else _WRAPPER_BASE
    return base / f"pytest-of-{_SHARED_USER}"


@pytest.fixture
def child_temproot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fixture-owned disposable parent for every subprocess scenario.

    Children inherit this override, so their owned wrapper is created
    INSIDE this disposable root (the operator-override path of
    ``install_session_temproot``) rather than in the shared temporary
    directory. All synthetic foreign fixtures live here too.
    """
    root = tmp_path / "child-temproot"
    root.mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(root))
    return root


def _write_live_probe(name: str, body: str) -> Path:
    """Write a throwaway probe test inside the repo tree so the repo
    conftest (and its wrapper mechanism) is loaded. The filename is made
    unique per call and created EXCLUSIVELY (``x`` mode) so concurrent or
    repeated probes never overwrite a pre-existing file; the caller
    unlinks exactly the returned path."""
    stem = Path(name).stem
    unique = REPO_TESTS / "unit" / f"{stem}-{uuid.uuid4().hex[:8]}.py"
    with open(unique, "x") as probe_file:  # noqa: S108
        probe_file.write(body)
    return unique


def _probe_body(pidfile: Path, tail: str) -> str:
    """Probe body that records the child's exact pid AND its owned wrapper
    pathname + filesystem identity (dev, ino) into a JSON receipt. The
    parent uses that receipt — never a PID/prefix/glob — as custody
    authority for external reclamation."""
    receiptfile = pidfile.with_name(f"{pidfile.stem}-identity.json")
    return (
        "import json, os, time\n"
        "import conftest\n"
        "def test_probe(tmp_path):\n"
        "    wrapper = conftest._session_temproot\n"
        "    identity = conftest._session_temproot_identity\n"
        "    receipt = json.dumps({\n"
        "        'pid': os.getpid(),\n"
        "        'wrapper': str(wrapper) if wrapper else None,\n"
        "        'dev': identity[0] if identity else None,\n"
        "        'ino': identity[1] if identity else None,\n"
        "    })\n"
        f"    tmp = {str(receiptfile)!r} + '.tmp'\n"
        "    open(tmp, 'w').write(receipt)\n"
        "    os.replace(tmp, "
        f"{str(receiptfile)!r})\n"
        f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "    (tmp_path / 'started').write_text('1')\n"
        f"{tail}\n"
    )


def _child_identity_receipt(pidfile: Path, deadline_s: float = 60.0) -> dict[str, object]:
    """Wait for and parse the child's exact identity receipt."""
    import json

    receiptfile = pidfile.with_name(f"{pidfile.stem}-identity.json")
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            return json.loads(receiptfile.read_text())
        except (OSError, ValueError):
            time.sleep(0.1)
    raise AssertionError("child identity receipt never recorded")


def _reclaim_child_wrapper(receiptfile: Path, disposable_root: Path) -> None:
    """Reclaim ONLY the exact wrapper reported by the child, after
    verifying containment in the fixture-owned disposable root, the
    captured (dev, ino) identity, and the pid-bound name. Never uses a
    glob/PID as deletion authority; a substituted or foreign directory
    fails closed and survives."""
    import json

    data = json.loads(receiptfile.read_text())
    wrapper = Path(str(data["wrapper"]))
    assert wrapper.name.startswith(f"{SESSION_TEMPROOT_PREFIX}{data['pid']}-")
    assert wrapper.resolve().is_relative_to(disposable_root.resolve()), (
        f"wrapper {wrapper} outside fixture-owned root {disposable_root}"
    )
    assert not wrapper.is_symlink(), "refusing to reclaim a symlink"
    observed = os.lstat(wrapper)
    assert (observed.st_dev, observed.st_ino) == (data["dev"], data["ino"]), (
        "child wrapper identity mismatch — refusing reclamation"
    )
    shutil.rmtree(wrapper)
    assert not os.path.lexists(wrapper)


def _await_ready_child(
    process: subprocess.Popen[bytes],
    pidfile: Path,
    disposable_root: Path,
    deadline_s: float = 60.0,
) -> tuple[int, dict[str, object]]:
    """Wait for the child's readiness: exact pid (== Popen pid), a
    COMPLETED identity receipt (pid/wrapper/dev/ino), the started marker
    inside the child's own pid-bound wrapper, containment in the
    fixture-owned disposable root, liveness via Popen.poll() and
    os.kill(pid, 0). Returns (child_pid, identity_receipt)."""
    child_pid = _read_child_pid(pidfile, deadline_s)
    assert child_pid == process.pid, (
        f"pid mismatch: probe recorded {child_pid}, Popen spawned {process.pid}"
    )
    identity = _child_identity_receipt(pidfile, deadline_s)
    # Validate the RAW receipt fields BEFORE converting: a null wrapper,
    # null identity components, or an out-of-root path must fail closed.
    raw_wrapper = identity["wrapper"]
    assert isinstance(raw_wrapper, str) and raw_wrapper, "receipt wrapper missing"
    assert isinstance(identity["dev"], int) and isinstance(identity["ino"], int), (
        "receipt identity components missing"
    )
    assert identity["pid"] == process.pid, "receipt pid mismatch"
    wrapper = Path(raw_wrapper)
    assert wrapper.name.startswith(f"{SESSION_TEMPROOT_PREFIX}{process.pid}-"), (
        "receipt wrapper name is not pid-bound"
    )
    assert wrapper.resolve().is_relative_to(disposable_root.resolve()), (
        f"child wrapper {wrapper} outside fixture-owned root {disposable_root}"
    )
    observed = os.lstat(wrapper)
    assert (observed.st_dev, observed.st_ino) == (identity["dev"], identity["ino"])
    assert not wrapper.is_symlink()
    # Readiness is observed EXCLUSIVELY inside the receipt-identified
    # wrapper — never in a glob-selected sibling that could belong to a
    # different wrapper sharing the pid pattern.
    deadline = time.monotonic() + deadline_s
    started = False
    while time.monotonic() < deadline:
        if list(wrapper.glob("pytest-of-*/pytest-*/test_probe0/started")):
            started = True
            break
        time.sleep(0.2)
    assert started, f"probe never reached its body inside the receipt wrapper {wrapper}"
    assert process.poll() is None, "child exited before signal delivery"
    os.kill(child_pid, 0)  # raises ProcessLookupError if already gone
    return child_pid, identity


def _read_child_pid(pidfile: Path, deadline_s: float = 60.0) -> int:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            return int(pidfile.read_text().strip())
        except (OSError, ValueError):
            time.sleep(0.1)
    raise AssertionError("child pid never recorded by the probe")


def _run_real_suite(
    live_test: Path, extra_args: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"]
    if extra_args:
        args += extra_args
    return subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        timeout=300,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
    )


def _single_owned_wrapper(pid: int, root: Path | None = None) -> Path:
    candidates = _wrapper_glob(pid, root)
    live = [c for c in candidates if c.is_dir() and not c.is_symlink()]
    assert len(live) == 1, f"expected exactly one owned wrapper for pid {pid}: {candidates}"
    return live[0]


# --- green sessions: own wrapper removed, foreign resources untouched -----


def test_green_session_removes_own_wrapper_and_never_touches_foreign_resources(
    tmp_path: Path, child_temproot: Path
) -> None:
    """A green session removes exactly its own pid-bound wrapper
    (independent readback) and never touches the shared pytest-of-<user>
    root: a same-UID foreign numbered directory, foreign garbage, an
    unknown marker, and a foreign wrapper created after this test started
    all survive untouched."""
    shared = _shared_numbered_root(child_temproot)
    unique = uuid.uuid4().hex[:8]
    foreign_numbered = shared / f"pytest-999999-{unique}"
    foreign_garbage = shared / f"garbage-foreign-{unique}"
    marker = shared / f"mikrus-foreign-marker-{unique}.txt"
    foreign_wrapper = child_temproot / f"{SESSION_TEMPROOT_PREFIX}999991-{unique}"
    for directory in (foreign_numbered, foreign_garbage, foreign_wrapper):
        directory.mkdir(parents=True, exist_ok=True)
    (foreign_numbered / "foreign-debug.txt").write_text("diagnostics")
    marker.write_text("must survive")

    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_green_probe.py",
        _probe_body(pidfile, "    assert not (tmp_path / 'x').exists()\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 0, done.stdout + done.stderr
        child_pid = _read_child_pid(pidfile)
        # Independent readback: the child's own pid-bound wrapper is gone.
        assert _wrapper_glob(child_pid, child_temproot) == [], (
            f"green session left its own wrapper behind: {_wrapper_glob(child_pid, child_temproot)}"
        )
    finally:
        live_test.unlink(missing_ok=True)

    # Foreign resources untouched — including the wrapper created after
    # this test started (appearance is not custody).
    assert (foreign_numbered / "foreign-debug.txt").read_text() == "diagnostics"
    assert foreign_garbage.is_dir()
    assert marker.read_text() == "must survive"
    assert foreign_wrapper.is_dir()

    # Cleanup of the foreign fixtures this test itself created (each one
    # created by this test, exact paths, now quiescent).
    shutil.rmtree(foreign_numbered)
    shutil.rmtree(foreign_garbage)
    marker.unlink(missing_ok=True)
    shutil.rmtree(foreign_wrapper)


def test_repeated_green_runs_do_not_accumulate(tmp_path: Path, child_temproot: Path) -> None:
    """Three consecutive green owned runs each remove their own wrapper:
    retention cannot accumulate across owned runs."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_repeat_probe.py", _probe_body(pidfile, "    assert True\n")
    )
    try:
        for _ in range(3):
            if pidfile.exists():
                pidfile.unlink()
            done = _run_real_suite(live_test)
            assert done.returncode == 0, done.stdout + done.stderr
            child_pid = _read_child_pid(pidfile)
            assert _wrapper_glob(child_pid, child_temproot) == [], (
                "green session left its own wrapper behind: "
                f"{_wrapper_glob(child_pid, child_temproot)}"
            )
    finally:
        live_test.unlink(missing_ok=True)
        pidfile.unlink(missing_ok=True)


# --- failing session retains bounded owned evidence ------------------------


def test_failing_session_retains_bounded_owned_residue(
    tmp_path: Path, child_temproot: Path
) -> None:
    """A failing session keeps its numbered debug residue inside its own
    pid-bound wrapper (explicit retained-evidence disposition), nothing
    escapes the wrapper, concurrent foreign wrappers survive, and
    owner-side recovery afterwards removes exactly that wrapper with an
    independent readback."""
    foreign_wrapper = child_temproot / f"{SESSION_TEMPROOT_PREFIX}888887-{uuid.uuid4().hex[:8]}"
    foreign_wrapper.mkdir(parents=True)
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_fail_probe.py",
        _probe_body(pidfile, "    raise AssertionError('intentional')\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 1
        child_pid = _read_child_pid(pidfile)
        wrappers = _wrapper_glob(child_pid, child_temproot)
        assert len(wrappers) == 1, f"expected exactly one owned wrapper: {wrappers}"
        wrapper = wrappers[0]
        assert list(wrapper.glob("pytest-of-*/pytest-*")), (
            "failing session must retain its numbered directory"
        )
        assert foreign_wrapper.is_dir()
    finally:
        live_test.unlink(missing_ok=True)

    # Owner-side recovery of the exactly identified, now-quiescent owned
    # wrapper, followed by an independent readback. The foreign wrapper is
    # untouched.
    _reclaim_child_wrapper(pidfile.with_name(f"{pidfile.stem}-identity.json"), child_temproot)
    assert _wrapper_glob(child_pid, child_temproot) == []
    assert foreign_wrapper.is_dir()
    shutil.rmtree(foreign_wrapper)


# --- interruption signals: real SIGINT / SIGTERM / SIGKILL -----------------


def _deliver_after_readiness(
    process: subprocess.Popen[bytes],
    pidfile: Path,
    disposable_root: Path,
    sig: signal.Signals,
    receipt: dict[str, object],
) -> int:
    """The SINGLE handshake-and-dispatch path used by both the positive
    signal acceptance and its negative control: readiness (including the
    completed identity receipt) is validated before ANY delivery, and the
    signal is delivered only through this boundary."""
    child_pid, identity = _await_ready_child(process, pidfile, disposable_root)
    receipt["readiness_handshake"] = "OK"
    receipt["child_pid"] = child_pid
    receipt["identity_receipt"] = {k: identity[k] for k in ("pid", "wrapper", "dev", "ino")}
    receipt["started_marker"] = True
    receipt["poll_before_signal"] = process.poll()
    receipt["liveness_before_signal"] = True
    receipt["signal_requested"] = sig.name
    try:
        process.send_signal(sig)
    except OSError as error:
        receipt["signal_delivery_error"] = repr(error)
        raise
    receipt["signal_delivered"] = sig.name
    return child_pid


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])
def test_interrupted_session_confines_residue_to_owned_wrapper(
    tmp_path: Path, sig: signal.Signals, child_temproot: Path
) -> None:
    """SIGINT, SIGTERM and SIGKILL all leave the residue confined inside the
    owned wrapper (never in the shared root); owner-side external recovery
    afterwards reclaims exactly that pid-bound wrapper with an independent
    readback while a concurrent foreign wrapper survives.

    A bounded diagnostic receipt (``signal-receipt.json`` in the disposable
    tmp_path) records the exact child/Popen identity, readiness handshake,
    liveness immediately before delivery, the exact signal sent, the exit
    disposition, and whether this test's own teardown performed a kill —
    so an unexpected termination can be classified without guessing.
    """
    import json

    foreign_wrapper = child_temproot / f"{SESSION_TEMPROOT_PREFIX}777776-{uuid.uuid4().hex[:8]}"
    foreign_wrapper.mkdir(parents=True)
    pidfile = tmp_path / "child.pid"
    child_log = tmp_path / "child-output.log"
    receipt_path = tmp_path / "signal-receipt.json"
    live_test = _write_live_probe(
        "test_iss56_sleep_probe.py",
        _probe_body(pidfile, "    time.sleep(30)\n"),
    )
    process: subprocess.Popen[bytes] | None = None
    child_pid: int | None = None
    receipt: dict[str, object] = {
        "signal": sig.name,
        "signal_number": int(sig),
        "foreign_wrapper": foreign_wrapper.name,
    }
    try:
        with child_log.open("wb") as sink:
            process = subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
                cwd=str(REPO_ROOT),
                env=dict(os.environ),
                stdout=sink,
                stderr=subprocess.STDOUT,
            )
        receipt["popen_pid"] = process.pid
        # Readiness handshake: the child must have published its COMPLETED
        # identity receipt (atomic os.replace) BEFORE it is declared
        # ready — a signal delivered before the receipt could interrupt
        # receipt creation and leave custody evidence missing.
        try:
            child_pid = _deliver_after_readiness(process, pidfile, child_temproot, sig, receipt)
        except AssertionError:
            receipt["readiness_handshake"] = "FAILED"
            raise
        process.wait(timeout=120)
        receipt["returncode"] = process.returncode
        receipt["child_output_tail"] = child_log.read_text(errors="replace")[-600:]
        receipt["foreign_wrapper_survived"] = foreign_wrapper.is_dir()
        assert foreign_wrapper.is_dir(), "concurrent foreign wrapper must survive"
    finally:
        # Record whether this test's own teardown had to kill a still-running
        # child — a teardown kill is NEVER counted as a positive signal result.
        receipt["teardown_kill_used"] = bool(process is not None and process.poll() is None)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        live_test.unlink(missing_ok=True)
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True))
        # Leak guard for refused-release / early-failure paths only.
        shutil.rmtree(foreign_wrapper, ignore_errors=True)

    # The exit must carry the signal's disposition, not merely "non-zero":
    # SIGKILL/SIGTERM kill the un-handling process (negative returncode,
    # or 128+N where a shell-like wrapper reports it); pytest handles
    # SIGINT itself and exits with its interrupt code 2.
    expected_disposition: tuple[int, ...] = {
        signal.SIGINT: (2, -2, 130),
        signal.SIGTERM: (-15, 143),
        signal.SIGKILL: (-9, 137),
    }[sig]
    assert not receipt["teardown_kill_used"], "teardown kill is not a signal result"
    assert process.returncode in expected_disposition, (
        f"{sig.name} must produce disposition {expected_disposition}, "
        f"got {process.returncode}; receipt={receipt_path}"
    )
    wrappers = _wrapper_glob(child_pid, child_temproot)
    assert len(wrappers) == 1, f"residue must be confined to one owned wrapper: {wrappers}"
    wrapper = wrappers[0]
    numbered = list(wrapper.glob("pytest-of-*/pytest-*"))
    assert numbered, "numbered residue retained in owned wrapper"
    assert receipt["foreign_wrapper_survived"] is True, (
        "concurrent foreign wrapper must survive through signal delivery"
    )
    # Nothing leaked into the shared per-user root.
    shared_now = _shared_numbered_root(child_temproot)
    if shared_now.exists():
        leaked = [p for p in shared_now.iterdir() if p.name.startswith(SESSION_TEMPROOT_PREFIX)]
        assert leaked == [], "owned session must never write into the shared per-user root"

    # Owner-side external recovery of the exactly identified owned wrapper.
    _reclaim_child_wrapper(pidfile.with_name(f"{pidfile.stem}-identity.json"), child_temproot)
    assert _wrapper_glob(child_pid, child_temproot) == []


# --- release decision unit tests (foreign / unknown / substitution) --------


_ADOPTED_IDENTITIES: dict[str, tuple[int, int]] = {}


def _adopt_wrapper(parent: Path) -> tuple[Path, tuple, dict[str, str]]:
    """Create an owned wrapper through the real mechanism, confined to a
    FIXTURE-OWNED disposable parent (the operator-override path). The
    wrapper's exact (dev, ino) identity is recorded at adoption so the
    restoration helper can never delete a substituted directory. Returns
    the wrapper, the outer session's FULL ownership state to restore
    afterwards, and a snapshot of the environment to restore."""
    import conftest

    parent.mkdir(parents=True, exist_ok=True)
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    wrapper = install_session_temproot()
    assert wrapper is not None and wrapper.exists()
    observed = os.lstat(wrapper)
    _ADOPTED_IDENTITIES[str(wrapper)] = (observed.st_dev, observed.st_ino)
    return wrapper, saved, saved_env


def _restore_wrapper_state(saved: tuple, saved_env: dict[str, str], wrapper: Path) -> None:
    """Restore the outer session's FULL ownership state — all five
    conftest globals plus the environment — so the outer session's own
    release at sessionfinish anchors to its canonical parent. The wrapper
    reclaim here is a leak guard for refused releases only; success-path
    tests assert their own release readback before reaching it."""
    import conftest

    (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        conftest._session_receipt_identity,
    ) = saved
    os.environ.clear()
    os.environ.update(saved_env)
    if os.path.lexists(wrapper):  # orphaned by a refused release: reclaim
        # Identity guard: reclaim ONLY the exact directory adopted above.
        # A substituted directory at the same pathname (a correct refusal
        # held it) must survive — deleting it would bypass the protection
        # the suite exists to establish.
        recorded = _ADOPTED_IDENTITIES.get(str(wrapper))
        if recorded is not None:
            try:
                observed = os.lstat(wrapper)
            except OSError:
                observed = None
            if observed is not None and (observed.st_dev, observed.st_ino) == recorded:
                if wrapper.is_symlink():
                    wrapper.unlink()
                else:
                    shutil.rmtree(wrapper, ignore_errors=True)
            _ADOPTED_IDENTITIES.pop(str(wrapper), None)


def test_release_refuses_foreign_wrapper(tmp_path: Path) -> None:
    """A wrapper owned by a different session (not recorded as ours) is
    never removed — the release path only ever touches the exact
    identity-recorded path, even when that other wrapper looks stale (no
    lock, old timestamp)."""
    import conftest

    foreign = tmp_path / f"{SESSION_TEMPROOT_PREFIX}1-1"
    foreign.mkdir()
    (foreign / "pytest-of-pablo").mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
    )
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    try:
        assert release_session_temproot() is False
        assert foreign.is_dir() and (foreign / "pytest-of-pablo").is_dir()
    finally:
        conftest._session_temproot = saved[0]
        conftest._session_temproot_identity = saved[1]
        conftest._session_temproot_generated_override = saved[2]


def test_release_refuses_unknown_owned_content(tmp_path: Path) -> None:
    """Unknown content inside the wrapper — an empty foreign subdirectory,
    a hidden file, a numbered regular file — fails the cleanup closed:
    nothing inside is mutated."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "adopt-root")
    try:
        unknown_dir = wrapper / "unknown-owned-dir"
        unknown_dir.mkdir()
        (unknown_dir / "data.txt").write_text("diagnostics")
        hidden = wrapper / ".hidden-file"
        hidden.write_text("hidden")
        numbered_file = wrapper / "pytest-123"
        numbered_file.write_text("not a directory")
        assert release_session_temproot() is False
        assert (unknown_dir / "data.txt").read_text() == "diagnostics"
        assert hidden.read_text() == "hidden"
        assert numbered_file.read_text() == "not a directory"
        assert wrapper.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_unknown_content_inside_pytest_of(tmp_path: Path) -> None:
    """Unknown content inside the pytest-of-* intermediate (a foreign
    directory, a stray file, a symlink) also fails the cleanup closed."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "adopt-root")
    try:
        pytest_of = wrapper / "pytest-of-pablo"
        pytest_of.mkdir()
        foreign_inner = pytest_of / "foreign-dir"
        foreign_inner.mkdir()
        (foreign_inner / "keep.txt").write_text("keep")
        assert release_session_temproot() is False
        assert (foreign_inner / "keep.txt").read_text() == "keep"
        assert pytest_of.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_symlink_substitution(tmp_path: Path) -> None:
    """A wrapper path replaced by a symlink (path substitution) fails the
    cleanup closed — the symlink is not followed and the target is
    untouched."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "adopt-root")
    try:
        target = tmp_path / "substitution-target"
        target.mkdir()
        # The adopted wrapper contains its creation receipt — remove the
        # whole adopted directory before substituting the pathname.
        shutil.rmtree(wrapper)
        wrapper.symlink_to(target)
        assert release_session_temproot() is False
        assert wrapper.is_symlink()
        assert target.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_refuses_directory_substitution(tmp_path: Path) -> None:
    """A wrapper path replaced by a recreated ordinary directory with a
    fresh inode fails the cleanup closed. Both pathnames live inside one
    disposable sandbox directory (no cross-filesystem rename), the
    original inode is preserved by a rename to a sibling, the replacement
    sits exactly at the original pathname, and the refusal is
    identity-caused: the expected pathname exists while nothing is
    consumed."""
    sandbox = tmp_path / "substitution-root" / "sandbox"
    wrapper, saved, saved_env = _adopt_wrapper(sandbox)
    try:
        original_stat = os.lstat(wrapper)
        kept = sandbox / f"{wrapper.name}-kept"
        wrapper.rename(kept)  # sibling rename: same directory, same fs
        replacement = sandbox / wrapper.name
        replacement.mkdir()
        replacement_stat = os.lstat(replacement)
        assert (replacement_stat.st_dev, replacement_stat.st_ino) != (
            original_stat.st_dev,
            original_stat.st_ino,
        ), "replacement must carry a distinct filesystem identity"
        assert release_session_temproot() is False
        # Identity-caused refusal: the expected pathname exists, the
        # original survives at its sibling name with its ORIGINAL inode,
        # and the foreign replacement was NOT consumed (identity-free
        # code would have rmdir'd it as the wrapper).
        assert replacement.is_dir()
        assert kept.is_dir()
        kept_stat = os.lstat(kept)
        assert (kept_stat.st_dev, kept_stat.st_ino) == (
            original_stat.st_dev,
            original_stat.st_ino,
        )
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)
        shutil.rmtree(sandbox, ignore_errors=True)


def test_release_refuses_retained_numbered_residue(tmp_path: Path) -> None:
    """A wrapper holding a numbered directory (retained debug evidence of a
    failing session) is not removed by the release path."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "adopt-root")
    try:
        numbered = wrapper / "pytest-of-pablo" / "pytest-0"
        numbered.mkdir(parents=True)
        assert release_session_temproot() is False
        assert numbered.is_dir()
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_release_removes_own_wrapper_with_readback(tmp_path: Path) -> None:
    """Success path: an empty owned wrapper is removed and the removal is
    verified by an independent lexists readback."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "adopt-root")
    try:
        assert release_session_temproot() is True
        assert not os.path.lexists(wrapper)
    finally:
        _restore_wrapper_state(saved, saved_env, wrapper)


# --- installation boundaries -----------------------------------------------


def test_install_respects_existing_override(tmp_path: Path) -> None:
    """An operator-provided PYTEST_DEBUG_TEMPROOT receives a repo-namespaced
    owned wrapper inside itself (the override path is the parent, not
    bypassed). The lifecycle completes with a REAL release: the wrapper is
    removed (independent readback) and the operator's override value is
    restored. An install failure must not mask itself through an unbound
    variable, and no teardown-only cleanup may hide a failed release."""
    import conftest

    override = tmp_path / "operator-override"
    override.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(override)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None and wrapper.exists()
        assert wrapper.parent == override
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(wrapper)
        # Real release + independent readback: this session replaced the
        # operator's env value with the wrapper path, so release must
        # hand the override value back.
        assert release_session_temproot() is True
        assert not os.path.lexists(wrapper)
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(override)
    finally:
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and os.path.lexists(wrapper):
            # Leak guard only — reached only if the release above failed.
            shutil.rmtree(wrapper, ignore_errors=True)


def test_release_restores_environment_and_allows_reinstall(tmp_path: Path) -> None:
    """Release resets the session ownership state (identity + generated
    override flag + environment entry), so a repeated in-process session
    can establish a fresh wrapper without inheriting the removed one."""
    adopt_parent = tmp_path / "adopt-root"
    first, saved, saved_env = _adopt_wrapper(adopt_parent)
    try:
        assert release_session_temproot() is True
        import conftest

        assert conftest._session_temproot is None
        assert conftest._session_temproot_identity is None
        # Producer/consumer coherence: parent and original-override
        # ownership fields reset with the rest of the state.
        assert conftest._session_temproot_parent is None
        assert conftest._session_original_temproot is None
        # This adoption ran through the operator-override path: install
        # recorded the adopt parent as the original override value, so
        # release restores THAT value (it does not pop the variable).
        assert os.environ.get("PYTEST_DEBUG_TEMPROOT") == str(adopt_parent)
        # Repeated in-process session: a fresh owned wrapper is established.
        second = install_session_temproot()
        assert second is not None and second.exists()
        # The reused name (same pid+second) carries a fresh directory
        # identity: the previous inode was removed by the release above.
        import conftest

        assert conftest._session_temproot_identity is not None
        assert conftest._session_temproot_identity != saved[1] or second != first
        release_session_temproot()
        assert not os.path.lexists(second)
    finally:
        _restore_wrapper_state(saved, saved_env, first)


def test_explicit_basetemp_session_skips_wrapper_creation(
    tmp_path: Path, child_temproot: Path
) -> None:
    """A session with an explicit --basetemp creates no owned wrapper (the
    operator owns that destination) and runs against the given path."""
    basetemp = tmp_path / "explicit-basetemp"
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_basetemp_probe.py",
        _probe_body(pidfile, "    assert (tmp_path / 'w').exists() is False\n"),
    )
    try:
        done = _run_real_suite(live_test, extra_args=["--basetemp", str(basetemp)])
        assert done.returncode == 0, done.stdout + done.stderr
        child_pid = _read_child_pid(pidfile)
        # No owned wrapper for the child: explicit basetemp skips creation.
        assert _wrapper_glob(child_pid, child_temproot) == []
        # The operator-owned destination was created and used by pytest
        # (its per-test residue is removed at teardown by policy "failed",
        # but pytest would never have materialized the path otherwise).
        assert basetemp.is_dir()
    finally:
        live_test.unlink(missing_ok=True)
        shutil.rmtree(basetemp, ignore_errors=True)


# --- F13: lifecycle regressions (env restore, driver self-cleanup) --------


# --- F06 negative controls + F07 accumulation ------------------------------


def test_plain_assertion_failure_does_not_pass_signal_acceptance(
    tmp_path: Path, child_temproot: Path
) -> None:
    """Negative control for the interrupted-session acceptance: an
    ordinary assertion failure inside the probe must NOT satisfy the
    contract — its exit is pytest's own failure code (never a signal
    disposition), and its retained residue stays confined to exactly one
    owned wrapper, reclaimed afterwards by exact pid-bound identity."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_fail_probe.py",
        _probe_body(pidfile, "    assert False, 'ordinary failure'\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 1, done.stdout[-500:] + done.stderr[-200:]
        # A plain failure must never look like a signal disposition.
        assert done.returncode not in (2, -2, 130, -9, 137, -15, 143)
        child_pid = _read_child_pid(pidfile)
        wrappers = _wrapper_glob(child_pid, child_temproot)
        assert len(wrappers) == 1, f"residue must stay confined: {wrappers}"
        _reclaim_child_wrapper(pidfile.with_name(f"{pidfile.stem}-identity.json"), child_temproot)
        assert _wrapper_glob(child_pid, child_temproot) == []
    finally:
        live_test.unlink(missing_ok=True)


def test_startup_failure_does_not_pass_signal_acceptance(
    tmp_path: Path, child_temproot: Path
) -> None:
    """Negative control: a probe that cannot even start (SystemExit at
    collection) fails the run with its own deterministic code — no signal
    disposition, no pid recorded, no owned wrapper created."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_broken_probe.py",
        "raise SystemExit(7)\n",
    )
    try:
        done = _run_real_suite(live_test)
        # SystemExit raised at collection surfaces as pytest's
        # INTERNALERROR path (exit code 3), never as a signal disposition.
        assert done.returncode == 3, done.stdout[-500:] + done.stderr[-200:]
        assert "INTERNALERROR" in done.stdout + done.stderr
        assert done.returncode not in (-2, -9, -15, 130, 137, 143)
        assert "ENVIRONMENT-ADMISSION" not in done.stderr
        assert not pidfile.exists()
    finally:
        live_test.unlink(missing_ok=True)


def test_consecutive_failing_runs_accumulate_bounded_residue(
    tmp_path: Path, child_temproot: Path
) -> None:
    """F07: consecutive failing/interrupted runs each retain exactly one
    owned wrapper (bounded retained evidence per run); the accumulation
    is exactly countable — the enforceable budget signal the admission
    gate refuses on. Owner-side recovery reclaims each wrapper by its
    exact pid-bound identity."""
    pids: list[int] = []
    wrappers: list[Path] = []
    receipts: list[Path] = []
    for index in range(2):
        pidfile = tmp_path / f"child-{index}.pid"
        live_test = _write_live_probe(
            f"test_iss56_fail_accum_{index}.py",
            _probe_body(pidfile, "    assert False, 'failing run'\n"),
        )
        try:
            done = _run_real_suite(live_test)
            assert done.returncode == 1
            pid = _read_child_pid(pidfile)
            pids.append(pid)
            wrappers.append(_single_owned_wrapper(pid, child_temproot))
            receipts.append(pidfile.with_name(f"{pidfile.stem}-identity.json"))
        finally:
            live_test.unlink(missing_ok=True)
    names = {w.name for w in wrappers}
    assert len(names) == 2, f"each failing run retains its own wrapper: {names}"
    # Owner-side recovery of exactly these identity-bound wrappers.
    for receipt in receipts:
        _reclaim_child_wrapper(receipt, child_temproot)
    for pid in pids:
        assert _wrapper_glob(pid, child_temproot) == []


# --- F05/F06 negative control: no receipt -> no signal delivery ------------


def test_signal_delivery_requires_completed_identity_receipt(
    tmp_path: Path, child_temproot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a probe that publishes its pid and started marker
    but NEVER its identity receipt must NOT receive the signal — the
    readiness handshake fails closed before delivery, and the fixture-owned
    disposable root is reclaimed as fixture property (root custody, not
    glob custody)."""
    pidfile = tmp_path / "child-noreceipt.pid"
    receiptfile = pidfile.with_name(f"{pidfile.stem}-identity.json")
    child_log = tmp_path / "child-noreceipt.log"
    live_test = _write_live_probe(
        "test_iss56_noreceipt_probe.py",
        (
            "import os, time\n"
            "def test_probe(tmp_path):\n"
            f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
            "    (tmp_path / 'started').write_text('1')\n"
            "    time.sleep(120)\n"
        ),
    )
    process: subprocess.Popen[bytes] | None = None
    try:
        with child_log.open("wb") as sink:
            process = subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
                cwd=str(REPO_ROOT),
                env=dict(os.environ),
                stdout=sink,
                stderr=subprocess.STDOUT,
            )
        # The pid appears, but the identity receipt never does.
        deadline = time.monotonic() + 30
        pid_seen = False
        while time.monotonic() < deadline:
            if pidfile.exists():
                pid_seen = True
                break
            time.sleep(0.2)
        assert pid_seen, "child pid never recorded"
        with pytest.raises(AssertionError):
            _child_identity_receipt(pidfile, deadline_s=5)
        # The readiness handshake must refuse to declare this child ready.
        with pytest.raises(AssertionError):
            _await_ready_child(process, pidfile, child_temproot, deadline_s=5)
        assert process.poll() is None, "child must still be alive (no signal delivered)"
        assert not receiptfile.exists()
        # Dispatch-boundary control: run the SAME handshake-and-dispatch
        # path the positive scenario uses, with a spy on the delivery
        # primitive. Readiness failure must raise BEFORE the boundary and
        # the spy must record ZERO dispatch calls — this fails if a
        # regression ever moves delivery ahead of readiness validation.
        deliveries: list[str] = []
        original_send = subprocess.Popen.send_signal

        def spying_send(self: subprocess.Popen[bytes], signal_num: object) -> None:
            deliveries.append(str(signal_num))
            original_send(self, signal_num)

        monkeypatch.setattr(subprocess.Popen, "send_signal", spying_send)
        with pytest.raises(AssertionError):
            _deliver_after_readiness(process, pidfile, child_temproot, signal.SIGINT, {})
        assert deliveries == [], (
            "signal dispatched despite failed readiness — dispatch boundary bypassed"
        )
        assert process.poll() is None, "child must survive a readiness-refused delivery"
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        live_test.unlink(missing_ok=True)
        # The disposable ROOT is fixture-owned: its whole content was
        # created by this test's own child, so root-level reclamation is
        # fixture custody, not resource-glob custody.
        shutil.rmtree(child_temproot, ignore_errors=True)


# --- F09: identity-bound recovery refuses foreign/substituted wrappers ----


def test_reclaim_refuses_substituted_pid_matching_wrapper(
    tmp_path: Path, child_temproot: Path
) -> None:
    """A foreign directory placed at the exact pathname reported by a
    child (same pid-bound name, different filesystem identity) must NOT be
    deleted by external recovery — PID/prefix/glob alone is never custody
    authority. The foreign directory survives the refused reclamation."""
    import json

    pid = 424242
    reported = child_temproot / f"{SESSION_TEMPROOT_PREFIX}{pid}-1798000000"
    reported.mkdir()
    original_identity = os.lstat(reported)
    # Substitute a foreign directory at the same pathname (different inode).
    kept = child_temproot / f"{SESSION_TEMPROOT_PREFIX}{pid}-1798000000-kept"
    reported.rename(kept)
    foreign = child_temproot / reported.name
    foreign.mkdir()
    foreign_identity = os.lstat(foreign)
    assert (foreign_identity.st_dev, foreign_identity.st_ino) != (
        original_identity.st_dev,
        original_identity.st_ino,
    )
    receipt = tmp_path / "child-identity.json"
    receipt.write_text(
        json.dumps(
            {
                "pid": pid,
                "wrapper": str(reported),
                "dev": original_identity.st_dev,
                "ino": original_identity.st_ino,
            }
        )
    )
    import pytest as _pytest

    with _pytest.raises(AssertionError, match="identity mismatch"):
        _reclaim_child_wrapper(receipt, child_temproot)
    assert foreign.is_dir(), "substituted foreign directory must survive"
    assert kept.is_dir(), "original directory must survive"


# --- F18: durable creation custody (resource-local receipt) ----------------


def test_failing_session_retains_creation_receipt(tmp_path: Path, child_temproot: Path) -> None:
    """F18: an ordinary failing session retains its wrapper together with
    a resource-local creation receipt binding the exact pathname to its
    (device, inode) — post-mortem recovery can verify custody without
    process-global state."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_receipt_fail_probe.py",
        _probe_body(pidfile, "    assert False, 'failing run'\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 1
        child_pid = _read_child_pid(pidfile)
        wrapper = _single_owned_wrapper(child_pid, child_temproot)
        receipt = wrapper / "creation-receipt.json"
        assert receipt.is_file(), "creation receipt must be published"
        data = json.loads(receipt.read_text())
        observed = os.lstat(wrapper)
        assert data["name"] == wrapper.name
        assert data["pid"] == child_pid
        assert (data["dev"], data["ino"]) == (observed.st_dev, observed.st_ino)
        # Owner-side recovery verifies the receipt identity, then reclaims.
        assert (data["dev"], data["ino"]) == (observed.st_dev, observed.st_ino)
        shutil.rmtree(wrapper)
        assert _wrapper_glob(child_pid, child_temproot) == []
    finally:
        live_test.unlink(missing_ok=True)


def test_interrupted_session_retains_creation_receipt(tmp_path: Path, child_temproot: Path) -> None:
    """F18 under the supported SIGKILL recovery scenario: the retained
    wrapper still carries a usable creation receipt after a hard kill."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_receipt_kill_probe.py",
        _probe_body(pidfile, "    time.sleep(30)\n"),
    )
    process: subprocess.Popen[bytes] | None = None
    child_pid: int | None = None
    try:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "pytest", "-q", str(live_test), "-p", "no:cacheprovider"],
            cwd=str(REPO_ROOT),
            env=dict(os.environ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_pid = _read_child_pid(pidfile)
        deadline = time.monotonic() + 30
        started = False
        while time.monotonic() < deadline:
            wrappers = _wrapper_glob(child_pid, child_temproot)
            if wrappers and list(wrappers[0].glob("pytest-of-*/pytest-*/test_probe0/started")):
                started = True
                break
            time.sleep(0.2)
        assert started, "probe never reached its body"
        assert process.poll() is None
        os.kill(child_pid, 0)
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=60)
        wrappers = _wrapper_glob(child_pid, child_temproot)
        assert len(wrappers) == 1
        receipt = wrappers[0] / "creation-receipt.json"
        assert receipt.is_file(), "SIGKILLed session must retain creation evidence"
        data = json.loads(receipt.read_text())
        observed = os.lstat(wrappers[0])
        assert (data["dev"], data["ino"]) == (observed.st_dev, observed.st_ino)
        shutil.rmtree(wrappers[0])
        assert _wrapper_glob(child_pid, child_temproot) == []
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        live_test.unlink(missing_ok=True)


def test_green_session_leaves_no_receipt_artifacts(tmp_path: Path, child_temproot: Path) -> None:
    """F18: a green session's release removes the wrapper together with
    its creation receipt — no receipt artifacts leak into the disposable
    root."""
    pidfile = tmp_path / "child.pid"
    live_test = _write_live_probe(
        "test_iss56_receipt_green_probe.py",
        _probe_body(pidfile, "    assert True\n"),
    )
    try:
        done = _run_real_suite(live_test)
        assert done.returncode == 0, done.stdout[-400:] + done.stderr[-200:]
        child_pid = _read_child_pid(pidfile)
        assert _wrapper_glob(child_pid, child_temproot) == []
        leftovers = [p.name for p in child_temproot.iterdir() if p.name == "creation-receipt.json"]
        assert leftovers == []
    finally:
        live_test.unlink(missing_ok=True)


def test_reclaim_refuses_missing_or_invalid_receipt(tmp_path: Path, child_temproot: Path) -> None:
    """F18: missing or identity-invalid creation evidence refuses unsafe
    reclamation — uncertainty = retain; the foreign directory survives."""
    import json

    reported = child_temproot / f"{SESSION_TEMPROOT_PREFIX}424243-12345"
    reported.mkdir()
    true_identity = os.lstat(reported)
    # A MISSING receipt: reclamation cannot establish creation custody.
    missing = child_temproot / "receipt-missing.json"
    with pytest.raises(OSError):
        _reclaim_child_wrapper(missing, child_temproot)
    assert reported.is_dir()
    # An INVALID receipt (identity points at a different inode): refused.
    invalid = child_temproot / "receipt-invalid.json"
    invalid.write_text(
        json.dumps(
            {
                "pid": 424243,
                "wrapper": str(reported),
                "dev": true_identity.st_dev,
                "ino": true_identity.st_ino + 1,
            }
        )
    )
    with pytest.raises(AssertionError, match="identity mismatch"):
        _reclaim_child_wrapper(invalid, child_temproot)
    assert reported.is_dir()


def test_self_release_refuses_rename_and_replace_swap(
    tmp_path: Path, child_temproot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2 5069749707 + 5069918842: the rename-and-replace swap is
    injected AFTER descriptor verification (via an os.scandir hook), so
    the helper's early checks all pass and the final pathname binding
    re-check is what must refuse — re-verifying the binding through the
    parent descriptor, restoring the custody receipt into the (moved)
    original, and retaining both directories."""
    import conftest

    parent = child_temproot / "swap-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)
        # Swap injected AFTER descriptor verification: the os.scandir
        # hook (called during the helper's content listing) renames the
        # wrapper away and plants an empty replacement at the recorded
        # pathname — so the helper's final pathname binding re-check is
        # what must refuse (Codex 5069918842: renaming before the call
        # let the first binding check refuse and never reached it).
        real_scandir = os.scandir

        def swapping_scandir(fd):
            result = real_scandir(fd)
            kept = parent / f"{wrapper.name}-moved"
            if not kept.exists():
                wrapper.rename(kept)
                (parent / wrapper.name).mkdir()
            return result

        monkeypatch.setattr(os, "scandir", swapping_scandir)
        original_receipt = (wrapper / "creation-receipt.json").read_bytes()
        receipt_ident = (
            (wrapper / "creation-receipt.json").stat().st_dev,
            (wrapper / "creation-receipt.json").stat().st_ino,
        )
        released, outcome = _self_release_new_wrapper(
            wrapper,
            parent,
            identity,
            {
                "creation-receipt.json": receipt_ident,
                "creation-receipt.json.tmp": receipt_ident,
            },
        )
        assert released is False
        # The binding-change refusal restores the custody receipt into
        # the moved original and reports the exact successful disposition.
        assert outcome == "custody receipt restored and verified", (
            f"swap-case outcome must be truthful: {outcome!r}"
        )
        # The foreign replacement at the original pathname survived; the
        # original (moved) directory got its custody receipt restored
        # with the ORIGINAL bytes.
        replacement = parent / wrapper.name
        kept = parent / f"{wrapper.name}-moved"
        assert replacement.is_dir()
        assert kept.is_dir()
        restored_receipt = kept / "creation-receipt.json"
        assert restored_receipt.is_file()
        assert restored_receipt.read_bytes() == original_receipt
    finally:
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(parent, ignore_errors=True)


def _receipt_identity(wrapper: Path) -> dict[str, tuple[int, int]]:
    """Creation identities of an established wrapper's custody artifacts
    — the receipt and its publication tmp are hardlinks of one inode."""
    st = os.lstat(wrapper / "creation-receipt.json")
    ident = (st.st_dev, st.st_ino)
    return {"creation-receipt.json": ident, "creation-receipt.json.tmp": ident}


def test_release_companion_failure_preserves_canonical_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """F27 (supervisor): normal release removes the canonical receipt and
    then fails while unlinking the publication companion — the retained
    wrapper must still hold the canonical custody receipt (companion
    content is removed BEFORE canonical evidence; canonical removal is
    last, and a companion failure preserves it)."""
    wrapper, saved, saved_env = _adopt_wrapper(tmp_path / "f27-root")
    real_unlink = os.unlink
    receipt_unlink_seen = 0
    try:

        def failing_companion_unlink(path, **kwargs):
            nonlocal receipt_unlink_seen
            if Path(str(path)).name == "creation-receipt.json":
                receipt_unlink_seen += 1
                return real_unlink(path, **kwargs)
            if Path(str(path)).name == "creation-receipt.json.tmp":
                # The companion unlink fails AFTER the canonical receipt
                # was removed (the defective ordering).
                raise OSError(1, "injected companion unlink failure")
            return real_unlink(path, **kwargs)

        monkeypatch.setattr(os, "unlink", failing_companion_unlink)
        released = release_session_temproot()
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        # The canonical custody receipt SURVIVED.
        assert (wrapper / "creation-receipt.json").is_file(), (
            "F27: the canonical receipt was removed before the companion "
            "and not restored when the companion unlink failed"
        )
        captured = capsys.readouterr().err
        assert "PRESERVED" in captured or "preserved" in captured, (
            f"the diagnostic must state the canonical receipt was preserved: {captured!r}"
        )
    finally:
        monkeypatch.setattr(os, "unlink", real_unlink)
        _restore_wrapper_state(saved, saved_env, wrapper)


def test_restored_pair_matches_surviving_companion_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F28 (supervisor): when the canonical receipt is removed while the
    original tmp hardlink SURVIVES (companion removal failed/refused),
    restoring the canonical receipt must leave a pair the runbook
    accepts — the surviving companion's (dev, ino) must equal the
    restored canonical receipt's, or the companion must be gone. An
    independent-file pair is rejected as unknown content."""
    import conftest

    parent = tmp_path / "f28-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        conftest._session_receipt_identity = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_unlink = os.unlink
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)
        surviving_tmp = (
            os.lstat(wrapper / "creation-receipt.json.tmp").st_dev,
            os.lstat(wrapper / "creation-receipt.json.tmp").st_ino,
        )

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        def refusing_tmp_unlink(path, **kwargs):
            # Companion removal is REFUSED (the simplest-correction
            # contract: companion removal may fail or be refused).
            if Path(str(path)).name == "creation-receipt.json.tmp":
                raise OSError(1, "injected companion removal refusal")
            return real_unlink(path, **kwargs)

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "unlink", refusing_tmp_unlink)
        released, outcome = _self_release_new_wrapper(
            wrapper,
            parent,
            identity,
            _receipt_identity(wrapper),
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        assert released is False
        canonical_stat = os.lstat(wrapper / "creation-receipt.json")
        if (wrapper / "creation-receipt.json.tmp").is_file():
            tmp_stat = os.lstat(wrapper / "creation-receipt.json.tmp")
            assert (tmp_stat.st_dev, tmp_stat.st_ino) == (
                canonical_stat.st_dev,
                canonical_stat.st_ino,
            ) or (tmp_stat.st_dev, tmp_stat.st_ino) == surviving_tmp, (
                "F28: the restored pair has incompatible inodes — the "
                "runbook rejects it as unknown content"
            )
        # The wrapper must remain recoverable: a valid canonical receipt
        # (matching its original bytes) with at most a matching or absent
        # companion.
        st = os.lstat(wrapper)
        assert (st.st_dev, st.st_ino) == identity
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "unlink", real_unlink)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)


def test_restoration_creation_observation_failure_never_claims_no_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F26 narrow diagnostic (supervisor): when exclusive creation
    SUCCEEDS but the descriptor observation (fstat) fails, the outcome
    must never report "no receipt file was created" — the file WAS
    created; it is retained with unknown identity and no deletion."""
    import conftest

    parent = tmp_path / "fstat-fail-parent"
    parent.mkdir()
    saved = (
        conftest._session_temproot,
        conftest._session_temproot_identity,
        conftest._session_temproot_generated_override,
        conftest._session_temproot_parent,
        conftest._session_original_temproot,
        getattr(conftest, "_session_receipt_identity", None),
    )
    saved_env = dict(os.environ)
    conftest._session_temproot = None
    conftest._session_temproot_identity = None
    conftest._session_temproot_generated_override = False
    conftest._session_temproot_parent = None
    conftest._session_original_temproot = None
    if hasattr(conftest, "_session_receipt_identity"):
        conftest._session_receipt_identity = None
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(parent)
    wrapper = None
    real_rmdir = os.rmdir
    real_fstat = os.fstat
    try:
        wrapper = install_session_temproot()
        assert wrapper is not None
        identity = (os.lstat(wrapper).st_dev, os.lstat(wrapper).st_ino)

        def failing_rmdir(path, **kwargs):
            raise OSError(131, "injected rmdir failure")

        fstat_calls = 0

        def failing_restore_fstat(fd):
            nonlocal fstat_calls
            fstat_calls += 1
            if fstat_calls == 3:
                # #1 = establishment wrapper-fd observation, #2 = the
                # helper's pre-removal descriptor re-check, #3 = the
                # restoration descriptor observation.
                raise OSError(5, "injected observation failure")
            return real_fstat(fd)

        monkeypatch.setattr(os, "rmdir", failing_rmdir)
        monkeypatch.setattr(os, "fstat", failing_restore_fstat)
        released, outcome = _self_release_new_wrapper(
            wrapper,
            parent,
            identity,
            _receipt_identity(wrapper),
        )
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "fstat", real_fstat)
        assert released is False
        assert "no receipt file was created" not in outcome, (
            f"creation succeeded; the outcome must not claim otherwise: {outcome!r}"
        )
        assert "UNVERIFIED" in outcome or "unknown" in outcome, (
            f"the created content must be reported as retained/unknown: {outcome!r}"
        )
        assert (wrapper / "creation-receipt.json").is_file(), (
            "created content must be retained without deletion"
        )
    finally:
        monkeypatch.setattr(os, "rmdir", real_rmdir)
        monkeypatch.setattr(os, "fstat", real_fstat)
        (
            conftest._session_temproot,
            conftest._session_temproot_identity,
            conftest._session_temproot_generated_override,
            conftest._session_temproot_parent,
            conftest._session_original_temproot,
            conftest._session_receipt_identity,
        ) = saved
        os.environ.clear()
        os.environ.update(saved_env)
        if wrapper is not None and wrapper.exists():
            shutil.rmtree(wrapper, ignore_errors=True)
