#!/usr/bin/env python3
"""WinBridge job client (Linux side).

Called by `wl`; can also be used directly. Talks to the Windows agent through
the reverse tunnel at 127.0.0.1:${WL_AGENT_PORT}.

Three timeouts are kept separate on purpose
-------------------------------------------
connect timeout     short, 5 s default          -> the tunnel is down
execution timeout   the job's own --timeout     -> enforced on Windows
client wait timeout connect + execution + margin -> how long *this* process waits

A client that stops waiting prints "state unknown / still running" and the job
id. It never claims the job failed and never kills it. Use `wl job status` /
`wl job result` afterwards, from any machine, even after reconnecting.

Exit codes (stable, script friendly)
------------------------------------
0    job SUCCEEDED
1    job FAILED (program ran and returned non-zero) - a real test failure
124  client wait timeout; job state unknown / still running
125  bridge unreachable (tunnel down, agent down, bad token)
126  the program could not be started (SPAWN_FAILED)
130  job was cancelled
2    usage error
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import sys
import tempfile
import time
import uuid

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_WAIT_TIMEOUT = 124
EXIT_TRANSPORT = 125
EXIT_SPAWN = 126
EXIT_CANCELLED = 130
EXIT_USAGE = 2

TERMINAL = ("SUCCEEDED", "FAILED", "TIMEOUT", "CANCELLED", "LOST", "SPAWN_ERROR")


def env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name) or default)
        return value if value > 0 else default
    except ValueError:
        return default


CONNECT_TIMEOUT = env_float("WL_CONNECT_TIMEOUT", 5.0)
WAIT_MARGIN = env_float("WL_WAIT_MARGIN", 30.0)
# One long-poll request covers this many seconds of waiting. The agent wakes it
# the moment the job changes, so a bigger window is strictly cheaper.
STATUS_WAIT = env_float("WL_STATUS_WAIT", 15.0)
# "submit and wait" for short commands: one round trip instead of three.
START_WAIT = env_float("WL_START_WAIT", 8.0)
# In text mode the same window is used for a different trade-off: a command that
# finishes inside it comes back complete in one round trip, but a longer one has
# its output held back until the window expires. Keeping this short is what makes
# `wl run` print live - a 3 s command starts streaming after 1 s instead of
# appearing all at once at the end.
START_WAIT_TEXT = env_float("WL_START_WAIT_TEXT", 1.0)
PORT = int(os.environ.get("WL_AGENT_PORT") or 18080)
TOKEN = (os.environ.get("WL_AGENT_TOKEN") or "").strip()


class TransportError(Exception):
    def __init__(self, message: str, code: str = "BRIDGE_UNREACHABLE"):
        super().__init__(message)
        self.code = code


class StopStreaming(Exception):
    """Raised when the local reader is gone, so live output should stop."""


def _looks_like_legacy_logs(data: dict) -> bool:
    """True when a `/job/logs` reply came from a pre-1.4.1 agent.

    The follow/cursors protocol added in 1.4.1 answers with *both* streams plus
    ``state``/``terminal``. An older Windows agent ignores ``follow`` and
    ``cursors`` entirely and returns a plain ``read_log`` document for one
    stream - ``stream``/``from``/``next``/``text`` and nothing else. Treating
    that as a follow reply meant ``terminal`` was never present, so the client
    sat on its own deadline: a 2 s job looked like a 60-150 s hang even though
    ``wl job status`` already showed SUCCEEDED (the mixed-version bug).
    """
    if not isinstance(data, dict):
        return False
    if "state" in data or "terminal" in data:
        return False
    return "stream" in data or "next" in data


# One keep-alive connection per client process, over a bare socket.
#
# Two measurements drove this: importing http.client costs ~48 ms of a ~60 ms
# client startup (it pulls in email/ssl machinery we never use against
# 127.0.0.1), and a request on an already-open socket costs 1-4 ms while a new
# one through the reverse tunnel costs ~100 ms. So the socket is opened by hand,
# TCP_NODELAY is set, and the connection is reused for the 2-3 requests one
# `wl run` makes.
_CONN = {"sock": None, "file": None}


def _drop_connection() -> None:
    fileobj = _CONN.get("file")
    sock = _CONN.get("sock")
    _CONN["sock"] = None
    _CONN["file"] = None
    for item in (fileobj, sock):
        try:
            if item is not None:
                item.close()
        except Exception:
            pass


def _connect(timeout: float):
    """Returns (socket, file object) for the tunnel, reusing a live one."""
    sock = _CONN.get("sock")
    if sock is not None:
        try:
            # A connection closed by the agent must be detected before writing.
            sock.settimeout(0)
            probe = sock.recv(1, socket.MSG_PEEK)
            if probe == b"":
                _drop_connection()
            else:
                sock.settimeout(timeout)
                return _CONN["sock"], _CONN["file"]
        except (BlockingIOError, socket.timeout):
            sock.settimeout(timeout)
            return _CONN["sock"], _CONN["file"]
        except OSError:
            _drop_connection()
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    fileobj = sock.makefile("rb")
    _CONN["sock"] = sock
    _CONN["file"] = fileobj
    return sock, fileobj


def _read_response(fileobj) -> tuple:
    """Reads one HTTP/1.1 response. Returns (status, body bytes, keep_alive)."""
    line = fileobj.readline()
    if not line:
        raise ConnectionError("agent closed the connection")
    parts = line.split(None, 2)
    if len(parts) < 2:
        raise ConnectionError("malformed status line: %r" % line[:80])
    status = int(parts[1])
    length = None
    keep_alive = True
    while True:
        header = fileobj.readline()
        if not header or header in (b"\r\n", b"\n"):
            break
        name, _, value = header.partition(b":")
        key = name.strip().lower()
        if key == b"content-length":
            length = int(value.strip())
        elif key == b"connection":
            keep_alive = value.strip().lower() != b"close"
    if length is None:
        raise ConnectionError("response had no Content-Length")
    body = fileobj.read(length)
    if len(body) != length:
        raise ConnectionError("short response body (%d of %d)"
                              % (len(body), length))
    return status, body, keep_alive


def api(path: str, payload: dict = None, timeout: float = None) -> dict:
    """One HTTP call to the agent. Raises TransportError, never OSError.

    Deliberately hand-rolled over a socket: the peer is always the loopback end
    of the tunnel, so URL parsing, proxy lookup and TLS are dead weight.
    """
    if not TOKEN:
        raise TransportError(
            "no token: run install-win.ps1 on the Windows side, or check "
            "~/WinLinuxBridge/config/bridge.env", "NO_TOKEN")
    body = b""
    headers = [("Authorization", "Bearer " + TOKEN),
               ("Accept", "application/json"),
               ("Host", "127.0.0.1:%d" % PORT)]
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers.append(("Content-Type", "application/json; charset=utf-8"))
    method = "POST" if payload is not None else "GET"
    head = ["%s %s HTTP/1.1" % (method, path)]
    head.extend("%s: %s" % item for item in headers)
    head.append("Content-Length: %d" % len(body))
    raw_request = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body

    span = timeout or CONNECT_TIMEOUT * 4
    try:
        sock, fileobj = _connect(span)
        sock.settimeout(span)
        sock.sendall(raw_request)
        status, raw, keep_alive = _read_response(fileobj)
        if not keep_alive:
            _drop_connection()
    except TransportError:
        raise
    except (socket.timeout, ConnectionError, OSError, ValueError) as exc:
        _drop_connection()
        raise TransportError(
            "cannot reach the bridge at 127.0.0.1:%d (%s). "
            "The Windows side is down or the tunnel dropped; it self-heals in "
            "10-30 s, or start it with win\\start-gui.cmd." % (PORT, exc))
    if status >= 400:
        text = raw.decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
            detail = parsed.get("detail") or parsed.get("error") or text
        except Exception:
            detail = text or ("HTTP %d" % status)
        raise TransportError("agent rejected the request (HTTP %d): %s"
                             % (status, detail), "AGENT_ERROR")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportError("agent returned invalid JSON: %s" % exc, "AGENT_ERROR")
    if not isinstance(result, dict):
        raise TransportError("agent returned a non-object JSON response", "AGENT_ERROR")
    if "error" in result or result.get("ok") is False or result.get("transport_ok") is False:
        raise TransportError(str(result.get("detail") or result.get("error")
                                 or "agent reported failure"), "AGENT_ERROR")
    return result


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def emit_json(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def render_result(result: dict, mode: str) -> None:
    """text = program output; summary = metadata only; json = everything."""
    if mode == "json":
        emit_json(result)
        return

    stdout = result.get("stdout") or {}
    stderr = result.get("stderr") or {}

    if mode == "summary":
        emit_json({
            "job_id": result.get("job_id"),
            "state": result.get("state"),
            "exit_code": result.get("exit_code"),
            "error_code": result.get("error_code"),
            "detail": result.get("detail"),
            "stdout_bytes": stdout.get("bytes"),
            "stderr_bytes": stderr.get("bytes"),
            "stdout_truncated": stdout.get("truncated"),
            "stderr_truncated": stderr.get("truncated"),
            "stdout_capture_truncated": stdout.get("capture_truncated", False),
            "stderr_capture_truncated": stderr.get("capture_truncated", False),
            "stdout_path": stdout.get("path"),
            "stderr_path": stderr.get("path"),
            "stdout_sha256": stdout.get("sha256"),
            "stderr_sha256": stderr.get("sha256"),
            "stdout_head": (stdout.get("text") or "")[:400],
            "stderr_head": (stderr.get("text") or "")[:400],
        })
        return

    text = stdout.get("text") or ""
    if text:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
    err = stderr.get("text") or ""
    if err:
        sys.stderr.write(err)
        if not err.endswith("\n"):
            sys.stderr.write("\n")
    detail = result.get("detail") or ""
    if detail:
        sys.stderr.write("[winbridge] %s\n" % detail)
    for name, stream in (("stdout", stdout), ("stderr", stderr)):
        if stream.get("capture_truncated"):
            sys.stderr.write("[winbridge] %s capture truncated: data was discarded; "
                             "retained output at %s\n" % (name, stream.get("path", "")))
        elif stream.get("truncated"):
            sys.stderr.write("[winbridge] %s summary truncated (%s bytes omitted); "
                             "full output at %s; use wl job logs %s --stream %s\n"
                             % (name, stream.get("omitted_bytes", 0), stream.get("path", ""),
                                result.get("job_id", ""), name))


def render_tail(result: dict) -> None:
    """Diagnostics only: used after the output was already streamed live."""
    stdout = result.get("stdout") or {}
    stderr = result.get("stderr") or {}
    detail = result.get("detail") or ""
    timed_out = result.get("state") == "TIMEOUT"
    # The agent's `detail` already says "execution timeout after Ns", so only add
    # the kill note when it is not there: two near identical lines read like two
    # separate problems.
    if detail and not (timed_out and "timeout" in detail.lower()):
        sys.stderr.write("[winbridge] %s\n" % detail)
    elif detail and timed_out:
        sys.stderr.write("[winbridge] %s; the process tree was killed\n" % detail)
    elif timed_out:
        sys.stderr.write("[winbridge] execution timeout; the process tree was killed\n")
    for name, stream in (("stdout", stdout), ("stderr", stderr)):
        if stream.get("capture_truncated"):
            sys.stderr.write("[winbridge] %s capture truncated: data was discarded; "
                             "retained output at %s\n" % (name, stream.get("path", "")))


def exit_code_for(result: dict) -> int:
    state = result.get("state")
    if state == "SUCCEEDED":
        return EXIT_OK
    if state == "SPAWN_ERROR":
        return EXIT_SPAWN
    if state in ("CANCELLED",):
        return EXIT_CANCELLED
    if state in ("TIMEOUT", "LOST", "FAILED"):
        rc = result.get("exit_code")
        if isinstance(rc, int) and 0 < rc < 256:
            return rc
        return EXIT_FAILED
    return EXIT_FAILED


# --------------------------------------------------------------------------- #
# wait loop: polling a durable job, never blocking on one HTTP request
# --------------------------------------------------------------------------- #
def wait_for(job_id: str, deadline: float, poll: float = None) -> dict:
    """Long-polls the agent until the job is terminal or the budget expires.

    The agent answers as soon as the job changes, so a large `poll` window costs
    nothing: one HTTP request covers up to `poll` seconds of waiting, instead of
    waking every 2 s to ask "any news?". Fewer round trips, lower latency.
    """
    window = STATUS_WAIT if poll is None else poll
    info = {"job_id": job_id, "state": "UNKNOWN"}
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return info
        # Long poll: ask the agent to hold the request until the job changes,
        # but never past our own deadline.
        budget = min(window, remaining)
        try:
            info = api("/job/status",
                       {"job_id": job_id, "wait": budget},
                       timeout=min(remaining, max(CONNECT_TIMEOUT, budget + 15.0)))
        except TransportError:
            # Losing the connection while waiting is not a job failure.
            raise
        if info.get("state") in TERMINAL:
            return info
        if time.monotonic() >= deadline:
            return info


# --------------------------------------------------------------------------- #
# live output: behave like a local terminal while the job keeps running
# --------------------------------------------------------------------------- #
STREAM_TICK = env_float("WL_STREAM_TICK", 0.4)


def _drain(job_id: str, cursors: dict, sink_stdout, sink_stderr) -> bool:
    """Copies any new bytes of both streams to the given sinks.

    Returns True when either stream reported a cursor reset (capture cap or a
    recreated job), so the caller can tell the user once.
    """
    reset = False
    for stream, sink in (("stdout", sink_stdout), ("stderr", sink_stderr)):
        if sink is None:
            continue
        try:
            data = api("/job/logs",
                       {"job_id": job_id, "stream": stream,
                        "since": cursors.get(stream, 0), "max_bytes": 65536},
                       timeout=max(CONNECT_TIMEOUT * 4, 30.0))
        except TransportError:
            # A transient read failure must not abort a still-running job.
            return reset
        if data.get("reset"):
            reset = True
        text = data.get("text") or ""
        if text:
            try:
                sink.write(text)
                sink.flush()
            except (BrokenPipeError, OSError, ValueError):
                # The reader went away (Ctrl+C, `| head`). Keep the job alive and
                # stop trying to print; the records stay on disk.
                raise StopStreaming()
        cursors[stream] = int(data.get("next") or cursors.get(stream, 0))
    return reset


def _legacy_consume(data: dict, cursors: dict, emit) -> None:
    """Consume one single-stream ``read_log`` reply from an old agent.

    A pre-1.4.1 agent answers a follow request with a plain ``read_log``
    document (``stream``/``next``/``text``) for **one** stream, so it is wrapped
    into the follow shape and handed to the same sink.
    """
    stream = str(data.get("stream") or "stdout")
    block = {"text": data.get("text") or "",
             "next": int(data.get("next") or cursors.get(stream, 0)),
             "reset": bool(data.get("reset"))}
    # Advance the cursor here as well as in ``emit``: ``_legacy_tick`` reads it
    # to ask for the next slice, and a caller that passes a plain sink (a test,
    # or the StopStreaming path) must not leave it stranded at 0.
    if block["next"]:
        cursors[stream] = block["next"]
    emit({stream: block})


def _legacy_tick(job_id: str, cursors: dict, emit, deadline: float) -> dict:
    """One drain+poll cycle for an agent that has no follow protocol.

    Drains each stream from its cursor and asks for the job state separately, so
    a finished job is noticed on the very next tick instead of at the deadline.
    A short sleep keeps a still-running job from spinning the CPU.
    """
    for stream in ("stdout", "stderr"):
        try:
            data = api("/job/logs",
                       {"job_id": job_id, "stream": stream,
                        "since": cursors.get(stream, 0), "max_bytes": 65536},
                       timeout=max(CONNECT_TIMEOUT * 4, 30.0))
        except TransportError:
            # A transient read failure must not abort a still-running job.
            data = {}
        if data:
            _legacy_consume(data, cursors, emit)
    try:
        # ``wait=0`` returns immediately; the agent has no follow protocol, so
        # long-polling here would just repeat the same 15 s stall.
        info = api("/job/status", {"job_id": job_id, "wait": 0},
                   timeout=max(CONNECT_TIMEOUT * 4, 30.0))
    except TransportError:
        return {"job_id": job_id, "state": "UNKNOWN"}
    state = info.get("state")
    if state not in TERMINAL:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.1, remaining))
    return info


def stream_job(job_id: str, deadline: float, out_mode: str) -> dict:
    """Follows a running job, printing output the moment it appears.

    One `/job/logs` call with cursors returns new output AND the job state, and
    the agent answers as soon as either the output grows or the state changes.
    That is what keeps a once-per-second command looking evenly spaced: the old
    drain-then-sleep-status loop quantised arrivals to a 400 ms tick, so lines
    that appeared just after a drain were delayed by up to a full tick.

    The job itself is untouched; stopping the client (Ctrl+C) never kills it.
    Returns the terminal status record, or the last status if the budget ran out.
    """
    cursors = {"stdout": 0, "stderr": 0}
    info = {"job_id": job_id, "state": "UNKNOWN"}
    warned_reset = False
    out_sink = sys.stdout if out_mode == "text" else None
    err_sink = sys.stderr if out_mode == "text" else None

    def emit(data):
        """Writes whatever arrived. Raises StopStreaming if the reader is gone."""
        nonlocal warned_reset
        for stream, sink in (("stdout", out_sink), ("stderr", err_sink)):
            block = data.get(stream) or {}
            if block.get("reset") and not warned_reset:
                warned_reset = True
                sys.stderr.write("[winbridge] output history was truncated; "
                                 "early bytes are no longer on disk\n")
            cursors[stream] = int(block.get("next") or cursors.get(stream, 0))
            text = block.get("text") or ""
            if text and sink is not None:
                try:
                    sink.write(text)
                    sink.flush()
                except (BrokenPipeError, OSError, ValueError):
                    raise StopStreaming()

    try:
        legacy = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return info
            if legacy:
                # Pre-1.4.1 agent: it ignores follow/cursors and never reports
                # state, so the follow loop below would sit here until the
                # client's deadline (a 2 s job looked like a 60-150 s hang).
                # Poll the real status and drain each stream by cursor instead.
                info = _legacy_tick(job_id, cursors, emit, deadline)
                if info.get("state") in TERMINAL:
                    return info
                if info.get("_gone"):
                    return info
                continue
            data = api("/job/logs",
                       {"job_id": job_id, "follow": True, "cursors": cursors,
                        "wait": min(STATUS_WAIT, remaining), "max_bytes": 65536},
                       timeout=max(CONNECT_TIMEOUT * 4,
                                   min(STATUS_WAIT, remaining) + 15.0))
            if _looks_like_legacy_logs(data):
                # An old agent answered: switch to the legacy drain/poll loop
                # from the next iteration (this reply still carries output).
                legacy = True
                sys.stderr.write("[winbridge] agent does not support streamed "
                                 "job output; falling back to status polling "
                                 "(update the Windows side to 1.4.1+)\n")
                _legacy_consume(data, cursors, emit)
                continue
            emit(data)
            info = {"job_id": job_id, "state": data.get("state"),
                    "exit_code": data.get("exit_code"),
                    "error_code": data.get("error_code")}
            if data.get("terminal") or data.get("state") in TERMINAL:
                # One last read so the tail is never lost.
                tail = api("/job/logs",
                           {"job_id": job_id, "follow": True, "cursors": cursors,
                            "wait": 0, "max_bytes": 65536},
                           timeout=max(CONNECT_TIMEOUT * 4, 30.0))
                if not _looks_like_legacy_logs(tail):
                    emit(tail)
                    info = {"job_id": job_id, "state": tail.get("state"),
                            "exit_code": tail.get("exit_code"),
                            "error_code": tail.get("error_code")}
                return info
    except StopStreaming:
        # The local reader closed (Ctrl+C, `| head`). Keep following the job so
        # the caller still gets the real state and exit code, but print nothing.
        sys.stderr.write("[winbridge] output reader closed; still following job "
                         "%s (wl job status %s)\n" % (job_id, job_id))
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return info
                data = api("/job/logs",
                           {"job_id": job_id, "follow": True, "cursors": cursors,
                            "wait": min(STATUS_WAIT, remaining), "max_bytes": 1},
                           timeout=max(CONNECT_TIMEOUT * 4, remaining + 15.0))
                info = {"job_id": job_id, "state": data.get("state"),
                        "exit_code": data.get("exit_code"),
                        "error_code": data.get("error_code")}
                if data.get("terminal"):
                    return info
        except TransportError:
            return info


# --------------------------------------------------------------------------- #
# skill memory: the one thing the CLI cannot see is how *hard* a task was
# --------------------------------------------------------------------------- #
def _state_dir() -> str:
    """Where the client keeps per-machine notes that must outlive one call.

    Not under the delivery folder: an upgrade replaces that tree, and the point
    of these files is to survive one.  ``WL_STATE_DIR`` overrides it for tests.
    """
    override = (os.environ.get("WL_STATE_DIR") or "").strip()
    if override:
        base = override
    else:
        base = os.path.join(os.path.expanduser("~"), "WinLinuxBridge", "state")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        return base
    return base


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _write_json(path: str, value) -> None:
    """Atomic replace, so a crash never leaves a half-written footprint."""
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".wl-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=1)
                handle.write("\n")
            os.replace(tmp, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise
    except OSError:
        pass                    # a read-only home must never fail a command


def effort_path() -> str:
    return os.path.join(_state_dir(), "effort.json")


def _task_signature(result: dict, command: str) -> str:
    """A stable key for "the same thing I tried before".

    The raw command text changes on every iteration (``ping -n 4`` becomes
    ``ping -n 6``), so the marker is the command plus the **verb and the first
    token** of it - close enough to catch "I kept fighting the same command" and
    loose enough that a re-worded retry still counts (R-300).
    """
    words = (command or "").strip().split()
    head = " ".join(words[:2])[:80]
    return head or result.get("job_id") or "?"


#: A task that took this long, or failed this many times, is worth a skill.
EFFORT_SECONDS = env_float("WL_SKILL_SECONDS", 300.0)
EFFORT_FAILURES = int(env_float("WL_SKILL_FAILURES", 3.0))
#: Don't nag more than this often in one machine (seconds).
EFFORT_COOLDOWN = env_float("WL_SKILL_COOLDOWN", 1800.0)


def track_effort(result: dict, command: str, elapsed: float) -> None:
    """Record one run and, when it looks like a fight, say so once.

    The CLI cannot read "this was hard, I retried six times and only the last
    attempt worked" - only the agent knows that.  What it *can* observe is the
    shape of the effort: the same command failing over and over, or a single
    call that ate minutes.  That is enough to make the reminder arrive exactly
    when it is earned, instead of a generic nag after every command that
    everybody learns to ignore.

    The note is written to stderr (stdout stays pure JSON) and names the command
    that should become a skill, plus the one-liner that creates it.
    """
    state = _read_json(effort_path(), {})
    if not isinstance(state, dict):
        state = {}
    now = time.time()
    signature = _task_signature(result, command)
    entry = state.get(signature) or {"runs": 0, "failures": 0,
                                     "first": now, "told": 0.0}
    if not isinstance(entry, dict):
        entry = {"runs": 0, "failures": 0, "first": now, "told": 0.0}
    entry["runs"] = int(entry.get("runs") or 0) + 1
    entry["last"] = now
    if result.get("state") != "SUCCEEDED":
        entry["failures"] = int(entry.get("failures") or 0) + 1
    entry["elapsed"] = round(max(float(entry.get("elapsed") or 0.0), elapsed), 1)
    state[signature] = entry

    # Bound the file: keep the most recently touched 40 signatures.
    if len(state) > 40:
        ordered = sorted(state.items(), key=lambda item: item[1].get("last", 0))
        state = dict(ordered[-40:])
    _write_json(effort_path(), state)

    hard = (entry["failures"] >= EFFORT_FAILURES
            or entry["elapsed"] >= EFFORT_SECONDS)
    if not hard:
        return
    if now - float(entry.get("told") or 0.0) < EFFORT_COOLDOWN:
        return
    entry["told"] = now
    _write_json(effort_path(), state)
    _skill_nudge(signature, entry)


def _skill_nudge(signature: str, entry: dict) -> None:
    """One stderr paragraph, phrased so it survives being skimmed."""
    name = _suggest_skill_name(signature)
    failures = entry.get("failures") or 0
    suffix = "（{} 次失败）".format(failures) if failures else ""
    sys.stderr.write(
        "\n[skill] 这次的 {sig!r} 尝试了 {runs} 次、累计 {elapsed:.0f}s{fail}。\n"
        "        这类\"试了很多次才对\"的经过，下次别再重新试错——\n"
        "        CLI 看不到难度，只有你知道。收工前把它沉淀下来：\n"
        "            wl skill new {name}\n"
        "        然后把实际跑通的那条命令、判定标准和踩过的坑填进去\n"
        "        （六段结构见 example/_template/README.md）。\n"
        "        如果这次不值得记录，忽略本提示即可，30 分钟内不再重复。\n"
        .format(sig=signature, runs=entry.get("runs", 1),
                elapsed=float(entry.get("elapsed") or 0.0),
                fail=suffix, name=name))


def _suggest_skill_name(signature: str) -> str:
    """Turn 'bk_loader -p COM3' into a kebab-case skill folder suggestion."""
    keep = []
    for char in signature.lower():
        if char.isalnum():
            keep.append(char)
        elif keep and keep[-1] != "-":
            keep.append("-")
    slug = "".join(keep).strip("-")
    return slug[:40] or "new-skill"


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_run(args) -> int:
    run_started = time.monotonic()
    request_id = args.request_id or ("cli-" + uuid.uuid4().hex[:16])
    # --json is the short form of --output json, and it must win over text.
    out_mode = "json" if args.json else args.output

    payload = {
        "request_id": request_id,
        "timeout": float(args.timeout),
        "shell": args.shell,
    }
    if args.resource:
        payload["resource"] = args.resource
    if args.cwd:
        payload["cwd"] = args.cwd
    if args.env:
        payload["env"] = dict(item.split("=", 1) for item in args.env if "=" in item)
    if args.stdin_text is not None:
        payload["stdin"] = args.stdin_text

    # argparse REMAINDER keeps a literal "--" boundary token; drop it so the
    # program never receives it as an argument.
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]

    if args.exe:
        payload["exe"] = args.exe
        payload["argv"] = command
    else:
        if not command:
            sys.stderr.write("wl: run needs a command\n")
            return EXIT_USAGE
        payload["cmd"] = (command if args.shell == "none" and len(command) > 1
                          else " ".join(command))

    # Client wait = execution timeout + transfer margin, unless overridden.
    wait_seconds = args.wait if args.wait and args.wait > 0 else (float(args.timeout) + WAIT_MARGIN)
    deadline = time.monotonic() + wait_seconds
    if not args.no_wait:
        # Ask the agent to hold the start call briefly: a command that finishes
        # inside this window comes back complete, so the whole `wl run` is ONE
        # round trip. Anything slower still returns its durable job id.
        # Text mode uses a much shorter window because it streams afterwards: a
        # long wait here would sit on the output instead of showing it.
        start_window = START_WAIT_TEXT if out_mode == "text" else START_WAIT
        start_window = min(start_window, wait_seconds)
        payload["wait"] = start_window

    try:
        info = api("/job/start", payload,
                   timeout=(max(CONNECT_TIMEOUT, 15.0) if args.no_wait else
                            min(wait_seconds, max(CONNECT_TIMEOUT, 15.0,
                                                  payload.get("wait", 0.0) + 10.0))))
        if not isinstance(info.get("job_id"), str) or not info["job_id"]:
            raise TransportError("agent returned no job_id", "AGENT_ERROR")
    except TransportError as exc:
        if out_mode == "json":
            emit_json({"request_id": request_id, "job_id": None,
                       "transport_ok": False, "state": "UNKNOWN",
                       "error_code": exc.code, "detail": str(exc)})
        else:
            sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT

    job_id = info.get("job_id") or ""
    if info.get("deduplicated"):
        sys.stderr.write("[winbridge] request_id already ran; reusing job %s\n" % job_id)

    if args.no_wait:
        if out_mode == "json":
            emit_json(info)
        else:
            sys.stdout.write(job_id + "\n")
        return EXIT_OK

    if info.get("completed"):
        info.setdefault("request_id", request_id)
        render_result(info, out_mode)
        # A command that finished inside the start window returns here, so this
        # is the *only* place a short failing command passes through.
        with contextlib.suppress(Exception):
            track_effort(info, " ".join(command), time.monotonic() - run_started)
        return exit_code_for(info)

    try:
        # Stream while it runs so a long job behaves like a local terminal;
        # json/summary modes cannot stream, they need the final record only.
        if out_mode == "text":
            info = stream_job(job_id, deadline, out_mode)
        else:
            info = wait_for(job_id, deadline)
    except TransportError as exc:
        # The job keeps running on Windows. Say so instead of pretending.
        if out_mode == "json":
            emit_json({"request_id": request_id, "job_id": job_id,
                       "transport_ok": False, "state": "UNKNOWN",
                       "error_code": exc.code, "detail": str(exc),
                       "hint": "the job may still be running: wl job status %s" % job_id})
        else:
            sys.stderr.write(
                "wl: lost the bridge while waiting (%s).\n"
                "    The job is NOT known to have failed; its state is unknown.\n"
                "    Query it later with:  wl job status %s\n" % (exc, job_id))
        return EXIT_TRANSPORT

    if info.get("state") not in TERMINAL:
        # A run that ate the whole budget is exactly the "this was hard" case
        # the reminder exists for, so record it before reporting.
        with contextlib.suppress(Exception):
            track_effort(info, " ".join(command), time.monotonic() - run_started)
        if out_mode == "json":
            emit_json({
                "request_id": request_id, "job_id": job_id,
                "transport_ok": True, "state": info.get("state"),
                "error_code": "CLIENT_WAIT_TIMEOUT",
                "detail": "still running after %.0fs; state is unknown, not failed"
                          % wait_seconds,
                "pid": info.get("pid"), "started_at": info.get("started_at"),
                "hint": "wl job status %s | wl job logs %s | wl job cancel %s"
                        % (job_id, job_id, job_id),
            })
        else:
            sys.stderr.write(
                "wl: still running after %.0fs - STATE UNKNOWN, this is NOT a failure.\n"
                "    job id: %s  (pid %s, started %s)\n"
                "    follow it:  wl job status %s\n"
                "    its log  :  wl job logs %s -f\n"
                "    stop it  :  wl job cancel %s\n"
                % (wait_seconds, job_id, info.get("pid"), info.get("started_at"),
                   job_id, job_id, job_id))
        return EXIT_WAIT_TIMEOUT

    try:
        result = api("/job/result", {"job_id": job_id},
                     timeout=max(CONNECT_TIMEOUT * 4, 30.0))
    except TransportError as exc:
        detail = ("job %s finished as %s but the result could not be fetched (%s)"
                  % (job_id, info.get("state"), exc))
        if out_mode == "json":
            emit_json({"request_id": request_id, "job_id": job_id,
                       "transport_ok": False, "state": info.get("state"),
                       "error_code": exc.code, "detail": detail,
                       "hint": "wl job result %s" % job_id})
        else:
            sys.stderr.write("wl: %s; retry: wl job result %s\n" % (detail, job_id))
        return EXIT_TRANSPORT

    result.setdefault("request_id", request_id)
    if out_mode == "text":
        # Text mode already streamed the program output live; printing it again
        # would double every line. Only the diagnostics below still apply.
        render_tail(result)
    else:
        render_result(result, out_mode)
    # Remember that this command was fought over; a long or repeatedly failing
    # one earns a one-line reminder to write it down while it is still fresh.
    with contextlib.suppress(Exception):
        track_effort(result, " ".join(command), time.monotonic() - run_started)
    return exit_code_for(result)


def cmd_batch(args) -> int:
    """Runs a plan of steps sequentially, each as its own durable job.

    Plan shape (JSON, from --file or stdin):
      {"resource": "serial:COM139", "continue_on_error": false, "timeout": 60,
       "steps": [{"name": "probe", "cmd": "echo hi", "shell": "cmd"},
                 {"name": "run", "exe": "tool.exe", "argv": ["cli", "info"]}]}

    A step naming the same resource key is serialised on the Windows side, so
    two serial operations can never interleave. Every step keeps its own job id
    and can be queried or cancelled afterwards.
    """
    try:
        if args.file:
            with open(args.file, "r", encoding="utf-8-sig") as fh:
                plan = json.load(fh)
        else:
            plan = json.load(sys.stdin)
    except Exception as exc:
        sys.stderr.write("wl: cannot read the plan: %s\n" % exc)
        return EXIT_USAGE

    steps = plan.get("steps") or []
    if not isinstance(steps, list) or not steps:
        sys.stderr.write("wl: the plan needs a non-empty 'steps' array\n")
        return EXIT_USAGE

    prefix = args.request_id or plan.get("request_id") or ("batch-" + uuid.uuid4().hex[:12])
    shared_resource = plan.get("resource") or ""
    continue_on_error = bool(plan.get("continue_on_error"))
    default_timeout = float(plan.get("timeout") or args.timeout)
    wait_seconds = args.wait if args.wait and args.wait > 0 else default_timeout + WAIT_MARGIN

    results = []
    started = time.monotonic()
    for index, step in enumerate(steps):
        name = str(step.get("name") or ("step%d" % index))
        payload = {key: step[key] for key in
                   ("cmd", "shell", "cwd", "env", "exe", "argv", "stdin", "on_timeout")
                   if key in step}
        payload["timeout"] = float(step.get("timeout") or default_timeout)
        payload["resource"] = str(step.get("resource") or shared_resource)
        payload["request_id"] = "%s:%s" % (prefix, name)

        job_id = None
        deadline = time.monotonic() + wait_seconds
        try:
            info = api("/job/start", payload,
                       timeout=min(wait_seconds, max(CONNECT_TIMEOUT, 15.0)))
            job_id = info.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise TransportError("agent returned no job_id", "AGENT_ERROR")
            final = wait_for(job_id, deadline)
        except TransportError as exc:
            results.append({"name": name, "job_id": job_id, "state": "UNKNOWN",
                            "transport_ok": False, "error_code": exc.code,
                            "detail": str(exc)})
            break

        entry = {
            "name": name,
            "job_id": job_id,
            "state": final.get("state"),
            "exit_code": final.get("exit_code"),
            "error_code": final.get("error_code"),
            "transport_ok": True,
            "deduplicated": bool(info.get("deduplicated")),
        }
        if final.get("state") not in TERMINAL:
            entry["error_code"] = "CLIENT_WAIT_TIMEOUT"
            entry["detail"] = "still running; query job %s later" % job_id
        results.append(entry)

        if final.get("state") != "SUCCEEDED" and not continue_on_error:
            break

    overall_ok = (all(item.get("state") == "SUCCEEDED" for item in results)
                  and len(results) == len(steps))
    summary = {
        "request_id": prefix,
        "ok": overall_ok,
        "transport_ok": all(item.get("transport_ok") for item in results),
        "step_count": len(steps),
        "ran": len(results),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "steps": results,
    }
    emit_json(summary)
    if not summary["transport_ok"]:
        return EXIT_TRANSPORT
    if any(item.get("state") not in TERMINAL for item in results):
        return EXIT_WAIT_TIMEOUT
    return EXIT_OK if overall_ok else EXIT_FAILED


def cmd_status(args) -> int:
    try:
        info = api("/job/status",
                   {"job_id": args.job_id, "wait": float(args.wait or 0)},
                   timeout=max(CONNECT_TIMEOUT * 4, float(args.wait or 0) + 15))
    except TransportError as exc:
        sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT
    if args.json:
        emit_json(info)
    else:
        for key in ("job_id", "state", "exit_code", "error_code", "pid",
                    "started_at", "finished_at", "last_activity", "stdout_bytes",
                    "stderr_bytes", "resource", "detail"):
            value = info.get(key)
            if value not in (None, "", 0):
                sys.stdout.write("%-14s %s\n" % (key, value))
    # A status query with an explicit budget that expired is the same "state
    # unknown" case as `wl run --wait`: say 124 instead of a silent success.
    if args.wait and args.wait > 0 and info.get("state") not in TERMINAL:
        sys.stderr.write("wl: job %s is still %s after %gs; state is unknown\n"
                         % (args.job_id, info.get("state"), float(args.wait)))
        return EXIT_WAIT_TIMEOUT
    return EXIT_OK


def cmd_logs(args) -> int:
    cursor = int(args.since or 0)
    chunk = 1 if args.follow else 0
    data = {}
    while True:
        try:
            data = api("/job/logs",
                       {"job_id": args.job_id, "stream": args.stream,
                        "since": cursor, "max_bytes": int(args.max_bytes)},
                       timeout=max(CONNECT_TIMEOUT * 4, 30.0))
        except TransportError as exc:
            sys.stderr.write("wl: %s\n" % exc)
            return EXIT_TRANSPORT
        if data.get("reset") and not args.json:
            sys.stderr.write("[winbridge] log shrank below cursor %d (capture cap or "
                             "restart); restarting from byte 0\n" % cursor)
        if args.json:
            emit_json(data)
        else:
            sys.stdout.write(data.get("text") or "")
            sys.stdout.flush()
        cursor = int(data.get("next") or cursor)
        if not args.follow:
            break
        time.sleep(1.0)
        chunk += 1
        if chunk > int(args.max_polls):
            break
    if not args.json and not args.follow:
        sys.stderr.write("[cursor %d / %d bytes]\n"
                         % (cursor, data.get("bytes_total", 0)))
    return EXIT_OK


def cmd_result(args) -> int:
    try:
        result = api("/job/result", {"job_id": args.job_id},
                     timeout=max(CONNECT_TIMEOUT * 4, 30.0))
    except TransportError as exc:
        sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT
    render_result(result, "json" if args.json else args.output)
    if result.get("state") not in TERMINAL:
        sys.stderr.write("wl: job %s is not terminal; state is unknown / still running\n"
                         % args.job_id)
        return EXIT_WAIT_TIMEOUT
    return exit_code_for(result)


def cmd_cancel(args) -> int:
    try:
        info = api("/job/cancel", {"job_id": args.job_id, "note": args.note or ""},
                   timeout=max(CONNECT_TIMEOUT * 4, 60.0))
    except TransportError as exc:
        sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT
    if args.json:
        emit_json(info)
        return EXIT_OK
    cleanup = info.get("cancel_result") or {}
    sys.stdout.write("job %s -> %s\n" % (info.get("job_id"), info.get("state")))
    if cleanup:
        sys.stdout.write("killed: %s   already finished: %s\n"
                         % (cleanup.get("killed"), cleanup.get("already_finished")))
        alive = (cleanup.get("cleanup") or {}).get("alive")
        if alive is not None:
            sys.stdout.write("process still alive: %s\n" % alive)
    return EXIT_OK


def cmd_list(args) -> int:
    try:
        data = api("/job/list", {"limit": int(args.limit),
                                 "request_id": args.request_id or ""},
                   timeout=max(CONNECT_TIMEOUT * 4, 30.0))
    except TransportError as exc:
        sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT
    if args.json:
        emit_json(data)
        return EXIT_OK
    sys.stdout.write("%-24s %-10s %-6s %-22s %s\n"
                     % ("job_id", "state", "exit", "error_code", "request_id"))
    for job in data.get("jobs", []):
        sys.stdout.write("%-24s %-10s %-6s %-22s %s\n"
                         % (job.get("job_id"), job.get("state"),
                            job.get("exit_code"), job.get("error_code"),
                            job.get("request_id")))
    return EXIT_OK


def _example_dir() -> str:
    """``example/`` next to this client, or under the home bridge folder."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), "example"),
        os.path.join(os.path.expanduser("~"), "WinLinuxBridge", "example"),
    ]
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return candidates[0]


