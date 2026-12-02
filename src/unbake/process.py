"""Native execution with per-child accounting and process-group timeouts."""

import contextvars
import ctypes
import hashlib
import os
import selectors
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from functools import cache
from pathlib import Path
from threading import Lock
from time import perf_counter_ns
from typing import IO

import psutil
from abucache import slots, stages
from abucache.proc import Completed

from unbake.contracts import Config, Finding, NativeResult, Refusal


def _kill(pid: int) -> None:
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


_PR_SET_CHILD_SUBREAPER = 36  # linux/prctl.h


@cache
def _subreaper() -> None:
    """Once per process (the setting is process-wide): orphans of a killed child come to us to be reaped."""
    ctypes.CDLL(None).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)


_LIVE: set[int] = set()  # the children of the runs in flight, under _GUARD together with every look at our children
_GUARD = Lock()
_TASKS = Path("/proc/self/task")


def _children() -> set[int]:
    """The pids of our children, zombies included: what we started and what the subreaper adopted."""
    own = str(os.getpid())
    try:
        # With one thread, no other thread can reap a child while this snapshot is read.
        if os.listdir(_TASKS) == [own]:
            return {int(pid) for pid in (_TASKS / own / "children").read_bytes().split()}
    except OSError:
        pass
    return {child.pid for child in psutil.Process().children()}


def _reap(group: int, known: set[int]) -> float:
    """Kills what the child left behind and reaps it, returning the CPU seconds of every member: a killed child never
    waited for its own children, which are ours (subreaper) and only we can account for. First its process group; then,
    when no other run is in flight, every child we did not have when the run began (`known`): a descendant that left
    the group (setsid, a daemonizing `git gc --auto`) is adopted by us too, and unreaped it stays a zombie for the life
    of this process."""
    _kill(group)
    cpu = 0.0
    while True:
        try:
            _, _, usage = os.wait4(-group, 0)
        except ChildProcessError:
            break
        cpu += usage.ru_utime + usage.ru_stime
    with _GUARD:
        _LIVE.discard(group)
        while not _LIVE and (strays := _children() - known):
            for pid in strays:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                with suppress(ChildProcessError):
                    _, _, usage = os.wait4(pid, 0)
                    cpu += usage.ru_utime + usage.ru_stime
    return cpu


STATE = ".unbake"


def state(root: Path) -> Path:
    """The tool state directory of a project, created ignoring itself: its own `.gitignore` holds `*`, so neither it
    nor anything a tool writes in it shows in git, and the project's .gitignore never has to name a tool."""
    path = root / STATE
    ignore = path / ".gitignore"
    if not ignore.is_file():
        path.mkdir(parents=True, exist_ok=True)
        ignore.write_text("*\n")
    return path


