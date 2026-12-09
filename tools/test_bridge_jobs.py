"""Offline regressions for bridge execution, output and client semantics."""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = load_module("bridge_client", ROOT / "linux" / "wl_job.py")
jobs = load_module("bridge_jobs", ROOT / "win" / "winbridge_jobs.py")


class OutputTests(unittest.TestCase):
    def test_summary_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            for size in (0, 3, 4, 5, 7, 8, 9, 20):
                with self.subTest(size=size):
                    raw = b"x" * size
                    path.write_bytes(raw)
                    result = jobs._summarize(str(path), 4, 4)
                    if size <= 8:
                        self.assertEqual(result["text"], raw.decode())
                        self.assertEqual(result["omitted_bytes"], 0)
                    else:
                        self.assertEqual(result["omitted_bytes"], size - 8)

    def test_capture_cap_is_enforced_after_subsequent_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            capture = jobs._Capture(str(path), limit=4)
            try:
                capture.fh.write(b"abcdefgh")
                capture.enforce_cap()
                capture.fh.write(b"ijklmnop")
            finally:
                capture.close()
            self.assertEqual(path.stat().st_size, 4)
            self.assertTrue(capture.truncated)

    def test_capture_cap_leaves_no_nul_padding(self):
        """Repeated cap enforcement must not create a sparse NUL-filled gap."""
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            capture = jobs._Capture(str(path), limit=4)
            try:
                for chunk in (b"abcdefgh", b"ijkl", b"mnopqrst"):
                    capture.fh.write(chunk)
                    capture.enforce_cap()
            finally:
                capture.close()
            raw = path.read_bytes()
            self.assertEqual(raw, b"abcd")
            self.assertNotIn(b"\x00", raw)

    def test_read_log_reports_cursor_reset(self):
        manager = object.__new__(jobs.JobManager)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            path.write_bytes(b"short\n")
            with mock.patch.object(manager, "job_dir", return_value=directory), \
                    mock.patch.object(manager, "_stdout_path", return_value=str(path)):
                info = manager.read_log("j-test", "stdout", since=9999, max_bytes=64)
            self.assertTrue(info["reset"])
            self.assertEqual(info["from"], 0)
            self.assertEqual(info["text"], "short\n")

    def test_read_log_reports_no_reset_below_total(self):
        manager = object.__new__(jobs.JobManager)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            path.write_bytes(b"abcdef\n")
            with mock.patch.object(manager, "job_dir", return_value=directory), \
                    mock.patch.object(manager, "_stdout_path", return_value=str(path)):
                info = manager.read_log("j-test", "stdout", since=3, max_bytes=64)
            self.assertFalse(info["reset"])
            self.assertEqual(info["text"], "def\n")

    def test_result_distinguishes_capture_loss_from_summary(self):
        manager = object.__new__(jobs.JobManager)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "stdout.log"
            path.write_bytes(b"small\n")
            with mock.patch.object(manager, "status", return_value={
                "state": "SUCCEEDED", "stdout_truncated": True,
            }), mock.patch.object(manager, "_stdout_path", return_value=str(path)), \
                    mock.patch.object(manager, "_stderr_path", return_value=str(path)):
                result = manager.read_result("j-test")
            self.assertTrue(result["stdout"]["capture_truncated"])
            self.assertTrue(result["stdout"]["truncated"])
            self.assertEqual(result["stdout"]["omitted_bytes"], 0)

    def test_text_warns_about_truncation_without_polluting_stdout(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            client.render_result({
                "job_id": "j-test",
                "stdout": {"text": "data\n", "capture_truncated": True,
                           "truncated": True, "path": "stdout.log"},
            }, "text")
        self.assertEqual(out.getvalue(), "data\n")
        self.assertIn("truncated", err.getvalue())


class ClientTests(unittest.TestCase):
    def setUp(self):
        # The client keeps one keep-alive socket per process. Between tests that
        # socket would be a fake from the previous test, so drop it first.
        client._drop_connection()

    def tearDown(self):
        client._drop_connection()

    def run_client(self, argv, responder):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "api", side_effect=responder), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = client.main(argv)
        return rc, out.getvalue(), err.getvalue()

    @staticmethod
    def fake_agent(payload, status=200):
        """A stand-in raw socket returning one canned HTTP/1.1 response.

        The client speaks HTTP over a bare socket (importing http.client cost
        ~48 ms of a ~60 ms startup), so the transport is stubbed there.
        """
        body = json.dumps(payload).encode("utf-8")
        head = ("HTTP/1.1 %d X\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: %d\r\n"
                "\r\n" % (status, len(body))).encode("latin-1")
        raw = head + body

        class _FakeSock:
            """Enough of a socket for the client's raw HTTP transport."""

            def makefile(self, mode="rb"):
                # A fresh stream per connection: the client keeps its socket and
                # drops it after each response, and a shared stream would be
                # empty on the second request.
                return io.BytesIO(raw)

            def sendall(self, data):
                return None

            def settimeout(self, value):
                return None

            def setsockopt(self, *args):
                return None

            def recv(self, *args, **kwargs):
                raise BlockingIOError("no pending data")

            def close(self):
                return None

        return _FakeSock()

    def test_structured_none_preserves_arguments(self):
        command = [r"C:\Program Files\tool.exe", 'a "quoted" b', "&|<>^%", ""]
        payloads = []

        def responder(path, payload, **kwargs):
            payloads.append(payload)
            return {"job_id": "j-test", "state": "SUCCEEDED", "completed": True}

        rc, _, _ = self.run_client(["run", "--shell", "none", "--"] + command, responder)
        self.assertEqual(rc, 0)
        self.assertEqual(payloads[0]["cmd"], command)
        with tempfile.TemporaryDirectory() as directory:
            argv, _, _ = jobs.build_argv(payloads[0], directory)
        self.assertEqual(argv, command)

    def test_explicit_exe_preserves_arguments(self):
        payloads = []

        def responder(path, payload, **kwargs):
            payloads.append(payload)
            return {"job_id": "j-test"}

        rc, _, _ = self.run_client(
            ["run", "--no-wait", "--exe", "tool.exe", "--", "", "&", 'a"b'], responder)
        self.assertEqual(rc, 0)
        self.assertEqual(payloads[0]["argv"], ["", "&", 'a"b'])

    def test_shell_script_stays_literal(self):
        payloads = []

        def responder(path, payload, **kwargs):
            payloads.append(payload)
            return {"job_id": "j-test"}

        script = 'echo "a & b"'
        self.run_client(["run", "--no-wait", "--shell", "cmd", script], responder)
        self.assertEqual(payloads[0]["cmd"], script)

    def test_legacy_none_command_line_is_not_parsed_as_posix(self):
        script = r'"C:\Program Files\tool.exe" "space value"'
        with tempfile.TemporaryDirectory() as directory:
            argv, _, shell = jobs.build_argv({"shell": "none", "cmd": script}, directory)
        self.assertEqual(argv, script)
        self.assertEqual(shell, "none")

    def test_result_exit_codes(self):
        for state, code in (("SUCCEEDED", 0), ("FAILED", 7), ("SPAWN_ERROR", 126),
                            ("CANCELLED", 130), ("RUNNING", 124)):
            with self.subTest(state=state):
                rc, _, _ = self.run_client(["result", "j-test", "--json"],
                                          lambda *a, **k: {"state": state, "exit_code": 7})
                self.assertEqual(rc, code)

    def test_client_wait_includes_start_request(self):
        clock = [10.0]
        deadlines = []

        def responder(path, payload, **kwargs):
            clock[0] += 3.0
            return {"job_id": "j-test", "state": "RUNNING"}

        def stream_job(job_id, deadline, mode):
            deadlines.append(deadline)
            return {"state": "RUNNING"}

        with mock.patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(client, "stream_job", side_effect=stream_job):
            rc, _, _ = self.run_client(["run", "--wait", "3", "sleep"], responder)
        self.assertEqual(rc, 124)
        self.assertEqual(deadlines, [13.0])

    def test_json_mode_waits_without_streaming(self):
        """json/summary need the final record, so they must not stream text."""
        used = []

        with mock.patch.object(client, "stream_job",
                               side_effect=lambda *a: used.append("stream")), \
                mock.patch.object(client, "wait_for",
                                  side_effect=lambda *a: used.append("wait") or
                                  {"state": "RUNNING"}):
            rc, _, _ = self.run_client(
                ["run", "--json", "echo"],
                lambda *a, **k: {"job_id": "j-test", "state": "RUNNING"})
        self.assertEqual(rc, 124)
        self.assertEqual(used, ["wait"])

    def test_poll_request_respects_remaining_budget(self):
        with mock.patch.object(client.time, "monotonic", side_effect=[10.0, 11.0]), \
                mock.patch.object(client, "api", return_value={"state": "RUNNING"}) as api:
            client.wait_for("j-test", 10.1)
        self.assertLessEqual(api.call_args.kwargs["timeout"], 0.11)

    def test_no_wait_requires_job_id(self):
        rc, _, err = self.run_client(["run", "--no-wait", "echo"], lambda *a, **k: {})
        self.assertEqual(rc, 125)
        self.assertIn("job_id", err)

    def test_result_fetch_failure_stays_json(self):
        count = [0]

        def responder(path, payload, **kwargs):
            count[0] += 1
            if count[0] == 1:
                return {"job_id": "j-test"}
            raise client.TransportError("connection lost")

        with mock.patch.object(client, "wait_for", return_value={"state": "SUCCEEDED"}), \
                mock.patch.object(client, "stream_job",
                                  return_value={"state": "SUCCEEDED"}), \
                mock.patch.object(client, "render_tail"):
            rc, out, _ = self.run_client(["run", "--json", "echo"], responder)
        self.assertEqual(rc, 125)
        self.assertEqual(json.loads(out)["job_id"], "j-test")

    def test_output_json_reports_transport_failure_as_json(self):
        rc, out, _ = self.run_client(
            ["run", "--output", "json", "echo"],
            mock.Mock(side_effect=client.TransportError("disconnected")))
        self.assertEqual(rc, 125)
        self.assertFalse(json.loads(out)["transport_ok"])

    def test_batch_keeps_job_id_after_disconnect(self):
        plan = {"steps": [{"cmd": "echo test"}]}
        with mock.patch.object(client.sys, "stdin", io.StringIO(json.dumps(plan))), \
                mock.patch.object(client, "wait_for",
                                  side_effect=client.TransportError("disconnected")):
            rc, out, _ = self.run_client(["batch"], lambda *a, **k: {"job_id": "j-test"})
        self.assertEqual(rc, 125)
        self.assertEqual(json.loads(out)["steps"][0]["job_id"], "j-test")

    def test_batch_wait_includes_start_request(self):
        clock = [10.0]
        plan = {"steps": [{"cmd": "echo test"}]}
        deadlines = []

        def responder(*args, **kwargs):
            clock[0] += 3
            return {"job_id": "j-test"}

        def wait_for(job_id, deadline):
            deadlines.append(deadline)
            return {"state": "RUNNING"}

        with mock.patch.object(client.sys, "stdin", io.StringIO(json.dumps(plan))), \
                mock.patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(client, "wait_for", side_effect=wait_for):
            rc, _, _ = self.run_client(["batch", "--wait", "3"], responder)
        self.assertEqual(rc, 124)
        self.assertEqual(deadlines, [13.0])

    def test_status_wait_reports_expired_budget_as_124(self):
        rc, _, err = self.run_client(
            ["status", "j-test", "--wait", "1"],
            lambda *a, **k: {"job_id": "j-test", "state": "RUNNING"})
        self.assertEqual(rc, 124)
        self.assertIn("unknown", err)

    def test_status_without_wait_stays_zero_while_running(self):
        rc, out, _ = self.run_client(
            ["status", "j-test"], lambda *a, **k: {"job_id": "j-test", "state": "RUNNING"})
        self.assertEqual(rc, 0)
        self.assertIn("RUNNING", out)

    def test_api_rejects_error_envelopes(self):
        for data in ({"error": "serial unavailable"}, {"ok": False}, [], None):
            with self.subTest(data=data):
                with mock.patch.object(client, "TOKEN", "test-token"), \
                        mock.patch.object(client.socket, "create_connection",
                                          return_value=self.fake_agent(data)):
                    with self.assertRaises(client.TransportError):
                        client.api("/job/start", {})

    def test_api_reports_http_error_status(self):
        with mock.patch.object(client, "TOKEN", "test-token"), \
                mock.patch.object(client.socket, "create_connection",
                                  return_value=self.fake_agent(
                                      {"detail": "token mismatch"}, status=401)):
            with self.assertRaises(client.TransportError) as caught:
                client.api("/job/start", {})
        self.assertIn("token mismatch", str(caught.exception))

    def test_api_does_not_interpret_vendor_stdout_as_bridge_error(self):
        data = {"state": "SUCCEEDED", "stdout": {"text": '{"ok": false, "error": "device"}'}}
        with mock.patch.object(client, "TOKEN", "test-token"), \
                mock.patch.object(client.socket, "create_connection",
                                  return_value=self.fake_agent(data)):
            self.assertEqual(client.api("/job/result", {}), data)


