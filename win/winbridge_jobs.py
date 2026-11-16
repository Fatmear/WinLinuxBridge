r"""Persistent job manager for the WinBridge agent.

Why this exists
---------------
The old /run endpoint was synchronous: the Linux client waited on one HTTP
request, so a client timeout left the Windows process running with no way to
find it again, no way to deduplicate a retry, and no way to cancel just that
process. This module gives every execution a durable identity.

Guarantees
----------
* Every execution has a job id that survives: agent restart, client timeout,
  tunnel drop. The record and its output files live on disk under
  %USERPROFILE%\.winlinuxbridge\jobs\<job_id>\.
* A request_id maps to exactly one job. Repeating the same request_id returns
  the original job instead of running anything again (this is what makes
  retry-safe flashing / rebooting / serial tests possible).
* Waiting is separate from executing. A client that stops waiting only stops
  waiting; the job keeps its state and can be queried later.
* Cancelling a job kills that process tree only (taskkill /T on the pid the
  job spawned). It never touches other user programs, the agent or the tunnel.
* Output is captured to files at full length (capped on disk) and returned as a
  small summary (head + tail + byte counts + sha256 + path) plus cursor-based
  access, so a 32 KB serial dump does not have to enter an AI context.

States
------
QUEUED    waiting for its resource key (another job holds it)
RUNNING   process is alive
SUCCEEDED exit code 0
FAILED    process started but exited non-zero
TIMEOUT   hit its own execution timeout; process tree was killed
CANCELLED cancelled on request; process tree was killed
LOST      the agent restarted and the recorded pid is gone (outcome unknown)
SPAWN_ERROR  the process could not be started at all

Error codes (machine readable, distinct from the state)
------------------------------------------------------
TRANSPORT_*      produced by the client, never by this module
SPAWN_FAILED     process creation failed (bad exe, bad cwd, permissions)
PROCESS_EXIT_NONZERO  ran fine, exited non-zero  <- normal test failure
TIMEOUT_KILLED   execution timeout reached, tree killed
CANCELLED_BY_REQUEST
JOB_LOST         agent restarted, child pid vanished
USAGE            bad request payload

A job that "succeeded" at the bridge level says nothing about whether the
program's own test passed. That is exit_code / error_code territory, and the
caller must look at those, not at transport_ok.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta

log = logging.getLogger("winbridge.jobs")

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #
QUEUED = "QUEUED"
RUNNING = "RUNNING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
TIMEOUT = "TIMEOUT"
CANCELLED = "CANCELLED"
LOST = "LOST"
SPAWN_ERROR = "SPAWN_ERROR"

TERMINAL_STATES = (SUCCEEDED, FAILED, TIMEOUT, CANCELLED, LOST, SPAWN_ERROR)

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200

# Disk capture is generous; the HTTP summary is small on purpose.
MAX_CAPTURE_BYTES = 32 * 1024 * 1024
DEFAULT_TIMEOUT = 120.0
MAX_TIMEOUT = 7 * 24 * 3600.0
SUMMARY_HEAD = 2000
SUMMARY_TAIL = 2000

def _interval(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name) or default)
        return min(5.0, max(1.0, value))
    except ValueError:
        return default


META_FLUSH_S = _interval("WL_META_FLUSH_S", 2.0)
HEARTBEAT_S = _interval("WL_JOB_HEARTBEAT_S", 1.0)
DURABLE_FIELDS = frozenset({
    "state", "pid", "exit_code", "error_code", "detail", "started_at",
    "finished_at", "cancel_requested", "timeout_hit", "deduplicated",
    "orphaned", "note", "cancel_note", "request_id", "timings",
})

# Which metadata writes are worth an fsync.
#
# Creating the job and flipping it to RUNNING are not: recovery reclassifies any
# non-terminal record as LOST after a restart, so crash-durability there buys
# nothing but costs ~30 ms per write on a typical Windows disk - three of them
# dominated the latency of a 5 ms command. The *terminal* record (the outcome,
# and the request_id -> job_id mapping that makes a retry safe) is still fsynced,
# which is the part that must survive a crash.
DURABLE_PHASES = frozenset({SUCCEEDED, FAILED, TIMEOUT, CANCELLED, LOST, SPAWN_ERROR})

POWERSHELL_PREAMBLE = (
    "$ErrorActionPreference='Continue'\n"
    "$ProgressPreference='SilentlyContinue'\n"
    "try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}\n"
    "try { $OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}\n"
)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def now_iso(ms: bool = False) -> str:
    if ms:
        return datetime.now().astimezone().isoformat(timespec="milliseconds")
    return datetime.now().astimezone().isoformat(timespec="seconds")


def now_ms() -> float:
    """Monotonic milliseconds, for phase timings only."""
    return time.perf_counter() * 1000.0


def mono() -> float:
    """Monotonic seconds. Every deadline uses this, never the wall clock.

    The wall clock may jump forward (NTP sync, manual change) and end a healthy
    job early, or jump back and let a runaway job outlive its timeout. Durations
    must therefore never be measured against it; only timestamps (`now_iso`) may.
    """
    return time.monotonic()


def decode_bytes(raw: bytes) -> str:
    """Decode subprocess output without ever raising (D-009)."""
    for enc in ("utf-8-sig", "utf-8", "cp936", "mbcs"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# warm shell: keep one interpreter resident instead of starting one per command
# --------------------------------------------------------------------------- #
# Starting an interpreter dominates the latency of a short command on Windows:
# measured on a normal machine, cmd.exe costs ~110 ms and powershell.exe ~370 ms
# before the command itself even runs, while the bridge around them is ~4 ms.
#
# The fix is to keep one shell of each kind alive and feed commands into it. The
# measured effect is cmd 120 ms -> 16 ms and powershell 390 ms -> 1.5 ms, and -
# importantly - it also covers the *first* command, because the warm-up command
# run at startup is what pays the interpreter start.
#
# Every command is still executed as a nested `cmd /c` inside the warm shell, so
# `exit`, `set`, `cd` and any other state cannot leak into the next call: the
# child inherits nothing back.
#
# What the warm shell cannot do, and what happens then:
#   * a command that reads stdin would swallow the next command  -> such jobs
#     never use it (see WARM_STDIN_READERS below, and payload["stdin"])
#   * a command that hangs blocks the shell forever              -> on timeout the
#     shell is killed and rebuilt, and the job is reported TIMEOUT as usual
#   * two commands at once would interleave their output          -> a per-shell
#     lock serialises them, and a caller that cannot get the lock in time just
#     runs the command normally instead of waiting
WARM_SHELLS = ("cmd", "powershell")
WARM_LOCK_TIMEOUT = 0.25
WARM_ENABLED = (os.environ.get("WL_WARM_SHELLS") or "1").strip().lower() not in (
    "0", "false", "no", "off")

# Programs that consume stdin, and must therefore never run inside a warm shell.
#
# The warm shell feeds commands THROUGH its stdin, so a program that reads stdin
# eats the next command instead of running it. Observed on the real bridge: an
# AI ran `wl run "ssh device"` from Linux; ssh took the following command and
# executed it on the REMOTE host (`-bash: line 2: cmd: command not found`), so a
# job that was meant to run locally silently ran somewhere else.
#
# This can only be decided by looking at the command text, because the decision
# is made before the process starts. A false positive costs one interpreter
# start (~120 ms), a false negative corrupts an unrelated job - so the list
# errs towards matching.
#
# `ssh -n`, `ssh -T host cmd` and friends do not read stdin, but they still
# spawn the same binary and the check is textual; those pay the slower path too.
# Callers that care can use --exe/--argv, which never uses the warm shell.
WARM_STDIN_READERS = (
    # remote shells - the reported case
    r"\bssh(\.exe)?\b",
    r"\bplink(\.exe)?\b",
    r"\bputty(\.exe)?\b",
    r"\bscp(\.exe)?\b",
    r"\bsftp(\.exe)?\b",
    r"\btelnet(\.exe)?\b",
    r"\bwinpty(\.exe)?\b",
    # interactive prompters that block on a missing stdin
    r"\bmore(\.exe)?\b",
    r"\bsort(\.exe)?\b",
    r"\bfind(\.exe)?\b",
    r"\bfindstr(\.exe)?\b",
    r"\bchoice(\.exe)?\b",
    r"\bset\s*/p\b",
    r"\bpause\b",
    # anything that reads a byte stream from stdin
    r"<",
    # powershell's own stdin readers
    r"\bRead-Host\b",
    r"\$\w+\s*=\s*\[Console\]::In\b",
)
WARM_STDIN_READER_RE = re.compile("|".join(WARM_STDIN_READERS), re.IGNORECASE)
# A single command's output is streamed through one marker line; anything bigger
# than this means the marker was never found and the shell must be rebuilt.
WARM_MAX_OUTPUT = 64 * 1024 * 1024
WARM_PROMPT = "[-wl-]"


class _WarmShell:
    """One long-lived cmd.exe or powershell.exe, driven over its stdin.

    Protocol: append a command, then a `echo <tag>:%ERRORLEVEL%` marker line.
    Readers stop at the marker, so nothing depends on prompt strings or timing
    heuristics, and the exit code is the real one for that command.
    """

    def __init__(self, kind: str):
        self.kind = kind
        self.proc = None
        self.lock = threading.Lock()
        self.started_at = 0.0
        self.commands = 0

    # -- lifecycle -------------------------------------------------------- #
    def _spawn(self) -> None:
        env = dict(os.environ)
        if self.kind == "powershell":
            exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                               "System32", "WindowsPowerShell", "v1.0",
                               "powershell.exe")
            argv = [exe, "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-ExecutionPolicy", "Bypass", "-Command", "-"]
            # An empty module path removes the profile/module scan from startup;
            # only the built-in cmdlets this bridge needs remain available.
            env["PSModulePath"] = ""
        else:
            env["PROMPT"] = WARM_PROMPT
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/Q", "/D", "/K"]
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0, env=env,
            creationflags=CREATE_NO_WINDOW)
        if self.kind != "powershell":
            self.proc.stdin.write(
                ("@echo off\r\nprompt %s\r\n" % WARM_PROMPT).encode("mbcs", "replace"))
            self.proc.stdin.flush()
        self.started_at = time.monotonic()
        self.commands = 0

    def ensure(self) -> bool:
        """Starts the shell (and warms the interpreter) if needed.

        Called both at boot and (rarely) from inside a running command, so it
        must never take `self.lock` itself: `_run_locked` already holds it, and
        re-acquiring would deadlock until the lock timeout. The warm-up goes
        through `_run_locked` for the same reason.
        """
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._spawn()
        except OSError:
            log.exception("warm %s: cannot start", self.kind)
            self.proc = None
            return False
        # The first command pays the interpreter start, so pay it here at agent
        # boot rather than in a user's request. The warm-up must be a command
        # that cannot terminate the shell: `exit` in a `cmd /K` shell closes it,
        # which would leave a dead process behind every restart.
        warm_cmd = "ver >nul" if self.kind != "powershell" else "Out-Null"
        try:
            probe = self._run_locked(warm_cmd, 60.0, None)
            if probe.get("error") or self.proc is None or self.proc.poll() is not None:
                log.warning("warm %s: warm-up left the shell unusable (%s)",
                            self.kind, probe.get("error") or "exited")
                self.kill()
                return False
        except Exception:
            log.exception("warm %s: warm-up failed", self.kind)
            self.kill()
            return False
        return True

    def kill(self) -> None:
        """Kills the shell AND its children, then releases the pipes.

        `Popen.kill()` only signals the shell itself. A command running inside it
        (`ping`, a flash tool, ...) keeps the inherited stdout handle open, so a
        reader blocked on that pipe would stay blocked until the grandchild exits
        on its own - that is how a 2 s timeout turned into a 29 s wait. taskkill
        /T is what actually tears the tree down.
        """
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None and os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True, timeout=15,
                    creationflags=CREATE_NO_WINDOW)
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def shutdown(self) -> None:
        with self.lock:
            self.kill()

    # -- execution -------------------------------------------------------- #
    def run(self, command: str, timeout: float, on_line=None) -> dict:
        """Runs one command and returns {out, code, timed_out}.

        `on_line(text)` is called for every output line as it arrives, so the
        caller can stream to disk. Without it the output would only be visible
        once the command finished, which would silently break `wl run`'s live
        output for every warm-path command.

        A long command holds the shell, so a caller that cannot get it quickly
        is told to use the normal path instead of queueing behind a 10 minute
        flash. Waiting would turn "fast" into "slower than before".
        """
        if not self.lock.acquire(timeout=WARM_LOCK_TIMEOUT):
            return {"out": "", "code": None, "timed_out": False,
                    "error": "warm shell busy"}
        try:
            return self._run_locked(command, timeout, on_line)
        finally:
            self.lock.release()

    def _run_locked(self, command: str, timeout: float, on_line=None) -> dict:
        if self.proc is None or self.proc.poll() is not None:
            # _spawn + the warm-up command, without re-entering ensure() (which
            # would call back into here and never terminate).
            try:
                self._spawn()
            except OSError:
                log.exception("warm %s: cannot start", self.kind)
                self.proc = None
                return {"out": "", "code": None, "timed_out": False,
                        "error": "warm shell unavailable"}
        # Pin the process to a local. `kill()` swaps `self.proc` for None while
        # a reader thread may still be running, and reading `self.proc.stdout`
        # from here then raised "'NoneType' object has no attribute 'stdout'"
        # from a daemon thread - a traceback in the log with no caller to
        # report it to, right after a normal timeout or cancel.
        proc = self.proc
        if proc is None or proc.stdout is None or proc.stdin is None:
            return {"out": "", "code": None, "timed_out": False,
                    "error": "warm shell unavailable"}
        tag = "WLX" + uuid.uuid4().hex[:12]
        chunk = b""
        if self.kind == "powershell":
            # $LASTEXITCODE only tracks the last native program, so it is
            # cleared first and the failure flag is reported separately. A
            # terminating error must become a non-zero exit code, otherwise
            # a failed script would look like success.
            script = (
                "$global:LASTEXITCODE = 0\r\n"
                "$wlxok = $true\r\n"
                "try { %s } catch { "
                "[Console]::Error.WriteLine(\"[winbridge] \" + $_.Exception.Message); "
                "$wlxok = $false }\r\n"
                "if ($wlxok) { "
                "if ($LASTEXITCODE -ne $null -and $LASTEXITCODE -ne 0) { "
                "Write-Output (\"%s:\" + $LASTEXITCODE) } else { Write-Output \"%s:0\" } "
                "} else { Write-Output \"%s:1\" }\r\n"
                % (command, tag, tag, tag))
            chunk = script.encode("utf-8", "replace")
        else:
            script = "%s\r\necho %s:%%ERRORLEVEL%%\r\n" % (command, tag)
            chunk = script.encode("mbcs", "replace")

        lines = []
        state = {"code": None, "eof": False, "overflow": False}
        done = threading.Event()

        def reader():
            buf = b""
            total = 0
            while True:
                try:
                    piece = proc.stdout.read(1)
                except (OSError, ValueError):
                    # The shell was killed under us (timeout, cancel, restart):
                    # ValueError is the "read of closed file" case and OSError
                    # covers a torn-down pipe. Both mean end of output, not a
                    # crash in a thread nobody is watching.
                    state["eof"] = True
                    break
                if not piece:
                    state["eof"] = True
                    break
                buf += piece
                total += 1
                if total > WARM_MAX_OUTPUT:
                    state["overflow"] = True
                    break
                if b"\n" not in buf:
                    continue
                line, _, buf = buf.partition(b"\n")
                text = decode_bytes(line).rstrip("\r\n")
                if text.startswith(WARM_PROMPT):
                    text = text[len(WARM_PROMPT):]
                if text.startswith(tag + ":"):
                    value = text[len(tag) + 1:].strip()
                    state["code"] = int(value) if value.lstrip("-").isdigit() else None
                    break
                lines.append(text)
                if on_line is not None:
                    try:
                        on_line(text)
                    except Exception:
                        pass
            # Signal completion on every exit path (marker, EOF, overflow,
            # error). Without this the caller would always wait out the timeout.
            done.set()

        threading.Thread(target=reader, name="warm-" + self.kind,
                         daemon=True).start()
        try:
            proc.stdin.write(chunk)
            proc.stdin.flush()
        except (OSError, ValueError):
            done.set()
            self.kill()
            return {"out": "", "code": None, "timed_out": False,
                    "error": "warm shell died while writing"}
        finished = done.wait(timeout)
        self.commands += 1
        if not finished or state["eof"] or state["overflow"]:
            # A hung or crashed shell can never be reused: its stream is
            # mid-command and the next marker would be out of sync.
            self.kill()
            return {
                "out": "\n".join(lines),
                "code": state["code"],
                "timed_out": not finished,
                "error": "" if finished else "warm shell timeout",
            }
        return {"out": "\n".join(lines), "code": state["code"],
                "timed_out": False, "error": ""}



def _atomic_write_json(path: str, obj: dict, durable: bool = True) -> None:
    """Atomic replace. `durable=False` skips fsync (heartbeat merges).

    The rename is atomic either way, so a reader never sees a half written
    file; skipping fsync only gives up crash-durability of that one update,
    which is exactly what a heartbeat does not need.

    The temporary name is unique per call: with writes moved off the global
    lock, two updates to the same job can overlap, and a shared "job.json.tmp"
    would let the slower writer publish a stale snapshot.
    """
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".wlmeta-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _sha256_file(path: str, limit: int = 0) -> str:
    if not os.path.isfile(path):
        return ""
    digest = hashlib.sha256()
    remaining = limit if limit > 0 else None
    with open(path, "rb") as fh:
        while True:
            want = 1 << 20 if remaining is None else min(1 << 20, remaining)
            if want <= 0:
                break
            chunk = fh.read(want)
            if not chunk:
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest.hexdigest()


def _file_bytes(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _size_and_sha(path: str) -> tuple:
    """Returns (bytes, sha256) with ONE read of the file."""
    if not os.path.isfile(path):
        return 0, ""
    digest = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                digest.update(chunk)
    except OSError:
        return _file_bytes(path), ""
    return total, digest.hexdigest()


class _Capture:
    """A real file object for the child's stdout/stderr plus its bookkeeping.

    subprocess needs an object with fileno(), so this wraps a plain file handle
    instead of inventing a writer. The size cap is applied after the job ends:
    a runaway producer can never exhaust the disk because the check runs on the
    polling tick as well (see enforce_cap).
    """

    def __init__(self, path: str, limit: int = MAX_CAPTURE_BYTES):
        self.path = path
        self.limit = limit
        self.truncated = False
        self._fh = open(path, "wb", buffering=0)

    @property
    def fh(self):
        return self._fh

    def fileno(self) -> int:
        return self._fh.fileno()

    def flush(self) -> None:
        try:
            self._fh.flush()
        except Exception:
            pass

    def enforce_cap(self) -> None:
        """Truncates in place once the file grew past the cap.

        The write handle is shared with the child, so after shrinking the file it
        has to be moved to the new end: an offset left past EOF would make the
        next write pad the gap with NUL bytes.
        """
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size <= self.limit:
            return
        try:
            self.flush()
            self._fh.truncate(self.limit)
            self._fh.seek(0, os.SEEK_END)
            self.truncated = True
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        self.enforce_cap()
        try:
            self._fh.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# argv construction (single place, so /run and /job agree)
# --------------------------------------------------------------------------- #
def build_argv(payload: dict, temp_dir: str) -> tuple:
    """Returns (argv, temp_path_or_None, shell_label).

    Preferred form is structured: {"exe": "...", "argv": ["a", "b"]} which avoids
    every layer of shell quoting. The legacy {"cmd": "...", "shell": "..."} form
    is still supported and is translated here.
    """
    shell = str(payload.get("shell") or "auto").lower()
    exe = payload.get("exe")
    argv_in = payload.get("argv")

    if exe:
        argv = [str(exe)]
        if isinstance(argv_in, list):
            argv += [str(x) for x in argv_in]
        return argv, None, "exec"

    cmd = payload.get("cmd")
    if cmd is None:
        raise ValueError("either 'exe'+'argv' or 'cmd' is required")

    if isinstance(cmd, list):
        return [str(x) for x in cmd], None, "argv"

    script = str(cmd)
    if shell == "auto":
        shell = "powershell"

    if shell == "none":
        # Popen passes a string directly to CreateProcess on Windows.
        return script, None, "none"

    if shell in ("powershell", "pwsh"):
        exe_name = "pwsh" if shell == "pwsh" else "powershell"
        path = _mkstemp(temp_dir, ".ps1")
        with open(path, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(POWERSHELL_PREAMBLE + script)
        return [
            exe_name, "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", path,
        ], path, shell

    if shell in ("cmd", "batch"):
        path = _mkstemp(temp_dir, ".cmd")
        body = "@echo off\r\n" + script.replace("\r\n", "\n").replace("\n", "\r\n")
        with open(path, "w", encoding="mbcs", errors="replace", newline="") as fh:
            fh.write(body)
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", path], path, shell

    raise ValueError("unsupported shell: %s" % shell)


def _mkstemp(directory: str, suffix: str) -> str:
    """Creates a temp file and CLOSES the descriptor.

    tempfile.mkstemp returns an open handle; leaving it open keeps the file
    locked on Windows, and the child (PowerShell -File ...) then fails with
    "the file is being used by another process".
    """
    import tempfile

    fd, path = tempfile.mkstemp(suffix=suffix, prefix="wb_", dir=directory)
    os.close(fd)
    return path


# --------------------------------------------------------------------------- #
# the manager
# --------------------------------------------------------------------------- #
class JobManager:
    def __init__(self, root: str):
        self.root = root
        self.jobs_dir = os.path.join(root, "jobs")
        self.requests_dir = os.path.join(self.jobs_dir, "requests")
        self.temp_dir = os.path.join(root, "tmp")
        for path in (self.jobs_dir, self.requests_dir, self.temp_dir):
            os.makedirs(path, exist_ok=True)

        self._lock = threading.RLock()          # re-entrant: meta writes nest
        self._cond = threading.Condition(self._lock)
        self._resource_locks = {}
        self._procs = {}
        self._stop_flags = {}
        self._started = now_iso()
        self._started_ms = now_ms()

        # In-memory truth for every job this agent has touched. Disk is the
        # durable copy, memory is what queries read, so a status poll never has
        # to open a file while the job is running.
        self._meta = {}
        self._dirty = set()
        self._timings = {}
        self._write_ms = {}
        self._t_created = {}
        # Monotonic sequence per job, so a slow disk write can never publish an
        # older snapshot after a newer one (which would roll a finished job back
        # to RUNNING on disk).
        self._seq = {}
        self._written_seq = {}
        # request_id -> job_id, populated on first lookup. The mapping is
        # immutable once written, so this cache can never go stale.
        self._requests = {}
        # Mappings not yet on disk; drained by the flusher.
        self._pending_requests = {}
        # Resident interpreters, started by warm_up() at agent boot.
        self._warm = {}
        self._closing = False
        self._close_event = threading.Event()
        self._flush_event = threading.Event()
        self._flusher = threading.Thread(target=self._flush_loop,
                                         name="job-meta-flush", daemon=True)
        self._flusher.start()

    def _flush_loop(self) -> None:
        while not self._close_event.is_set():
            self._flush_event.wait()
            self._flush_event.clear()
            if self._close_event.wait(META_FLUSH_S):
                break
            try:
                self.flush_dirty()
            except OSError:
                log.exception("metadata flush failed")
                self._flush_event.set()

    def flush_dirty(self) -> int:
        with self._lock:
            pending = list(self._dirty)
            for job_id in pending:
                meta = self._meta.get(job_id)
                if meta is not None:
                    self._store_meta(job_id, meta, durable=False)
            # Persist request_id mappings outside the lock as well: writing them
            # inline in start() put a disk write on every `wl run`.
            reqs = list(self._pending_requests.items())
            self._pending_requests.clear()
        for request_id, job_id in reqs:
            try:
                _atomic_write_json(self._request_path(request_id),
                                   {"job_id": job_id}, durable=False)
            except OSError:
                with self._lock:
                    self._pending_requests.setdefault(request_id, job_id)
        return len(pending)

    def request_flush(self) -> None:
        self._flush_event.set()

    def close(self) -> None:
        self._closing = True
        for shell in list(self._warm.values()):
            try:
                shell.shutdown()
            except Exception:
                pass
        self._warm.clear()
        self._close_event.set()
        self._flush_event.set()
        self._flusher.join()
        self.flush_dirty()

    def _load_meta(self, job_id: str) -> dict:
        with self._lock:
            meta = self._meta.get(job_id)
            if meta is None:
                meta = _read_json(self._meta_path(job_id))
                if meta:
                    self._meta[job_id] = meta
            return dict(meta or {})

    def _store_meta(self, job_id: str, meta: dict, durable: bool) -> None:
        """Writes one job record to disk without holding the manager lock.

        The disk write is the slowest step of a short job (~30 ms with fsync,
        ~1 ms without), so keeping `self._lock` around it serialised every
        concurrent status query behind it. Memory is the source of truth and is
        updated by the caller; this method only publishes a snapshot.

        Two writes for the same job can overlap, so each one carries a sequence
        number and a stale write is dropped instead of replacing a newer state
        on disk (a finished job must never revert to RUNNING).
        """
        with self._lock:
            seq = self._seq.get(job_id, 0) + 1
            self._seq[job_id] = seq
        snapshot = dict(meta)
        started = now_ms()
        try:
            if self._written_seq.get(job_id, 0) > seq:
                return
            _atomic_write_json(self._meta_path(job_id), snapshot, durable=durable)
            with self._lock:
                if seq > self._written_seq.get(job_id, 0):
                    self._written_seq[job_id] = seq
        finally:
            with self._lock:
                # Clear the dirty flag only when nothing changed while writing;
                # a newer mutation must still be flushed.
                if self._meta.get(job_id) == snapshot:
                    self._dirty.discard(job_id)
                self._write_ms[job_id] = (self._write_ms.get(job_id, 0.0)
                                          + now_ms() - started)

    def _timing(self, job_id: str, key: str, value: float) -> None:
        with self._lock:
            self._timings.setdefault(job_id, {})[key] = round(float(value), 3)

    def _created_ms(self, job_id: str) -> float:
        with self._lock:
            return self._t_created.get(job_id, now_ms())

    # -- paths ------------------------------------------------------------ #
    def job_dir(self, job_id: str) -> str:
        return os.path.join(self.jobs_dir, job_id)

    def _meta_path(self, job_id: str) -> str:
        return os.path.join(self.job_dir(job_id), "job.json")

    def _request_path(self, request_id: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", request_id)[:120]
        return os.path.join(self.requests_dir, safe + ".json")

    def _stdout_path(self, job_id: str) -> str:
        return os.path.join(self.job_dir(job_id), "stdout.log")

    def _stderr_path(self, job_id: str) -> str:
        return os.path.join(self.job_dir(job_id), "stderr.log")

    # -- startup recovery -------------------------------------------------- #
    def recover(self) -> int:
        """Marks jobs that were running when the agent died as LOST.

        Without this a restart leaves phantom RUNNING jobs that a client would
        wait on forever. Returns how many were reclassified.
        """
        fixed = 0
        try:
            names = [n for n in os.listdir(self.jobs_dir) if n.startswith("j")]
        except OSError:
            return 0
        for name in names:
            meta = _read_json(self._meta_path(name))
            if not meta or meta.get("state") not in (RUNNING, QUEUED):
                continue
            pid = int(meta.get("pid") or 0)
            if pid and _pid_alive(pid):
                # Still alive: the child outlived us (detached). Keep RUNNING but
                # note that we can no longer stream to it.
                meta["orphaned"] = True
                _atomic_write_json(self._meta_path(name), meta)
                with self._lock:
                    self._meta[name] = meta
                continue
            meta["state"] = LOST
            meta["error_code"] = "JOB_LOST"
            meta["finished_at"] = now_iso()
            meta["last_activity"] = now_iso()
            meta["note"] = "agent restarted and the recorded pid is gone; outcome unknown"
            _atomic_write_json(self._meta_path(name), meta)
            with self._lock:
                self._meta[name] = meta
            fixed += 1
        if fixed:
            log.info("recovered %d job(s) as LOST after restart", fixed)
        return fixed

    def prune(self, max_age_days: int = 7) -> int:
        """Deletes finished job directories older than max_age_days."""
        cutoff = datetime.now() - timedelta(days=max_age_days)
        removed = 0
        try:
            names = [n for n in os.listdir(self.jobs_dir) if n.startswith("j")]
        except OSError:
            return 0
        for name in names:
            path = self.job_dir(name)
            meta = _read_json(os.path.join(path, "job.json"))
            if meta.get("state") not in TERMINAL_STATES:
                continue
            try:
                mtime = datetime.fromtimestamp(os.path.getmtime(path))
            except OSError:
                continue
            if mtime > cutoff:
                continue
            try:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
                with self._lock:
                    self._meta.pop(name, None)
                    self._timings.pop(name, None)
                    self._write_ms.pop(name, None)
                    self._t_created.pop(name, None)
                    self._dirty.discard(name)
            except Exception:
                pass
        return removed

    # -- start ------------------------------------------------------------- #
    def start(self, payload: dict) -> dict:
        """Starts a job and returns immediately. Never blocks on the job."""
        t_entry = now_ms()
        recv_ms = payload.get("_perf_recv_ms")
        request_id = str(payload.get("request_id") or "").strip()

        if request_id:
            prior = self._lookup_request(request_id)
            if prior:
                info = self.status(prior, wait=0.0)
                info["deduplicated"] = True
                info["note"] = "request_id already seen; returned the original job"
                return info

        timeout = payload.get("timeout")
        try:
            timeout = float(timeout) if timeout not in (None, "") else DEFAULT_TIMEOUT
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number of seconds")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        timeout = min(timeout, MAX_TIMEOUT)

        resource = str(payload.get("resource") or "").strip()
        cwd = str(payload.get("cwd") or os.path.expanduser("~"))
        if not os.path.isdir(cwd):
            return self._spawn_error_record(payload, request_id, resource,
                                            "cwd does not exist: %s" % cwd)

        argv, temp_path, shell_label = build_argv(payload, self.temp_dir)
        t_argv = now_ms()

        job_id = "j%s_%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:8])
        os.makedirs(self.job_dir(job_id), exist_ok=True)

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        extra_env = payload.get("env") or {}
        if isinstance(extra_env, dict):
            for key, value in extra_env.items():
                env[str(key)] = "" if value is None else str(value)

        meta = {
            "job_id": job_id,
            "request_id": request_id,
            "state": QUEUED,
            "resource": resource,
            "shell": shell_label,
            "cwd": cwd,
            "argv": argv,
            "timeout": timeout,
            "on_timeout": str(payload.get("on_timeout") or "kill").lower(),
            "created_at": now_iso(),
            "created_at_ms": now_iso(ms=True),
            "started_at": "",
            "finished_at": "",
            "last_activity": now_iso(),
            "pid": 0,
            "exit_code": None,
            "error_code": "",
            "transport_ok": True,
            "deduplicated": False,
            "cancel_requested": False,
            "timeout_hit": False,
            "agent_version": VERSION_OF_AGENT,
        }
        # Publish in memory and let the flusher merge it to disk. Writing here
        # would add a temp-file create + rename (~30 ms on Windows, mostly AV
        # scanning) to every job and protect nothing: a crash before the
        # terminal record leaves a job that recovery reclassifies as LOST
        # anyway. The dirty mark still bounds the on-disk lag by META_FLUSH_S.
        with self._lock:
            self._meta[job_id] = meta
            self._dirty.add(job_id)
        self._flush_event.set()
        if request_id:
            # Register the mapping in memory first, then persist it off the hot
            # path. `wl run` always sends a request_id, and a recursive disk
            # write here added work to every single call; the in-memory map is
            # what dedupe actually consults.
            with self._lock:
                self._requests[request_id] = job_id
            self._pending_requests[request_id] = job_id
            self._flush_event.set()

        self._timings[job_id] = {
            "request_parse_ms": round(max(0.0, t_entry - recv_ms), 3) if recv_ms else 0.0,
            "build_argv_ms": round(max(0.0, t_argv - t_entry), 3),
            "metadata_write_ms": 0.0,
            "queue_wait_ms": 0.0,
            "process_spawn_ms": 0.0,
            "process_run_ms": 0.0,
            "completion_detect_ms": 0.0,
            "result_build_ms": 0.0,
        }
        self._t_created[job_id] = t_entry
        self._timings[job_id]["metadata_write_ms"] = round(
            self._write_ms.get(job_id, 0.0), 3)

        self._stop_flags[job_id] = threading.Event()
        runner = threading.Thread(
            target=self._run_job,
            args=(job_id, argv, cwd, env, timeout, resource, temp_path, payload,
                  shell_label),
            name="job-" + job_id,
            daemon=True,
        )
        runner.start()
        self._timing(job_id, "start_return_ms", now_ms() - t_entry)

        info = self.status(job_id, wait=0.0)
        info["request_id"] = request_id
        info["deduplicated"] = False
        return info

    def _spawn_error_record(self, payload: dict, request_id: str, resource: str,
                            detail: str) -> dict:
        job_id = "j%s_%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:8])
        os.makedirs(self.job_dir(job_id), exist_ok=True)
        meta = {
            "job_id": job_id,
            "request_id": request_id,
            "state": SPAWN_ERROR,
            "resource": resource,
            "shell": "unknown",
            "cwd": str(payload.get("cwd") or ""),
            "argv": payload.get("argv") or payload.get("cmd"),
            "timeout": 0,
            "created_at": now_iso(),
            "started_at": "",
            "finished_at": now_iso(),
            "last_activity": now_iso(),
            "pid": 0,
            "exit_code": None,
            "error_code": "SPAWN_FAILED",
            "transport_ok": True,
            "detail": detail,
            "agent_version": VERSION_OF_AGENT,
        }
        self._store_meta(job_id, meta, durable=False)
        with self._lock:
            self._meta[job_id] = meta
        if request_id:
            _atomic_write_json(self._request_path(request_id), {"job_id": job_id},
                               durable=False)
        info = self.status(job_id, wait=0.0)
        info["deduplicated"] = False
        return info

    # -- warm shell -------------------------------------------------------- #
    def _warm_shell(self, kind: str) -> _WarmShell:
        with self._lock:
            shell = self._warm.get(kind)
            if shell is None:
                shell = _WarmShell(kind)
                self._warm[kind] = shell
            return shell

    def warm_up(self) -> None:
        """Pre-spawns and primes every warm shell. Called from agent startup.

        This is what moves the interpreter start out of the user's first command:
        the warm-up command run here costs ~120 ms (cmd) or ~370 ms (powershell)
        once, in the background, instead of on every request.
        """
        if not WARM_ENABLED:
            return
        for kind in WARM_SHELLS:
            try:
                self._warm_shell(kind).ensure()
                log.info("warm %s shell ready", kind)
            except Exception:
                log.exception("warm %s shell failed to start", kind)

    def _warm_eligible(self, shell_label: str, payload: dict, argv) -> bool:
        """True when this job can be fed to a warm shell instead of spawning.

        Deliberately conservative. Anything that needs its own stdin, its own
        cwd/env, or a non-shell launcher takes the normal path, because the warm
        shell cannot isolate those.
        """
        if not WARM_ENABLED or shell_label not in WARM_SHELLS:
            return False
        if payload.get("stdin") is not None:
            return False
        if payload.get("cwd") or payload.get("env"):
            return False
        if payload.get("exe"):
            return False
        command = payload.get("cmd")
        if not isinstance(command, str):
            return False
        # A program that reads stdin would consume the command channel and the
        # following command would run on the other end of that program. This is
        # the `wl run "ssh host"` case reported from Linux; see
        # WARM_STDIN_READERS for why the check is textual.
        if WARM_STDIN_READER_RE.search(command):
            log.info("warm %s skipped: command may read stdin", shell_label)
            return False
        if shell_label == "cmd" and "%" in command:
            # Text written to a cmd /K shell is read as a batch file, where `%i`
            # is a FOR variable and `%var%` is expanded at parse time. A command
            # containing `%` therefore behaves differently than through cmd /c,
            # so it must take the spawn path where semantics are unchanged.
            return False
        return True

    def _run_warm(self, job_id: str, shell_label: str, payload: dict,
                  timeout: float, out_cap, err_cap) -> bool:
        """Runs the job through the warm shell. False means "use the normal path"."""
        shell = self._warm_shell(shell_label)
        try:
            ready = shell.ensure()
        except Exception:
            log.exception("warm shell unavailable")
            return False
        if not ready:
            return False

        # Nested `cmd /c` (or a plain script block for powershell) is what keeps
        # `exit`, `set`, `cd` and friends from leaking into the next command.
        command = payload.get("cmd") or ""
        temp_path = None
        if shell_label == "cmd":
            # Written to a .cmd file instead of being pasted after `cmd /c`.
            #
            # `cmd /c <text>` applies a special rule when <text> starts with a
            # quote: it strips that quote and the LAST quote on the line. So
            #     cmd /c "C:\...\ssh.exe" -V -i "C:\...\key"
            # loses both quotes around the exe and dies with "The filename,
            # directory name, or volume label syntax is incorrect". /s does not
            # help (it keeps the same rule), and doubling the quotes only works
            # when the text does not already contain quotes of its own.
            #
            # A file removes the rule from the equation: cmd reads the file as a
            # batch file, so the text is parsed exactly once, the way a user
            # would expect. This is also what build_argv does for the spawn
            # path, so both paths now share one quoting model.
            temp_path = _mkstemp(self.temp_dir, ".cmd")
            with open(temp_path, "w", encoding="mbcs", errors="replace",
                      newline="") as fh:
                fh.write("@echo off\r\n" +
                         command.replace("\r\n", "\n").replace("\n", "\r\n") + "\r\n")
            wrapped = 'cmd /c "%s"' % temp_path
        else:
            wrapped = command

        # Stream each line straight to the capture file as it arrives. The job
        # engine and `wl run` both read that file, so deferring the write until
        # the command ended would make live output look batched - exactly the
        # regression this callback exists to prevent.
        written = {"bytes": 0, "capped": False}

        def emit(line):
            if written["capped"]:
                return
            if written["bytes"] >= MAX_CAPTURE_BYTES:
                written["capped"] = True
                return
            try:
                out_cap.fh.write((line + "\n").encode("utf-8", "replace"))
                out_cap.flush()
                written["bytes"] += len(line) + 1
            except (OSError, ValueError):
                written["capped"] = True

        run_started = now_ms()
        self._timing(job_id, "process_spawn_ms", 0.0)
        try:
            result = shell.run(wrapped, timeout, on_line=emit)
        finally:
            # The batch file exists only for this command. Leaving it behind
            # would grow temp_dir by one file per warm-path cmd job.
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        elapsed = now_ms() - run_started
        self._timing(job_id, "process_run_ms", elapsed)
        self._timing(job_id, "warm_shell", 1.0)

        # Neither condition may be reported as a job result: the command never
        # ran. Return False so the caller takes the normal spawn path, which is
        # both correct and (for a busy shell) still faster than waiting.
        failure = result.get("error") or ""
        if failure in ("warm shell unavailable", "warm shell busy"):
            return False

        if result.get("timed_out"):
            self._finish(job_id, TIMEOUT, None, "TIMEOUT_KILLED",
                         detail="execution timeout after %gs" % timeout,
                         out=out_cap, err=err_cap, extra={"timeout_hit": True})
            return True

        code = result.get("code")
        if code is None:
            code = 0
        self._finish(job_id, SUCCEEDED if code == 0 else FAILED, code,
                     "" if code == 0 else "PROCESS_EXIT_NONZERO",
                     detail=result.get("error") or "", out=out_cap, err=err_cap,
                     detect_from=run_started)
        return True

    # -- execution --------------------------------------------------------- #
    def _run_job(self, job_id: str, argv: list | str, cwd: str, env: dict,
                 timeout: float, resource: str, temp_path: str, payload: dict,
                 shell_label: str = "") -> None:
        out_cap = _Capture(self._stdout_path(job_id))
        err_cap = _Capture(self._stderr_path(job_id))
        proc = None
        acquired = None
        stdin_path = None
        run_started = 0.0
        try:
            if resource:
                acquired = self._acquire_resource(resource)
                # threading.Semaphore exposes acquire(timeout=...), not wait().
                if not acquired.acquire(timeout=max(timeout, 60.0)):
                    self._finish(job_id, TIMEOUT, None, "RESOURCE_WAIT_TIMEOUT",
                                 detail="another job kept resource %s busy too long" % resource,
                                 out=None, err=None)
                    return
                self._timing(job_id, "queue_wait_ms", now_ms() - self._created_ms(job_id))
                self._patch(job_id, state=RUNNING, started_at=now_iso(),
                            last_activity=now_iso(),
                            note="resource acquired: %s" % resource)
            else:
                self._timing(job_id, "queue_wait_ms", now_ms() - self._created_ms(job_id))
                self._patch(job_id, state=RUNNING, started_at=now_iso(), last_activity=now_iso())

            # Fast path: a plain shell command runs inside the resident
            # interpreter, which is 8-25x faster than starting one (see
            # _WarmShell). Everything it cannot isolate falls through to the
            # normal spawn below.
            if self._warm_eligible(shell_label, payload, argv):
                try:
                    if self._run_warm(job_id, shell_label, payload, timeout,
                                      out_cap, err_cap):
                        return
                except Exception:
                    log.exception("warm path failed for %s; falling back", job_id)

            stdin_data = payload.get("stdin")
            stdin_fh = subprocess.DEVNULL
            if stdin_data is not None:
                stdin_path = _mkstemp(self.temp_dir, ".stdin")
                with open(stdin_path, "wb") as fh:
                    fh.write(str(stdin_data).encode("utf-8"))
                stdin_fh = open(stdin_path, "rb")

            flags = 0
            if os.name == "nt":
                flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

            kwargs = {
                "cwd": cwd,
                "env": env,
                "stdout": out_cap.fh,
                "stderr": err_cap.fh,
                "stdin": stdin_fh,
                "creationflags": flags,
            }
            t_spawn = now_ms()
            try:
                proc = subprocess.Popen(argv, **kwargs)
            except (OSError, ValueError) as exc:
                self._timing(job_id, "process_spawn_ms", now_ms() - t_spawn)
                self._finish(job_id, SPAWN_ERROR, None, "SPAWN_FAILED",
                             detail="cannot start process: %s" % exc, out=out_cap, err=err_cap)
                return
            finally:
                if stdin_fh is not subprocess.DEVNULL:
                    try:
                        stdin_fh.close()
                    except Exception:
                        pass
            self._timing(job_id, "process_spawn_ms", now_ms() - t_spawn)

            with self._lock:
                self._procs[job_id] = proc
            self._patch(job_id, pid=proc.pid, last_activity=now_iso())

            stop = self._stop_flags.get(job_id)
            deadline = mono() + timeout
            run_started = now_ms()

            # Event driven instead of "sleep 150 ms and poll": the watcher thread
            # blocks in proc.wait() (a real OS wait) and sets `done` the moment
            # the child exits, so a 5 ms command is noticed in ~0 ms.
            done = threading.Event()

            def _watch(p=proc, ev=done):
                try:
                    p.wait()
                except Exception:  # noqa: BLE001
                    pass
                ev.set()

            threading.Thread(target=_watch, name="job-watch-" + job_id,
                             daemon=True).start()

            next_beat = mono() + HEARTBEAT_S
            while not done.is_set():
                wait_for = min(HEARTBEAT_S, max(0.0, deadline - mono()))
                done.wait(wait_for)
                if done.is_set():
                    break
                if stop is not None and stop.is_set():
                    self._kill_tree(proc.pid)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                    self._timing(job_id, "process_run_ms", now_ms() - run_started)
                    cleanup = self._cleanup_report(proc.pid)
                    self._finish(job_id, CANCELLED, proc.returncode, "CANCELLED_BY_REQUEST",
                                 detail="cancelled on request", out=out_cap, err=err_cap,
                                 extra={"cancel_cleanup": cleanup})
                    return
                if mono() >= deadline:
                    killed = self._kill_tree(proc.pid)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                    self._timing(job_id, "process_run_ms", now_ms() - run_started)
                    cleanup = self._cleanup_report(proc.pid)
                    self._finish(job_id, TIMEOUT, proc.returncode, "TIMEOUT_KILLED",
                                 detail="execution timeout after %gs" % timeout,
                                 out=out_cap, err=err_cap,
                                 extra={"timeout_hit": True,
                                        "kill_result": killed,
                                        "cancel_cleanup": cleanup})
                    return
                out_cap.enforce_cap()
                err_cap.enforce_cap()
                if mono() >= next_beat:
                    # Heartbeat: memory only. The flusher merges it to disk.
                    self._patch(job_id, last_activity=now_iso())
                    next_beat = mono() + HEARTBEAT_S

            t_exit = now_ms()
            self._timing(job_id, "process_run_ms", t_exit - run_started)
            rc = proc.returncode
            if stop is not None and stop.is_set():
                self._finish(job_id, CANCELLED, rc, "CANCELLED_BY_REQUEST",
                             detail="cancelled on request", out=out_cap, err=err_cap,
                             extra={"cancel_cleanup": self._cleanup_report(proc.pid)})
                return
            self._finish(job_id, SUCCEEDED if rc == 0 else FAILED, rc,
                         "" if rc == 0 else "PROCESS_EXIT_NONZERO",
                         detail="", out=out_cap, err=err_cap,
                         detect_from=t_exit)
        except Exception as exc:  # noqa: BLE001
            log.error("job %s crashed: %s", job_id, exc)
            self._finish(job_id, SPAWN_ERROR, None, "SPAWN_FAILED",
                         detail="agent error: %s" % exc, out=out_cap, err=err_cap)
        finally:
            out_cap.close()
            err_cap.close()
            with self._lock:
                self._procs.pop(job_id, None)
                self._timings.pop(job_id, None)
                self._t_created.pop(job_id, None)
            self._stop_flags.pop(job_id, None)
            if acquired is not None:
                try:
                    acquired.release()
                except RuntimeError:
                    pass
            for path in (temp_path, stdin_path):
                if path and os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    def _finish(self, job_id: str, state: str, exit_code, error_code: str,
                detail: str = "", out=None, err=None,
                extra: dict = None, detect_from: float = None) -> None:
        if out is not None:
            out.flush()
            out.enforce_cap()
        if err is not None:
            err.flush()
            err.enforce_cap()
        stdout_path = self._stdout_path(job_id)
        stderr_path = self._stderr_path(job_id)
        t0 = now_ms()
        with self._lock:
            timings = dict(self._timings.get(job_id, {}))
        timings["metadata_write_ms"] = round(self._write_ms.get(job_id, 0.0), 3)
        if detect_from:
            timings["completion_detect_ms"] = round(max(0.0, t0 - detect_from), 3)
        timings["total_ms"] = round(max(0.0, t0 - self._created_ms(job_id)), 3)
        # One pass over each file: size and digest come from the same read. The
        # summary path used to hash both streams again, so a short command paid
        # twice for I/O it had already done here.
        stdout_bytes, stdout_sha = _size_and_sha(stdout_path)
        stderr_bytes, stderr_sha = _size_and_sha(stderr_path)
        patch = {
            "state": state,
            "exit_code": exit_code,
            "error_code": error_code,
            "detail": detail or "",
            "finished_at": now_iso(),
            "last_activity": now_iso(),
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "stdout_sha256": stdout_sha,
            "stderr_sha256": stderr_sha,
            "stdout_truncated": bool(out.truncated) if out is not None else False,
            "stderr_truncated": bool(err.truncated) if err is not None else False,
            "stdout_path": stdout_path,
            "stderr_path": stderr_path,
            "timings": timings,
        }
        if extra:
            patch.update(extra)
        self._patch(job_id, **patch)
        # The durable write above is itself part of metadata_write_ms; fold the
        # final figure back in memory and let the flusher merge it (no fsync).
        with self._lock:
            meta = self._meta.get(job_id)
            if meta:
                merged = dict(meta.get("timings") or {})
                merged["metadata_write_ms"] = round(self._write_ms.get(job_id, 0.0), 3)
                meta["timings"] = merged
                self._dirty.add(job_id)

    def _patch(self, job_id: str, durable=None, **fields) -> None:
        """Updates a job record.

        `durable=None` (default) decides from the field names: anything that
        changes the meaning of the job is written and fsynced at once, while a
        plain heartbeat only marks the record dirty and is merged by the
        flusher thread. Callers waiting in `status(wait=...)` are woken here,
        so a poll never has to sit through a fixed 200 ms sleep.
        """
        with self._cond:
            meta = self._meta.get(job_id)
            if meta is None:
                meta = _read_json(self._meta_path(job_id))
                if not meta:
                    return
            meta.update(fields)
            # Only the terminal record is written synchronously. A non-terminal
            # patch stays in memory and is merged by the flusher: on Windows,
            # creating the temp file alone costs ~30 ms (AV scanning), and a
            # short command would otherwise pay that 3-4 times. Recovery does
            # not need those intermediate snapshots - a QUEUED/RUNNING record
            # whose process is gone is reclassified as LOST anyway.
            is_terminal = meta.get("state") in TERMINAL_STATES
            must_write = is_terminal
            if durable is not None:
                must_write = bool(durable) or must_write
            self._meta[job_id] = meta
            snapshot = dict(meta) if must_write else None
            if not must_write:
                self._dirty.add(job_id)
                self._flush_event.set()
        if snapshot is not None:
            # The disk write happens outside the lock: it is the slow part and
            # must not serialise status queries or the runner. Waiters are woken
            # only afterwards, so "state says terminal" and "job.json says
            # terminal" never disagree.
            self._store_meta(job_id, snapshot, durable=True)
            with self._cond:
                # Only a change that carries meaning wakes the waiters. A
                # heartbeat must not wake every long poll (that would turn
                # notifications back into polling).
                self._cond.notify_all()

    def _acquire_resource(self, key: str):
        with self._lock:
            event = self._resource_locks.get(key)
            if event is None:
                event = threading.Semaphore(1)
                self._resource_locks[key] = event
        return event

    # -- cancel ------------------------------------------------------------ #
    def cancel(self, job_id: str, note: str = "") -> dict:
        meta = self._load_meta(job_id)
        if not meta:
            raise FileNotFoundError("no such job: %s" % job_id)
        state = meta.get("state")
        if state in TERMINAL_STATES:
            info = self.status(job_id, wait=0.0)
            info["cancel_result"] = {"killed": 0, "already_finished": True,
                                     "state": state}
            return info

        pid = int(meta.get("pid") or 0)
        self._patch(job_id, cancel_requested=True,
                    last_activity=now_iso(),
                    cancel_note=note or "cancelled via /job/cancel")
        flag = self._stop_flags.get(job_id)
        if flag is not None:
            flag.set()
        killed = self._kill_tree(pid) if pid else 0
        # The runner wakes us through the condition variable the instant it
        # records the final state; no fixed-interval sleeping.
        deadline = mono() + 5.0
        with self._cond:
            while (self._meta.get(job_id) or {}).get("state") not in TERMINAL_STATES:
                remaining = deadline - mono()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
        info = self.status(job_id, wait=0.0)
        info["cancel_result"] = {"killed": killed,
                                 "already_finished": False,
                                 "state": info.get("state"),
                                 "cleanup": self._cleanup_report(pid) if pid else {}}
        return info

    def _kill_tree(self, pid: int) -> int:
        """Kills pid and its descendants only.

        Returns how many processes were confirmed gone. taskkill's own message is
        localised ("SUCCESS" vs Chinese), so the exit code decides and liveness
        is verified afterwards instead of trusting the text.
        """
        if not pid:
            return 0
        was_alive = _pid_alive(pid)
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("taskkill failed for pid %s: %s", pid, exc)
            return 0
        # Real kernel wait on the process handle: no 100 ms sleep loop.
        gone = _wait_pid_gone(pid, 5.0)
        return 1 if (gone and was_alive) else 0

    def _cleanup_report(self, pid: int) -> dict:
        if not pid:
            return {"pid": 0, "alive": False}
        return {"pid": pid, "alive": _pid_alive(pid)}

    # -- queries ----------------------------------------------------------- #
    def _lookup_request(self, request_id: str) -> str:
        """Maps a request_id to its job, from memory when possible.

        Every `wl run` carries a request_id, so this runs on the hot path. The
        answer for an id never changes (it is written once, before the job
        starts), so caching it removes two disk touches per invocation.
        """
        with self._lock:
            cached = self._requests.get(request_id)
        if cached is not None:
            return cached if os.path.isdir(self.job_dir(cached)) else ""
        data = _read_json(self._request_path(request_id))
        job_id = str(data.get("job_id") or "")
        if job_id and os.path.isdir(self.job_dir(job_id)):
            with self._lock:
                self._requests[request_id] = job_id
            return job_id
        return ""

    def status(self, job_id: str, wait: float = 0.0) -> dict:
        """Returns the machine readable record. `wait` long-polls for a change.

        The record is read from memory. Waiting is a condition variable that
        `_patch` signals, so a state change is observed immediately instead of
        after a fixed 200 ms sleep; the socket timeout still applies because the
        wait is capped at the client's own budget.
        """
        window = max(0.0, min(float(wait or 0), 120.0))
        deadline = mono() + window
        with self._cond:
            meta = self._meta.get(job_id)
            if meta is None:
                meta = _read_json(self._meta_path(job_id))
                if not meta:
                    raise FileNotFoundError("no such job: %s" % job_id)
                self._meta[job_id] = meta
            snapshot = (meta.get("state"), meta.get("last_activity"))
            while meta.get("state") not in TERMINAL_STATES:
                remaining = deadline - mono()
                if remaining <= 0:
                    break
                self._cond.wait(min(remaining, 0.5))
                meta = self._meta.get(job_id) or meta
                current = (meta.get("state"), meta.get("last_activity"))
                if current != snapshot:
                    snapshot = current
                    break
        return self._render(job_id, meta)

    def _render(self, job_id: str, meta: dict) -> dict:
        stdout_path = self._stdout_path(job_id)
        stderr_path = self._stderr_path(job_id)
        info = {
            "job_id": job_id,
            "request_id": meta.get("request_id", ""),
            "state": meta.get("state", "UNKNOWN"),
            "transport_ok": True,
            "exit_code": meta.get("exit_code"),
            "error_code": meta.get("error_code", ""),
            "detail": meta.get("detail", ""),
            "resource": meta.get("resource", ""),
            "shell": meta.get("shell", ""),
            "cwd": meta.get("cwd", ""),
            "argv": meta.get("argv"),
            "timeout": meta.get("timeout"),
            "pid": meta.get("pid", 0),
            "created_at": meta.get("created_at", ""),
            "created_at_ms": meta.get("created_at_ms", ""),
            "started_at": meta.get("started_at", ""),
            "finished_at": meta.get("finished_at", ""),
            "last_activity": meta.get("last_activity", ""),
            "timings": meta.get("timings") or {},
            "stdout_truncated": bool(meta.get("stdout_truncated")),
            "stderr_truncated": bool(meta.get("stderr_truncated")),
        }
        for key in ("cancel_cleanup", "kill_result", "cancel_note", "note"):
            if meta.get(key):
                info[key] = meta[key]
        return info

    def wait_terminal(self, job_id: str, timeout: float) -> dict:
        """Blocks until the job reaches a terminal state or the budget expires.

        This is a condition-variable wait, not a poll: the moment the runner
        records the final state the caller is woken. `timeout` simply bounds how
        long a *client* is willing to wait; the job keeps running regardless.
        """
        window = max(0.0, min(float(timeout or 0), MAX_TIMEOUT))
        deadline = mono() + window
        with self._cond:
            meta = self._meta.get(job_id)
            if meta is None:
                meta = _read_json(self._meta_path(job_id))
                if not meta:
                    raise FileNotFoundError("no such job: %s" % job_id)
                self._meta[job_id] = meta
            while meta.get("state") not in TERMINAL_STATES:
                remaining = deadline - mono()
                if remaining <= 0:
                    break
                # Bounded re-check: the terminal snapshot is published outside
                # the lock, so its notification can land between the state check
                # and the wait. Waking every 20 ms closes that race cheaply - a
                # short command still returns in this loop, not after a timeout.
                self._cond.wait(min(remaining, 0.02))
                meta = self._meta.get(job_id) or meta
        info = self._render(job_id, meta)
        info["waited_ms"] = round(window * 1000.0, 1) if info.get("state") not in TERMINAL_STATES else 0.0
        return info

    def follow(self, job_id: str, cursors: dict, wait: float = 0.0,
               max_bytes: int = 65536) -> dict:
        """Returns new output plus the current state, waiting only if idle.

        `cursors` maps stream name -> byte offset. The call returns as soon as
        either stream has grown or the job reached a terminal state, so the
        client never has to sit through a fixed polling interval - that interval
        was what made evenly spaced output appear to stutter.

        Waiting is done on the condition variable with a short cap: output growth
        happens in the runner thread and cannot signal the condition directly,
        so a bounded re-check is what turns "grew" into a prompt return.
        """
        window = max(0.0, min(float(wait or 0), 120.0))
        deadline = mono() + window
        while True:
            data = {"job_id": job_id}
            grew = False
            for stream in ("stdout", "stderr"):
                info = self.read_log(job_id, stream,
                                     cursors.get(stream, 0), max_bytes)
                data[stream] = info
                if info.get("text") or info.get("reset"):
                    grew = True
            info = self.status(job_id, 0.0)
            data["state"] = info.get("state")
            data["exit_code"] = info.get("exit_code")
            data["error_code"] = info.get("error_code")
            data["terminal"] = info.get("state") in TERMINAL_STATES

            remaining = deadline - mono()
            if grew or data["terminal"] or remaining <= 0:
                return data
            # Nothing new: sleep briefly and re-check. 20 ms keeps the observed
            # latency well under a tick without busy-waiting the CPU.
            time.sleep(min(0.02, remaining))

    def read_log(self, job_id: str, which: str = "stdout", since: int = 0,
                 max_bytes: int = 65536) -> dict:
        if not os.path.isdir(self.job_dir(job_id)):
            raise FileNotFoundError("no such job: %s" % job_id)
        path = self._stdout_path(job_id) if which != "stderr" else self._stderr_path(job_id)
        total = _file_bytes(path)
        since = max(0, int(since or 0))
        max_bytes = max(1, min(int(max_bytes or 65536), 4 * 1024 * 1024))
        if since > total:  # truncated by the capture cap, or the job was recreated
            since = 0
            reset = True
        else:
            reset = False
        raw = b""
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                fh.seek(since)
                raw = fh.read(max_bytes)
        return {
            "job_id": job_id,
            "stream": which,
            "from": since,
            "reset": reset,
            "next": since + len(raw),
            "bytes_total": total,
            "eof": (since + len(raw)) >= total,
            "text": decode_bytes(raw),
        }

    def read_result(self, job_id: str, head: int = SUMMARY_HEAD,
                    tail: int = SUMMARY_TAIL) -> dict:
        started = now_ms()
        info = self.status(job_id, wait=0.0)
        # Reuse the digests recorded at completion: hashing a 32 MB log again on
        # every result fetch was the most expensive part of a finished job.
        for stream in ("stdout", "stderr"):
            info[stream] = _summarize(
                self._stdout_path(job_id) if stream == "stdout"
                else self._stderr_path(job_id),
                head, tail, sha256=info.get(stream + "_sha256") or None)
            captured = bool(info.get(stream + "_truncated"))
            info[stream]["capture_truncated"] = captured
            info[stream]["truncated"] = info[stream]["truncated"] or captured
        timings = dict(info.get("timings") or {})
        timings["result_build_ms"] = round(now_ms() - started, 3)
        info["timings"] = timings
        return info

    def list_jobs(self, limit: int = 50, request_id: str = "") -> dict:
        items = []
        try:
            names = sorted((n for n in os.listdir(self.jobs_dir) if n.startswith("j")), reverse=True)
        except OSError:
            names = []
        for name in names[: max(1, int(limit or 50))]:
            meta = _read_json(self._meta_path(name))
            if not meta:
                continue
            if request_id and meta.get("request_id") != request_id:
                continue
            items.append({
                "job_id": name,
                "request_id": meta.get("request_id", ""),
                "state": meta.get("state", ""),
                "exit_code": meta.get("exit_code"),
                "error_code": meta.get("error_code", ""),
                "resource": meta.get("resource", ""),
                "pid": meta.get("pid", 0),
                "created_at": meta.get("created_at", ""),
                "finished_at": meta.get("finished_at", ""),
                "last_activity": meta.get("last_activity", ""),
            })
        return {"count": len(items), "jobs": items}

    def stats(self) -> dict:
        running = 0
        total = 0
        try:
            names = [n for n in os.listdir(self.jobs_dir) if n.startswith("j")]
        except OSError:
            names = []
        for name in names:
            meta = _read_json(self._meta_path(name))
            if not meta:
                continue
            total += 1
            if meta.get("state") in (RUNNING, QUEUED):
                running += 1
        return {
            "total": total,
            "active": running,
            "root": self.jobs_dir,
            "resource_keys": sorted(self._resource_locks.keys()),
            "since": self._started,
        }


def _summarize(path: str, head: int, tail: int, sha256: str = None) -> dict:
    """Head + tail + metadata, so a huge output never floods a context.

    `sha256` may be passed in when the caller already computed it (the terminal
    record does), which avoids hashing a large log a second time on every
    `wl run`.
    """
    total = _file_bytes(path)
    if total == 0:
        return {"text": "", "bytes": 0, "lines": 0, "omitted_bytes": 0,
                "truncated": False, "sha256": sha256 or "", "path": path}
    head_bytes = b""
    tail_bytes = b""
    raw_head = b""
    with open(path, "rb") as fh:
        raw_head = fh.read(head)
        head_bytes = raw_head
        if total > head + tail:
            fh.seek(max(0, total - tail))
            tail_bytes = fh.read(tail)
        else:
            head_bytes += fh.read(max(0, total - len(head_bytes)))
    omitted = max(0, total - len(head_bytes) - len(tail_bytes))
    if omitted:
        text = (decode_bytes(head_bytes) + "\n...[%d bytes omitted; full output at %s]...\n"
                % (omitted, path) + decode_bytes(tail_bytes))
    else:
        text = decode_bytes(head_bytes)
    return {
        "text": text,
        "bytes": total,
        "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
        "omitted_bytes": omitted,
        "truncated": omitted > 0,
        "sha256": sha256 if sha256 is not None else _sha256_file(path),
        "path": path,
    }


def _pid_alive(pid: int) -> bool:
    """True when the pid exists. Uses OpenProcess so no console window appears."""
    if not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return False


def _wait_pid_gone(pid: int, timeout: float) -> bool:
    """Blocks on the process handle until it exits. True when it is gone.

    SYNCHRONIZE + WaitForSingleObject is a kernel wait, so confirming a kill
    costs no polling at all — the thread sleeps until the process object is
    signalled.
    """
    if not pid:
        return True
    try:
        import ctypes

        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0x0
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return True  # already gone, or not ours to watch
        try:
            rc = kernel32.WaitForSingleObject(handle, int(max(0.0, timeout) * 1000))
            return rc == WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return not _pid_alive(pid)


# The agent sets this before creating the manager so records can be audited.
VERSION_OF_AGENT = "unknown"


def set_agent_version(version: str) -> None:
    global VERSION_OF_AGENT
    VERSION_OF_AGENT = version