def scratch(root: Path) -> Path:
    """The temporary directory every child of a project gets (TMPDIR), created when first needed."""
    path = state(root) / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _execute(
    name: str,
    argv: Sequence[str | Path],
    cwd: Path,
    stdin: bytes,
    stdout_path: Path | None,
    timeout: float | None,
    outputs: Mapping[str, Path],
    tmp: Path,
    env: Mapping[str, str] = {},
    pass_fds: Sequence[int] = (),
) -> NativeResult:
    start = perf_counter_ns()
    _subreaper()
    deadline = None if timeout is None else start + timeout * 1_000_000_000
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    with ExitStack() as stack:
        destination: int | IO[bytes] = subprocess.PIPE
        if stdout_path is not None:
            destination = stack.enter_context(stdout_path.open("wb"))
        with _GUARD:
            known = _children() - _LIVE
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=destination,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env={**os.environ, **env, "TMPDIR": str(tmp)},
                pass_fds=tuple(pass_fds),
            )
            _LIVE.add(proc.pid)
        try:
            selector = stack.enter_context(selectors.DefaultSelector())
            pipes: dict[str, IO[bytes]] = {}
            for role, out in (("stdout", proc.stdout), ("stderr", proc.stderr)):
                if out is not None:
                    pipes[role] = stack.enter_context(out)
                    os.set_blocking(out.fileno(), False)
                    selector.register(out, selectors.EVENT_READ, role)
            assert proc.stdin is not None  # opened with stdin=PIPE
            pipes["stdin"] = stack.enter_context(proc.stdin)
            pending = memoryview(stdin)
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
            while selector.get_map():
                remaining = None
                if deadline is not None:
                    remaining = (deadline - perf_counter_ns()) / 1_000_000_000
                    if remaining <= 0:
                        _kill(proc.pid)
                        deadline = None
                        remaining = None
                for key, _ in selector.select(remaining):
                    pipe = pipes[key.data]
                    if key.data == "stdin":
                        try:
                            pending = pending[os.write(pipe.fileno(), pending[:65536]) :]
                        except BrokenPipeError:
                            pending = pending[:0]
                        except BlockingIOError:
                            continue
                        if not pending:
                            selector.unregister(pipe)
                            pipe.close()
                    else:
                        try:
                            chunk = os.read(pipe.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if chunk:
                            streams[key.data].extend(chunk)
                        else:
                            selector.unregister(pipe)
                            pipe.close()
            _, status, usage = os.wait4(proc.pid, 0)
            proc.returncode = os.waitstatus_to_exitcode(status)
            orphans = _reap(proc.pid, known)
        finally:
            if proc.returncode is None:
                _kill(proc.pid)
                _, status, _ = os.wait4(proc.pid, 0)
                proc.returncode = os.waitstatus_to_exitcode(status)
                _reap(proc.pid, known)
    code = proc.returncode
    result = NativeResult(
        tuple(str(arg) for arg in argv),
        str(cwd),
        code if code >= 0 else None,
        -code if code < 0 else None,
        bytes(streams["stdout"]),
        bytes(streams["stderr"]),
        (perf_counter_ns() - start) / 1_000_000_000,
        usage.ru_utime + usage.ru_stime + orphans,
        usage.ru_maxrss * 1024,
        dict(outputs),
    )
    stages.record_native(
        name,
        Completed(
            result.argv,
            result.cwd,
            result.exit,
            result.signal,
            b"",
            b"",
            result.wall_seconds,
            result.cpu_seconds,
            result.max_rss_bytes,
        ),
        start,
    )
    return result


def run(
    name: str,
    argv: Sequence[str | Path],
    cwd: Path,
    *,
    tmp: Path,
    stdin: bytes = b"",
    stdout_path: Path | None = None,
    timeout: float | None = None,
    outputs: Mapping[str, Path] = {},
    env: Mapping[str, str] = {},
    pass_fds: Sequence[int] = (),
) -> NativeResult:
    with stages.stage("process.run"):
        executable = str(argv[0]) if argv else ""
        if not executable or not Path(executable).is_file() or not os.access(executable, os.X_OK):
            raise Refusal(Finding("native.missing_tool", reason="the tool is not an executable file", path=executable))
        jobs = "-j" in [str(a)[:2] for a in argv[1:]] or "-j" in env.get("MAKEFLAGS", "").split(" ")[0][:2]
        if Path(executable).name == "make" and not jobs:
            raise Refusal(Finding("native.exit", reason="make runs only with -j from slots.cores or slots.jobserver"))
        try:
            tmp.mkdir(parents=True, exist_ok=True)
            return _execute(name, argv, cwd, stdin, stdout_path, timeout, outputs, tmp, env, pass_fds)
        except OSError as error:
            raise Refusal(Finding("native.exit", reason=str(error))) from error


@cache
def _pin(name: str) -> tuple[str, str] | None:
    """(binary, sha256) of the host tool `name` when the project build fetches a pinned release of it (repo.toml
    make.tools with pins), else None."""
    from unbake import config as configuration

    for row in configuration.load_resource("repo.toml")["make"]["tools"].values():
        binary = row.get("binary", name)
        if row.get("host") == name and binary in (row.get("pins") or {}):
            return binary, row["pins"][binary]
    return None


@cache
def _digest(path: Path, size: int, mtime: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _matches(path: Path | None, sha256: str) -> bool:
    if path is None or not path.is_file():
        return False
    stat = path.stat()
    return _digest(path, stat.st_size, stat.st_mtime_ns) == sha256


def tool(config: Config, name: str, *, kind: str | None = None) -> Path:
    """The host tool `name`. For a tool the project build fetches as a pinned release (abumas) the tree's own
    fetched copy (tools/<name>/) comes first when it is the pinned file: a measure assembles with the rules the build
    uses, not with another build of the tool that happens to sit at the host path."""
    if pin := _pin(name):
        binary, sha256 = pin
        own = config.project.root / "tools" / name / binary
        if _matches(own, sha256):
            return own
    try:
        return config.host.tools[name]
    except KeyError:
        raise Refusal(
            Finding(
                "native.missing_tool",
                reason=f"host tools.{name} is not configured" + (f" for unit kind {kind}" if kind else ""),
            )
        ) from None


def git(config: Config, *args: str) -> NativeResult:
    with stages.stage("process.git"):
        result = run(
            "git " + args[0],
            [tool(config, "git"), "-c", "core.untrackedCache=false", "-c", "core.fsmonitor=false", *args],
            config.project.root,
            tmp=scratch(config.project.root),
        )
        if result.exit != 0:
            lines = result.stderr.decode("utf-8", errors="replace").splitlines()
            raise Refusal(
                Finding(
                    "native.exit",
                    reason=lines[-1] if lines else "git exited with an error",
                    missing=(f"git {' '.join(args)} exit {result.exit}",),
                )
            )
        return result


_shared_jobserver: contextvars.ContextVar[tuple[int, dict[str, str], tuple[int, ...]] | None] = contextvars.ContextVar(
    "shared_jobserver", default=None
)


def together[Item, Lane](
    items: Sequence[Item], width: int, lane: Callable[[int], Lane], work: Callable[[Item, Lane], None], jobs: int = 0
) -> None:
    """`work` of every item, `width` at a time, each in a lane of its own that no other item holds meanwhile (`lane(n)`
    makes the n-th once). Each item runs in a copy of the caller's context, so its stages are recorded under the
    caller's. The first failure is raised after the rest finished.

    With `jobs` the makes of the items share one jobserver of that many jobs, taken once around the whole call: the
    host slots of a process are one holding with one feeder per jobserver, so concurrent makes each taking their own
    raced on it (`list.remove(x): x not in list`). One make using another's jobserver is what a recursive make does."""
    if not jobs:
        _together(items, width, lane, work)
        return
    with slots.jobserver(jobs) as granted:
        token = _shared_jobserver.set(granted)
        try:
            _together(items, width, lane, work)
        finally:
            _shared_jobserver.reset(token)


def _together[Item, Lane](
    items: Sequence[Item], width: int, lane: Callable[[int], Lane], work: Callable[[Item, Lane], None]
) -> None:
    """Item i runs in lane i % width, after the items before it in that lane: which lane (with the build it keeps)
    an item meets is a function of the item list, never of which lane finished first, so two runs on one input make
    the same builds and ask the same cache keys. A failed item does not stop the rest of its lane."""
    lanes = [lane(n) for n in range(width)]
    failed: dict[int, BaseException] = {}

    def run(n: int) -> None:
        for at in range(n, len(items), width):
            try:
                work(items[at], lanes[n])
            except BaseException as error:  # raised below, in item order, after the rest finished
                failed[at] = error

    with ThreadPoolExecutor(width) as workers:
        for done in [workers.submit(contextvars.copy_context().run, run, n) for n in range(width)]:
            done.result()
    if failed:
        raise failed[min(failed)]


def make(config: Config, targets: Sequence[str], jobs: int = 0) -> NativeResult:
    """One `make -j<jobs> <targets>` under the slots jobserver: the only process a build spawns, whatever its steps.
    `jobs` is the work the build expects (0: unknown); the jobserver grants the slots and grows into freed ones. The
    compile commands are answered in a batch between two runs of it (front.build)."""
    from unbake import front

    root = config.project.root
    with ExitStack() as held:
        held.enter_context(stages.stage("make"))
        granted, env, fds = _shared_jobserver.get() or held.enter_context(slots.jobserver(jobs))
        argv: list[str | Path] = [tool(config, "make"), "-k", *targets]

        def start(record: str | None, preprocess: bool) -> NativeResult:
            extra: dict[str, str] = {"ABU_CC_COLLECT": record} if record else {}
            if record and preprocess:
                extra["ABU_PP_COLLECT"] = record + ".pp"
            # the runs of one make are different work (find stale stamps, find stale compiles, build): each its own
            # stage, so effort reports a repeat only when the same phase really ran twice
            phase = "make.build" if record is None else "make.preprocess" if preprocess else "make.record"
            with stages.stage(phase):
                return run("make", argv, root, tmp=scratch(root), env={**env, **extra}, pass_fds=fds)

        # the batch is plain CPU work between the two makes: it takes every host slot, not the share make started with
        return front.build(start, root, front.cache(config.host), max(granted, config.host.slots))


def batch(store: Path, root: Path, manifest: Path, workers: int, mode: str = "--batch") -> None:
    """Run the compiler front's batch (resources/cc_cache.py) over the recorded commands in `workers` processes: the
    compile commands (`--batch`) or the preprocess stamps (`--units`). A worker that fails answers fewer units; the
    build then runs them, each named by make's own error."""
    script = Path(__file__).parent / "resources" / "cc_cache.py"
    count = max(1, workers)
    where = [str(root)] if mode == "--batch" else []
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", str(script), mode, str(store), *where, str(manifest), str(i), str(count)],
            cwd=root,
            stdin=subprocess.DEVNULL,
        )
        for i in range(count)
    ]
    for proc in procs:
        proc.wait()