class LegacyAgentTests(unittest.TestCase):
    """A 1.4.0 Windows agent has no follow/cursors protocol.

    Its `job_logs` handler ignores ``follow`` and returns a plain ``read_log``
    document for one stream, so there is no ``state``/``terminal`` in the reply.
    The 1.4.1 client used to treat that as "still running" and sat on its own
    deadline: a 2 s job looked like a 60-150 s hang even though the job had
    finished. These regressions pin the fallback that drains each stream by
    cursor and polls the real status.
    """

    def setUp(self):
        client._drop_connection()

    def tearDown(self):
        client._drop_connection()

    def test_legacy_reply_is_detected(self):
        legacy = {"job_id": "j1", "stream": "stdout", "from": 0, "next": 5,
                  "reset": False, "bytes_total": 5, "eof": True, "text": "done\n"}
        self.assertTrue(client._looks_like_legacy_logs(legacy))
        modern = {"job_id": "j1", "state": "SUCCEEDED", "terminal": True,
                  "stdout": {"text": "done\n", "next": 5},
                  "stderr": {"text": "", "next": 0}}
        self.assertFalse(client._looks_like_legacy_logs(modern))

    def test_legacy_consume_wraps_a_single_stream(self):
        seen = []
        cursors = {"stdout": 0, "stderr": 0}
        client._legacy_consume(
            {"stream": "stdout", "next": 6, "reset": False, "text": "hello\n"},
            cursors, seen.append)
        self.assertEqual(seen, [{"stdout": {"text": "hello\n", "next": 6,
                                            "reset": False}}])
        self.assertEqual(cursors["stdout"], 6)

    def test_legacy_tick_drains_and_reports_terminal(self):
        """One tick must drain both streams AND see a finished job at once."""
        cursors = {"stdout": 0, "stderr": 0}
        printed = []

        def responder(path, payload, **kwargs):
            if path == "/job/logs":
                stream = payload["stream"]
                if stream == "stdout":
                    return {"stream": "stdout", "next": 5,
                            "text": "done\n", "reset": False}
                return {"stream": "stderr", "next": 0, "text": "", "reset": False}
            return {"job_id": "j1", "state": "SUCCEEDED", "exit_code": 0}

        with mock.patch.object(client, "api", side_effect=responder):
            info = client._legacy_tick("j1", cursors, printed.append,
                                       client.time.monotonic() + 5)
        self.assertEqual(info["state"], "SUCCEEDED")
        self.assertEqual(cursors["stdout"], 5)
        self.assertEqual(len(printed), 2)   # one emit per drained stream

    def test_stream_job_falls_back_instead_of_waiting_for_the_deadline(self):
        """The regression: a finished job must be returned on the first tick.

        Before the fix the follow loop never saw ``terminal``, so it returned
        only when the deadline expired. Here the whole job is finished from the
        very first reply, and the elapsed time must stay tiny.
        """
        def responder(path, payload, **kwargs):
            if path == "/job/logs":
                # Old agent: ignores follow/cursors, answers one stream only.
                stream = payload.get("stream") or "stdout"
                if stream == "stdout":
                    return {"stream": "stdout", "next": 3, "text": "ok\n",
                            "reset": False}
                return {"stream": "stderr", "next": 0, "text": "", "reset": False}
            return {"job_id": "j1", "state": "SUCCEEDED", "exit_code": 0}

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "api", side_effect=responder), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            began = time.monotonic()
            info = client.stream_job("j1", began + 60.0, "text")
            elapsed = time.monotonic() - began
        self.assertEqual(info["state"], "SUCCEEDED")
        self.assertLess(elapsed, 5.0)      # pre-fix this was the full deadline
        self.assertIn("ok", out.getvalue())
        self.assertIn("falling back", err.getvalue())