SKILL_SECTIONS = ("用途", "前置条件", "用法", "判定标准", "已知坑", "验证")


def _skill_readme(name: str, summary: str, command: str) -> str:
    """The six-section skeleton, pre-filled with what the caller already knows."""
    lines = [f"# {name} — {summary or '一句话说明它只解决什么问题'}", "",
             "> 由 `wl skill new` 生成的骨架。请把 `……` 换成实际内容，",
             "> 尤其是**实际跑通过的那条命令**和**踩过的坑**。", ""]
    for section in SKILL_SECTIONS:
        lines.append(f"## {section}")
        if section == "用途":
            lines += ["", f"- 只解决：{summary or '……'}",
                      "- 明确不解决（属于别的技能，给出路径）：……"]
        elif section == "前置条件":
            lines += ["", "| 项 | 值 | 说明 |", "| --- | --- | --- |",
                      "| 工具路径 | …… | 在 Windows 哪、什么版本 |",
                      "| 端口 / 设备 | …… | 谁独占、要不要先放开 |",
                      "| 谁必须先完成 | `../<other-skill>/README.md` | 用引用，不要复制步骤 |"]
        elif section == "用法":
            lines += ["", "```bash", command or "wl run --shell cmd \"echo hello\"", "```"]
        elif section == "判定标准":
            lines += ["", "- 成功：输出/日志里出现 `……`",
                      "- 失败：出现 `……`",
                      "- 超时如何处理：**不要重跑**，先 `wl job status <id> --json`"]
        elif section == "已知坑":
            lines += ["", "1. ……（试错过程中踩过的坑，越具体越省下一次的时间）"]
        else:                                    # 验证
            lines += ["", "- 用什么命令确认这套做法现在仍然成立：",
                      "  ```bash", "  ……", "  ```"]
        lines.append("")
    return "\n".join(lines) + "\n"