def objects(root: Path, manifest: Path, workers: int) -> None:
    """Answer the object store's gets the build recorded (`manifest`: the words of each, the OBJSTORE command first) in
    `workers` processes of that command's `batch` (unbake.objcache), instead of the one process per object the rules
    would start. Each answer is left beside its object (`<out>.oc`, or `<out>.oc.miss`); the build takes it."""
    with manifest.open(encoding="utf-8", errors="surrogateescape") as handle:
        first = handle.readline().rstrip("\n").split("\x1f")
    if "get" not in first:
        return
    count = max(1, workers)
    procs = [
        subprocess.Popen(
            [*first[: first.index("get")], "batch", str(manifest), str(i), str(count)],
            cwd=root,
            stdin=subprocess.DEVNULL,
        )
        for i in range(count)
    ]
    for proc in procs:
        proc.wait()


def tracked(root: Path) -> set[str]:
    """The files git tracks under root; empty when root is no repository."""
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=False)
    return {name for name in done.stdout.decode().split("\0") if name}


def tree_id(root: Path, rev: str) -> str:
    """The tree object id of REV in the repository at root; empty when there is none."""
    done = subprocess.run(["git", "-C", str(root), "rev-parse", f"{rev}^{{tree}}"], capture_output=True, check=False)
    return done.stdout.decode().strip() if done.returncode == 0 else ""