class SkillMemoryTests(unittest.TestCase):
    """The CLI must make "write down what was hard" a one-command action.

    Telling an agent in a doc to remember this was ignored in practice: only the
    agent knows a task needed six attempts, and under pressure the write-up is
    the first thing dropped.  These regressions pin the two halves that fix it -
    a frictionless ``wl skill new`` and an effort tracker that notices the
    shape of a struggle and says so once (R-300).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.example = self.root / "example"
        (self.example / "_template").mkdir(parents=True)
        (self.example / "SKILLS.md").write_text(
            "# skills\n\n| skill | role | when |\n| --- | --- | --- |\n",
            encoding="utf-8")
        self._patch = mock.patch.dict(os.environ,
                                      {"WL_STATE_DIR": str(self.root / "state")})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "_example_dir", return_value=str(self.example)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = client.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_new_writes_the_six_section_skeleton(self):
        rc, out, _ = self.run_main(
            ["skill", "new", "omnicom-serial", "--summary", "串口怎么用",
             "--command", 'wl run --shell cmd "echo hi"'])
        self.assertEqual(rc, 0, out)
        text = (self.example / "omnicom-serial" / "README.md").read_text(encoding="utf-8")
        for section in ("用途", "前置条件", "用法", "判定标准", "已知坑", "验证"):
            self.assertIn("## " + section, text)
        self.assertIn('wl run --shell cmd "echo hi"', text)

    def test_new_registers_the_skill_once(self):
        self.run_main(["skill", "new", "omnicom-serial", "--summary", "串口"])
        index = (self.example / "SKILLS.md").read_text(encoding="utf-8")
        self.assertIn("`omnicom-serial`", index)
        self.run_main(["skill", "new", "omnicom-serial", "--summary", "串口"])
        index2 = (self.example / "SKILLS.md").read_text(encoding="utf-8")
        self.assertEqual(index.count("`omnicom-serial`"),
                         index2.count("`omnicom-serial`"),
                         "a second run must not duplicate the row")

    def test_repeated_failures_trigger_one_nudge(self):
        for _ in range(3):
            client.track_effort({"state": "FAILED"}, "bk_loader -p COM3", 2.0)
        state = client._read_json(client.effort_path(), {})
        entry = state["bk_loader -p"]
        self.assertEqual(entry["failures"], 3)
        self.assertGreater(entry["told"], 0, "the agent must be told once")

    def test_a_single_fast_success_stays_quiet(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            client.track_effort({"state": "SUCCEEDED"}, "echo hi", 0.4)
        self.assertNotIn("[skill]", err.getvalue())

    def test_a_long_successful_task_is_still_worth_recording(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            client.track_effort({"state": "SUCCEEDED"}, "bk_loader -p COM3",
                                client.EFFORT_SECONDS + 1)
        self.assertIn("[skill]", err.getvalue())
        self.assertIn("wl skill new", err.getvalue())

    def test_nudge_lists_only_unrecorded_struggles(self):
        for _ in range(3):
            client.track_effort({"state": "FAILED"}, "bk_loader -p COM3", 2.0)
        # Record it through the same helper the other tests use, so this test
        # writes into its own temporary example/ and not the repository's.
        self.run_main(["skill", "new", "bk-loader-p"])
        rc, out, _ = self.run_main(["skill", "nudge"])
        self.assertEqual(rc, 0)
        self.assertNotIn("bk_loader", out,
                         "a recorded skill must stop being suggested")

    def test_a_command_that_finishes_in_the_start_window_is_recorded(self):
        """The regression: short commands take the ``completed`` shortcut.

        That branch returned before the tracker ran, so a command that failed
        instantly - the most common kind of retry loop - was never noticed.
        """
        def responder(path, payload, **kwargs):
            return {"job_id": "j1", "completed": True, "state": "FAILED",
                    "exit_code": 7, "request_id": payload.get("request_id")}

        with mock.patch.object(client, "api", side_effect=responder), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            client.main(["run", "--shell", "cmd", "exit /b 7"])
        state = client._read_json(client.effort_path(), {})
        self.assertTrue(state, "the fast-failure path must still be tracked")
        entry = next(iter(state.values()))
        self.assertEqual(entry["failures"], 1)


class ClockTests(unittest.TestCase):
    """Deadlines must survive a wall-clock jump; only timestamps may use it."""

    def test_module_deadlines_never_use_wall_clock(self):
        source = (ROOT / "win" / "winbridge_jobs.py").read_text(encoding="utf-8")
        offenders = [line.strip() for line in source.splitlines()
                     if "time.time()" in line and not line.strip().startswith("#")]
        self.assertEqual(offenders, [])

    def test_status_wait_survives_a_clock_jump(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = jobs.JobManager(directory)
            try:
                job_id = "j20000101_000000aaaaaaaa"
                os.makedirs(manager.job_dir(job_id), exist_ok=True)
                manager._meta[job_id] = {"job_id": job_id, "state": "RUNNING",
                                         "last_activity": "2024-01-01T00:00:00"}
                # A wall clock that keeps jumping forward, like an NTP correction
                # storm. Deadlines must not observe it: the pre-fix code compared
                # against time.time(), so the budget looked expired and the 0.3 s
                # long-poll returned after 0.0 s.
                jumps = {"n": 0}

                def jumping_clock():
                    jumps["n"] += 1
                    return time.perf_counter() + 3600.0 * jumps["n"]

                with mock.patch.object(jobs.time, "time", side_effect=jumping_clock):
                    began = time.monotonic()
                    info = manager.status(job_id, wait=0.3)
                    elapsed = time.monotonic() - began
                self.assertEqual(info["state"], "RUNNING")
                self.assertGreaterEqual(elapsed, 0.2)
                self.assertLess(elapsed, 2.0)
            finally:
                manager.close()


@unittest.skipUnless(os.name == "nt", "Windows CreateProcess integration")
class WindowsExecutionTests(unittest.TestCase):
    def test_real_process_round_trip_and_capture_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = jobs.JobManager(directory)
            try:
                literals = ["space value", 'a"b', "&|<>^%", "", "C:\\"]
                code = "import json,sys; print(json.dumps(sys.argv[1:])); sys.exit(7)"
                for payload in (
                    {"exe": sys.executable, "argv": ["-c", code] + literals},
                    {"cmd": [sys.executable, "-c", code] + literals, "shell": "none"},
                    {"cmd": jobs.subprocess.list2cmdline(
                        [sys.executable, "-c", code] + literals), "shell": "none"},
                ):
                    info = manager.start(dict(payload, timeout=5))
                    job_id = info["job_id"]
                    final = manager.wait_terminal(job_id, 10)
                    self.assertEqual(final["state"], "FAILED")
                    result = manager.read_result(job_id)
                    self.assertEqual(json.loads(result["stdout"]["text"]), literals)
                    self.assertEqual(client.exit_code_for(result), 7)

                capture_class = jobs._Capture
                with mock.patch.object(jobs, "_Capture",
                                       side_effect=lambda path: capture_class(path, limit=64)):
                    info = manager.start({"exe": sys.executable,
                                          "argv": ["-c", "print('x' * 256)"], "timeout": 5})
                    job_id = info["job_id"]
                    final = manager.wait_terminal(job_id, 10)
                    self.assertEqual(final["state"], "SUCCEEDED")
                    result = manager.read_result(job_id)
                    self.assertEqual(result["stdout"]["bytes"], 64)
                    self.assertTrue(result["stdout"]["capture_truncated"])
                    self.assertEqual(result["stdout"]["omitted_bytes"], 0)
                    # The terminal record is published outside the manager lock,
                    # so the file can trail the in-memory state by a moment.
                    # Durability is still guaranteed: give it a bounded grace
                    # period rather than reading the file mid-write.
                    on_disk = {}
                    deadline_disk = time.monotonic() + 5
                    while time.monotonic() < deadline_disk:
                        try:
                            with open(manager._meta_path(job_id),
                                      encoding="utf-8") as fh:
                                on_disk = json.load(fh)
                            break
                        except (OSError, ValueError):
                            time.sleep(0.02)
                    self.assertTrue(on_disk.get("stdout_truncated"), on_disk)
            finally:
                # Terminal metadata is published just before worker handles close.
                deadline = time.monotonic() + 5
                while manager._stop_flags and time.monotonic() < deadline:
                    time.sleep(0.01)
                manager.close()


class WarmShellRaceTests(unittest.TestCase):
    """A killed shell must not make its reader thread explode.

    `kill()` swaps `self.proc` for None while a reader thread can still be
    running. Reading `self.proc.stdout` from that thread then raised
    "'NoneType' object has no attribute 'stdout'" - a traceback from a daemon
    thread after an ordinary timeout or cancel, which is what showed up in
    gui.log. The reader now pins the process locally and treats a torn-down
    pipe as end of output.
    """

    @staticmethod
    def _shell():
        shell = jobs._WarmShell.__new__(jobs._WarmShell)
        shell.kind = "cmd"
        shell.proc = None
        shell.lock = jobs.threading.Lock()
        shell.started_at = 0.0
        shell.commands = 0
        return shell

    def test_reader_survives_proc_dropped_mid_stream(self):
        """The exact shape of the reported crash.

        `kill()` sets `self.proc = None` and closes the pipe. A reader that is
        between two `read()` calls then had nothing to read from next: the old
        code re-read `self.proc.stdout` on every iteration and blew up. Here the
        pipe keeps yielding single bytes with no newline, and the process is
        dropped after the first byte - so the second iteration is the one that
        used to raise.
        """

        class EndlessPipe:
            def __init__(self, on_read):
                self.on_read = on_read

            def read(self, _n):
                self.on_read()
                return b"x"

        class FakeProc:
            def __init__(self, pipe):
                self.stdout = pipe
                self.stdin = io.BytesIO()

            def poll(self):
                return None

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        shell = self._shell()
        reads = {"n": 0}

        def drop_proc_after_first_read():
            reads["n"] += 1
            if reads["n"] == 1:
                # What kill() does: detach the process while the reader runs.
                shell.proc = None

        shell.proc = FakeProc(EndlessPipe(drop_proc_after_first_read))

        errors = []
        real_hook = jobs.threading.excepthook

        def hook(args):
            errors.append(args.exc_value)

        jobs.threading.excepthook = hook
        try:
            result = shell._run_locked("ver >nul", 0.3, None)
            # Let any daemon reader finish before checking the hook.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                alive = [t for t in jobs.threading.enumerate()
                         if t.name.startswith("warm-") and t.is_alive()]
                if not alive:
                    break
                time.sleep(0.01)
        finally:
            jobs.threading.excepthook = real_hook

        self.assertGreater(reads["n"], 1, "reader stopped before the risky read")
        self.assertEqual([str(e) for e in errors], [],
                         "reader thread raised instead of ending cleanly")
        self.assertTrue(result["timed_out"])

    def test_run_locked_reports_unavailable_when_spawn_yields_nothing(self):
        shell = self._shell()
        # A spawn that returns without setting a process (the interpreter
        # vanished between the probe and the Popen) must be reported as an
        # error, not crash on `None.stdout`.
        with mock.patch.object(jobs._WarmShell, "_spawn", lambda self: None):
            result = shell._run_locked("ver >nul", 0.1, None)
        self.assertEqual(result["error"], "warm shell unavailable")
        self.assertIsNone(result["code"])
        self.assertFalse(result["timed_out"])

    def test_kill_during_run_does_not_raise(self):
        class BlockingPipe:
            """Blocks in read() until the shell is killed, like a real pipe."""

            def __init__(self):
                self.release = jobs.threading.Event()

            def read(self, _n):
                self.release.wait(5)
                raise ValueError("read of closed file")

        class FakeProc:
            def __init__(self):
                self.stdout = BlockingPipe()
                self.stdin = io.BytesIO()

            def poll(self):
                return None

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        shell = self._shell()
        proc = FakeProc()
        shell.proc = proc

        errors = []
        real_hook = jobs.threading.excepthook

        def hook(args):
            errors.append(args.exc_value)

        jobs.threading.excepthook = hook
        try:
            started = jobs.threading.Event()
            real_reader_start = jobs.threading.Thread.start

            def start_and_release(thread):
                real_reader_start(thread)
                started.set()

            with mock.patch.object(jobs.threading.Thread, "start", start_and_release):
                result = shell._run_locked("ver >nul", 0.2, None)
            # Let the reader hit the closed pipe, then finish.
            proc.stdout.release.set()
            deadline = time.monotonic() + 5
            while jobs.threading.active_count() > 1 and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            jobs.threading.excepthook = real_hook

        self.assertEqual([str(e) for e in errors], [])
        self.assertTrue(result["timed_out"])


class WarmShellEligibilityTests(unittest.TestCase):
    """Which commands must NOT go through the resident shell.

    Regression for the reported scenario: from Linux an AI ran
    `wl run "ssh user@device"`. ssh reads stdin, and the warm shell uses stdin
    as its command channel, so ssh swallowed the *next* command and it ran on
    the remote device instead of locally. A separate check is needed because the
    decision has to be made from the command text, before anything is started.
    """

    @staticmethod
    def manager():
        manager = jobs.JobManager.__new__(jobs.JobManager)
        return manager

    def eligible(self, command, shell="cmd", **extra):
        payload = dict({"cmd": command}, **extra)
        return self.manager()._warm_eligible(shell, payload, [])

    def test_ssh_is_not_eligible(self):
        for command in (
            "ssh bob@10.0.0.1",
            "ssh.exe -i key host",
            r'"C:\Windows\System32\OpenSSH\ssh.exe" -i "k" host',
            'ssh -T host "run something"',
        ):
            with self.subTest(command=command):
                self.assertFalse(self.eligible(command),
                                 "ssh would steal the command channel")

    def test_other_stdin_readers_are_not_eligible(self):
        for command in (
            "plink -ssh host",
            "scp file host:/tmp",
            "sftp host",
            "set /p answer=prompt",
            "more bigfile.txt",
            "findstr pattern",
            "type file.txt | more",
            "anything < input.txt",
            "pause",
            "Read-Host -Prompt name",
        ):
            with self.subTest(command=command):
                self.assertFalse(self.eligible(command))

    def test_ordinary_commands_are_still_eligible(self):
        # The warm path is the whole point of the optimisation, so the guard
        # must not become "everything takes the slow path".
        for command in (
            "dir C:\\Users",
            "echo hello",
            "ipconfig /all",
            "Get-ChildItem -Force",
            "powershell -NoProfile -Command \"Get-Date\"",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.eligible(command),
                                "a plain command must keep the fast path")

    def test_stdin_payload_still_disables_the_warm_path(self):
        self.assertFalse(self.eligible("echo hi", stdin="data"))

    def test_exe_form_never_uses_the_warm_shell(self):
        payload = {"exe": "ssh.exe", "argv": ["host"], "cmd": None}
        self.assertFalse(self.manager()._warm_eligible("cmd", payload, []))


@unittest.skipUnless(os.name == "nt", "Windows cmd quoting")
class CmdQuotingTests(unittest.TestCase):
    """A command line that starts with a quote must survive the warm path.

    `cmd /c <text>` strips the first and last quote when <text> begins with a
    quote, which mangled:
        "C:\\Windows\\System32\\OpenSSH\\ssh.exe" -V -i "C:\\...\\key"
    into "The filename, directory name, or volume label syntax is incorrect".
    Writing the text to a .cmd file removes that rule.
    """

    def test_leading_quote_command_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = jobs.JobManager(directory)
            try:
                # Four quotes: the exe is quoted and so is an argument. cmd /c
                # strips the first and last quote, which corrupts the middle
                # ("The directory name is invalid"). Two quotes happen to
                # survive, which is why this stayed hidden.
                command = ('"%s" /c echo "two words"' %
                           os.path.join(os.environ["SystemRoot"], "System32",
                                        "cmd.exe"))
                self.assertTrue(manager._warm_eligible(
                    "cmd", {"cmd": command}, []))
                info = manager.start({"cmd": command, "shell": "cmd", "timeout": 20})
                final = manager.wait_terminal(info["job_id"], 30)
                result = manager.read_result(info["job_id"])
                out = (result["stdout"].get("text") or "")
                self.assertEqual(final["state"], "SUCCEEDED", out)
                self.assertIn("two words", out)
            finally:
                manager.close()

    def test_exit_code_survives_the_batch_file(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = jobs.JobManager(directory)
            try:
                info = manager.start({"cmd": "exit /b 42", "shell": "cmd",
                                      "timeout": 20})
                final = manager.wait_terminal(info["job_id"], 30)
                result = manager.read_result(info["job_id"])
                self.assertEqual(final["exit_code"], 42,
                                 client.exit_code_for(result))
            finally:
                manager.close()

    def test_batch_file_is_removed_after_the_job(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = jobs.JobManager(directory)
            try:
                info = manager.start({"cmd": "echo one", "shell": "cmd",
                                      "timeout": 20})
                manager.wait_terminal(info["job_id"], 30)
                # The terminal record is published before the worker returns, so
                # the cleanup in _run_warm's finally block can still be a few
                # milliseconds behind. Poll briefly instead of asserting on the
                # first look.
                leftovers = []
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    leftovers = [n for n in os.listdir(manager.temp_dir)
                                 if n.endswith(".cmd")]
                    if not leftovers:
                        break
                    time.sleep(0.02)
                self.assertEqual(leftovers, [], "batch file leaked into tmp")
            finally:
                manager.close()


if __name__ == "__main__":
    unittest.main()