def cmd_skill(args) -> int:
    """``wl skill``: the only place that knows *how* to record a skill.

    Docs telling an agent "remember to write a skill" are read once and then
    forgotten under task pressure.  Making the action a single command with the
    skeleton already on disk removes the friction that made it get skipped.
    """
    action = getattr(args, "skill_action", "") or "list"
    example = _example_dir()

    if action == "list":
        index = os.path.join(example, "SKILLS.md")
        skills = []
        try:
            skills = sorted(entry for entry in os.listdir(example)
                            if os.path.isdir(os.path.join(example, entry))
                            and not entry.startswith(("_", ".")))
        except OSError:
            pass
        if getattr(args, "json", False):
            emit_json({"ok": True, "dir": example, "index": index,
                       "skills": skills,
                       "effort": _read_json(effort_path(), {})})
            return EXIT_OK
        sys.stdout.write(f"技能库：{example}\n")
        if skills:
            for entry in skills:
                sys.stdout.write(f"  {entry}\n")
        else:
            sys.stdout.write("  （还没有技能；用 wl skill new <名称> 建一个）\n")
        return EXIT_OK

    if action == "nudge":
        state = _read_json(effort_path(), {})
        hard = {key: value for key, value in state.items()
                if isinstance(value, dict)
                and (int(value.get("failures") or 0) >= EFFORT_FAILURES
                     or float(value.get("elapsed") or 0) >= EFFORT_SECONDS)
                and not _skill_exists(example, key)}
        if getattr(args, "json", False):
            emit_json({"ok": True, "candidates": hard, "dir": example})
            return EXIT_OK
        if not hard:
            sys.stdout.write("没有需要沉淀的疑难任务。\n")
            return EXIT_OK
        sys.stdout.write("这些任务花了不少时间/反复失败，值得写成技能：\n")
        for key, value in hard.items():
            sys.stdout.write(f"  {key:<40} {value.get('runs', 1)} 次，"
                             f"{float(value.get('elapsed') or 0):.0f}s\n")
            sys.stdout.write(f"      wl skill new {_suggest_skill_name(key)}\n")
        return EXIT_OK

    if action != "new":
        sys.stderr.write(f"wl: skill: unknown action {action!r}\n")
        return EXIT_USAGE

    name = _suggest_skill_name(getattr(args, "name", "") or "")
    if not name or name == "new-skill":
        sys.stderr.write("wl: skill new needs a name, e.g. wl skill new omnicom-serial\n")
        return EXIT_USAGE
    target = os.path.join(example, name)
    if os.path.isdir(target) and not getattr(args, "force", False):
        sys.stderr.write(f"wl: 技能 {target} 已存在（加 --force 覆盖 README.md）\n")
        return EXIT_USAGE
    summary = (getattr(args, "summary", "") or "").strip()
    command = (getattr(args, "command", "") or "").strip()
    readme = os.path.join(target, "README.md")
    if not (os.path.isfile(readme) and not getattr(args, "force", False)):
        try:
            os.makedirs(target, exist_ok=True)
            with open(readme, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(_skill_readme(name, summary, command))
        except OSError as exc:
            sys.stderr.write(f"wl: 无法写入 {readme}：{exc}\n")
            return EXIT_TRANSPORT
    added = _register_skill(example, name, summary or "……")
    if getattr(args, "json", False):
        emit_json({"ok": True, "skill": name, "path": readme,
                   "registered": added})
        return EXIT_OK
    sys.stdout.write(f"已创建技能骨架：{readme}\n")
    sys.stdout.write(f"  {'已登记到' if added else '已在'} SKILLS.md 的清单\n")
    sys.stdout.write("  下一步：用实际跑通的那条命令和踩过的坑，替换文件里的 ……\n")
    return EXIT_OK


def _skill_exists(example: str, signature: str) -> bool:
    slug = _suggest_skill_name(signature)
    return os.path.isdir(os.path.join(example, slug))


def _register_skill(example: str, name: str, summary: str) -> bool:
    """Add a row for ``name`` to SKILLS.md unless it is already listed."""
    index = os.path.join(example, "SKILLS.md")
    try:
        with open(index, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return False
    if f"| `{name}` |" in text or f"| {name} |" in text:
        return False
    row = f"| `{name}` | {summary} | 处理 {name} 相关任务时 |\n"
    if not text.endswith("\n"):
        text += "\n"
    try:
        with open(index, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text + row)
    except OSError:
        return False
    return True


def client_version() -> str:
    """The delivery version this client was shipped with.

    Read from VERSION next to the script so `wl version` reports the product
    version on a machine whose Windows side is unreachable, and it never
    disagrees with what the installer uploaded.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "VERSION")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            value = fh.read().strip()
        return value or "unknown"
    except OSError:
        return "unknown"


def cmd_version(args) -> int:
    """Prints the client version, and the agent's when the bridge answers."""
    version = client_version()
    try:
        ping = api("/ping", timeout=max(CONNECT_TIMEOUT, 3.0))
        agent = {"ok": bool(ping.get("ok")), "reachable": True,
                 "version": ping.get("version"), "host": ping.get("host"),
                 "python": ping.get("python")}
    except TransportError as exc:
        agent = {"ok": False, "reachable": False, "detail": str(exc)}
    if args.json:
        emit_json({"client": {"version": version, "python": sys.version.split()[0]},
                   "agent": agent})
        return EXIT_OK
    sys.stdout.write("wl (client) : %s  python %s\n"
                     % (version, sys.version.split()[0]))
    if agent.get("reachable"):
        same = agent.get("version") == version
        sys.stdout.write("agent       : %s  (%s)  host %s  python %s\n"
                         % (agent.get("version"), "same" if same else "different",
                            agent.get("host"), agent.get("python")))
        if not same:
            sys.stderr.write("wl: client and agent versions differ; run the "
                             "installer (or extract the full archive) on both sides\n")
    else:
        sys.stdout.write("agent       : unreachable (%s)\n"
                         % (agent.get("detail") or "no answer"))
    return EXIT_OK


def cmd_doctor(args) -> int:
    try:
        data = api("/doctor", timeout=max(CONNECT_TIMEOUT * 4, 60.0))
    except TransportError as exc:
        if args.json:
            emit_json({"transport_ok": False, "error_code": exc.code,
                       "detail": str(exc)})
        else:
            sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT
    if args.json:
        emit_json({"transport_ok": True, "client": client_info(), "agent": data})
        return EXIT_OK
    rt = data.get("runtime", {})
    shell = data.get("shells", {})
    paths = data.get("paths", {})
    timeouts = data.get("timeouts", {})
    jobs_info = data.get("jobs", {})
    sys.stdout.write("bridge     : OK  agent %s on %s\n"
                     % (rt.get("agent_version"), rt.get("host")))
    sys.stdout.write("windows    : %s\\%s  python %s  admin=%s\n"
                     % (rt.get("host"), rt.get("user"), rt.get("python"), rt.get("admin")))
    for name in ("powershell", "pwsh", "cmd"):
        entry = shell.get(name) or {}
        sys.stdout.write("%-10s: %s %s\n"
                         % (name, "yes" if entry.get("available") else "no",
                            entry.get("version") or entry.get("path") or ""))
    sys.stdout.write("bridge dir : %s\n" % paths.get("bridge_root_for_fs"))
    sys.stdout.write("allowed fs : %s\n" % ", ".join(paths.get("fs_allowed_roots") or []))
    sys.stdout.write("jobs       : %s total, %s active, dir %s\n"
                     % (jobs_info.get("total"), jobs_info.get("active"),
                        paths.get("jobs")))
    sys.stdout.write("timeouts   : job default %ss, sync wait %ss, capture cap %s bytes\n"
                     % (timeouts.get("run_default_s"), timeouts.get("sync_wait_ceiling_s"),
                        timeouts.get("capture_cap_bytes")))
    sys.stdout.write("client     : port %d, connect %.0fs, wait margin %.0fs\n"
                     % (PORT, CONNECT_TIMEOUT, WAIT_MARGIN))
    return EXIT_OK


def client_info() -> dict:
    return {"python": sys.version.split()[0], "port": PORT,
            "connect_timeout_s": CONNECT_TIMEOUT, "wait_margin_s": WAIT_MARGIN,
            "has_credentials": bool(TOKEN)}


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wl_job", add_help=True)
    sub = parser.add_subparsers(dest="action")

    common_json = dict(dest="json", action="store_true", help="machine readable output")

    run = sub.add_parser("run", help="start a job and wait for it")
    run.add_argument("--shell", default="auto", choices=["auto", "powershell", "pwsh", "cmd", "none"])
    run.add_argument("--timeout", type=float, default=120.0, help="execution timeout on Windows (s)")
    run.add_argument("--wait", type=float, default=0.0, help="client wait (s); default timeout+margin")
    run.add_argument("--no-wait", action="store_true", help="start only, print the job id")
    run.add_argument("--output", default="text", choices=["text", "json", "summary"])
    run.add_argument("--request-id", default="", help="retry-safe id; repeats return the same job")
    run.add_argument("--resource", default="", help="serialise on a resource key, e.g. serial:COM139")
    run.add_argument("--cwd", default="")
    run.add_argument("--env", action="append", default=[], metavar="K=V")
    run.add_argument("--stdin-text", default=None)
    run.add_argument("--exe", default="", help="run this program with argv after --")
    run.add_argument("--json", action="store_true", help="print the raw JSON result")
    run.add_argument("command", nargs=argparse.REMAINDER)

    status = sub.add_parser("status")
    status.add_argument("job_id")
    status.add_argument("--wait", type=float, default=0.0)
    status.add_argument("--json", action="store_true")

    logs = sub.add_parser("logs")
    logs.add_argument("job_id")
    logs.add_argument("--since", type=int, default=0, help="byte cursor from a previous call")
    logs.add_argument("--stream", default="stdout", choices=["stdout", "stderr"])
    logs.add_argument("--max-bytes", type=int, default=65536)
    logs.add_argument("--follow", action="store_true")
    logs.add_argument("--max-polls", type=int, default=600)
    logs.add_argument("--json", action="store_true")

    result = sub.add_parser("result")
    result.add_argument("job_id")
    result.add_argument("--output", default="text", choices=["text", "json", "summary"])
    result.add_argument("--json", action="store_true")

    cancel = sub.add_parser("cancel")
    cancel.add_argument("job_id")
    cancel.add_argument("--note", default="")
    cancel.add_argument("--json", action="store_true")

    listing = sub.add_parser("list")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--request-id", default="")
    listing.add_argument("--json", action="store_true")

    doc = sub.add_parser("doctor")
    doc.add_argument("--json", action="store_true")

    ver = sub.add_parser("version")
    ver.add_argument("--json", action="store_true")

    skill = sub.add_parser(
        "skill", help="record a hard-won procedure as a reusable skill")
    skill_sub = skill.add_subparsers(dest="skill_action")
    skill_new = skill_sub.add_parser("new", help="create a skill skeleton + list it")
    skill_new.add_argument("name", help="kebab-case folder name, e.g. omnicom-serial")
    skill_new.add_argument("--summary", default="", help="one line: what it solves")
    skill_new.add_argument("--command", default="",
                           help='the command that worked, quoted as one word: '
                                '--command \'wl run --shell cmd "echo hi"\'')
    skill_new.add_argument("--force", action="store_true", help="overwrite README.md")
    skill_new.add_argument("--json", action="store_true")
    skill_list = skill_sub.add_parser("list", help="what is already recorded")
    skill_list.add_argument("--json", action="store_true")
    skill_nudge = skill_sub.add_parser(
        "nudge", help="tasks that took long or kept failing and are not recorded yet")
    skill_nudge.add_argument("--json", action="store_true")
    skill.set_defaults(func=cmd_skill, skill_action="list")

    batch = sub.add_parser("batch")
    batch.add_argument("--file", default="", help="plan JSON path; default reads stdin")
    batch.add_argument("--request-id", default="", help="prefix used for per-step dedupe")
    batch.add_argument("--timeout", type=float, default=120.0)
    batch.add_argument("--wait", type=float, default=0.0)
    batch.add_argument("--json", action="store_true")

    return parser


def main(argv: list) -> int:
    # `wl run --shell cmd "echo hi"`: argparse would treat --shell as the
    # program's own flag unless we split our options from the command line.
    if argv and argv[0] == "run":
        argv = _split_run(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "action", None):
        parser.print_help()
        return EXIT_USAGE

    handlers = {
        "run": cmd_run,
        "status": cmd_status,
        "logs": cmd_logs,
        "result": cmd_result,
        "cancel": cmd_cancel,
        "list": cmd_list,
        "doctor": cmd_doctor,
        "version": cmd_version,
        "batch": cmd_batch,
        "skill": cmd_skill,
    }
    handler = handlers[args.action]
    try:
        return handler(args)
    except TransportError as exc:
        sys.stderr.write("wl: %s\n" % exc)
        return EXIT_TRANSPORT


RUN_OPTS_WITH_VALUE = {"--shell", "--timeout", "--wait", "--output", "--request-id",
                       "--resource", "--cwd", "--env", "--stdin-text", "--exe"}


def _split_run(items: list) -> list:
    """Collects our flags first, then a literal `--` separator, then the command."""
    ours = []
    command = []
    index = 0
    while index < len(items):
        item = items[index]
        if item == "--":
            command = items[index + 1:]
            break
        if not command:
            if item in RUN_OPTS_WITH_VALUE:
                ours.append(item)
                if index + 1 < len(items):
                    ours.append(items[index + 1])
                    index += 2
                    continue
                index += 1
                continue
            if item in ("--no-wait", "--json"):
                ours.append(item)
                index += 1
                continue
        command.append(item)
        index += 1
    # A shell flag with a string command is the legacy `wl run --shell cmd "..."`.
    if command and command[0] == "--":
        command = command[1:]
    return ["run"] + ours + (["--"] + command if command else [])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