def dirty(root: Path) -> bool:
    """Whether the tracked files of the tree at root differ from its HEAD (untracked aside); True when git fails."""
    done = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], capture_output=True, check=False
    )
    return done.returncode != 0 or bool(done.stdout.strip())


def changed(root: Path, rev: str) -> list[str] | None:
    """The paths the work tree changes over REV, committed or not (`git diff --name-only REV`); None when git fails."""
    done = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z", rev], capture_output=True, check=False)
    return [p for p in done.stdout.decode(errors="replace").split("\0") if p] if done.returncode == 0 else None


def spelling(root: Path, word: str) -> list[str]:
    """The files of the work tree (tracked or not, ignored aside) that spell WORD as a whole word."""
    done = subprocess.run(
        ["git", "-C", str(root), "grep", "--untracked", "-lwF", "-e", word], capture_output=True, check=False
    )
    return done.stdout.decode(errors="replace").split()


def blob(root: Path, rev: str, path: str) -> bytes | None:
    """The bytes of PATH at REV; None when REV does not hold it."""
    done = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True, check=False)
    return done.stdout if done.returncode == 0 else None


def show(root: Path, rev: str, path: str) -> str | None:
    """The text of PATH at REV; None when REV does not hold it."""
    data = blob(root, rev, path)
    return data.decode(errors="replace") if data is not None else None


def patched(root: Path, patches: Sequence[Path], paths: Sequence[str], index: Path) -> dict[str, str | None] | None:
    """The text of PATHS at HEAD with the PATCHES applied, read from a scratch index (the work tree and the
    real index stay as they are); None when a patch does not apply. A path the patches delete or HEAD lacks maps to
    None."""
    index.parent.mkdir(parents=True, exist_ok=True)
    index.unlink(missing_ok=True)
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False, env=env)

    try:
        if git("read-tree", "HEAD").returncode:
            return None
        if any(git("apply", "--cached", str(p)).returncode for p in patches):
            return None
        out = {}
        for path in paths:
            done = git("cat-file", "-p", f":{path}")
            out[path] = done.stdout.decode(errors="replace") if done.returncode == 0 else None
        return out
    finally:
        index.unlink(missing_ok=True)
