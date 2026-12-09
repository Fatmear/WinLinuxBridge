# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added

- **`wl skill`: recording a hard-won procedure is now one command.** The docs
  already told agents to write down what took a long time, and it was ignored —
  under task pressure the write-up is the first thing dropped, and a hand-copied
  template is one extra step to skip. `wl skill new <name>` now creates the
  folder, writes the six-section skeleton with the caller's command already in
  «用法», and appends the row to `SKILLS.md`; `wl skill list` shows what exists;
  `wl skill nudge` lists tasks that struggled and are not recorded yet.
- **The CLI now notices a struggle instead of relying on memory.** Only the agent
  knows it took six attempts, so `wl run` tracks per-command effort in
  `~/WinLinuxBridge/state/effort.json` and prints a one-line `[skill]` reminder
  (on stderr, stdout stays JSON) when the same command failed 3 times or a single
  run took over 5 minutes — with the exact `wl skill new …` to run. It says so
  once per 30 minutes, so it cannot become noise. Thresholds are tunable with
  `WL_SKILL_SECONDS` / `WL_SKILL_FAILURES` / `WL_SKILL_COOLDOWN`.

### Changed

- `docs/AI-AGENT.md` and `example/README.md` describe the two commands and add a
  "10-second wrap-up check" step, instead of only asking for discipline.

### Fixed

- **`wl run` no longer waits out the whole budget when it talks to an older
  Windows agent.** The 1.4.1 client follows a job with
  `POST /job/logs {"follow": true, "cursors": {...}}`, which answers with both
  streams **and** `state`/`terminal`. A 1.4.0 agent ignores `follow`/`cursors`
  and returns a plain `read_log` document for one stream, so `state`/`terminal`
  were never present and the client sat on its own deadline. A 2 s command
  looked like a **60 s** (`--timeout 30`) or **150 s** (default) hang even though
  `wl job status` already showed `SUCCEEDED`. The client now detects the legacy
  reply shape and falls back to draining each stream by cursor plus polling
  `/job/status`, and says so once on stderr
  (`agent does not support streamed job output ... update the Windows side`).
  Measured against a real 1.4.0 agent: 150.3 s -> 3.7 s, 60.4 s -> 2.7 s, and ten
  consecutive OmniCOM CLI sends went from ~600 s to 26 s.
- `win/winbridge_agent.py` reported `VERSION = "1.4.0"` even in the 1.4.1
  release, because the release commit only bumped the `VERSION` file. A freshly
  installed 1.4.1 bundle therefore always printed `client and agent versions
  differ`. The constant now matches the shipped version.

## [1.4.1] - 2026-11-11

Responsive execution: a command answers in one round trip, output appears
as the program produces it, and the AI skill library gives agents a place
to record what they learned.

### Added

- `example/` AI skill library in the delivery folder. `example/README.md` is the
  product doc (rules, single-responsibility splitting, how to add a skill),
  `example/SKILLS.md` is the local skill index and `example/_template/` is the
  skeleton for a new skill. `docs/AI-AGENT.md` now tells agents to reuse a skill
  before writing code, to split a skill that covers two topics, and to record a
  new one whenever a task repeats, takes long to diagnose or depends on machine
  facts.
- Skill folders and `SKILLS.md` are **local assets**: `.gitignore` keeps them out
  of the repository, `tools/package_release.py` never puts them in a release
  archive, and install/update only refreshes the product doc and template while
  seeding `SKILLS.md` once when it is missing. An agent's accumulated skills
  therefore survive upgrades.
- `wl lanes` lists the local skills and points at `README.md` then `SKILLS.md`;
  `wl --help` explains the same order.
- `tools/verify.sh` checks the three seed files and only warns when a local skill
  has no `README.md`, so a machine-specific skill can never fail a product check.
- A skill covers exactly one tool, action or platform. The docs spell out how to
  split ("tool usage" vs "business flow", "chip specific" vs "platform neutral")
  and how to link the halves instead of copying them: `omnicom-serial` documents
  the OmniCOM commands and port ownership, `beken-flash` documents the
  `bk_loader` switches and supported chips, `boot-log-capture` documents
  gap-free capture. Each points at the others by path, never by duplication.

### Fixed

- `wl run` output arrived in uneven bursts: the client drained `/job/logs`, then
  waited on `/job/status` for up to 400 ms before draining again, so a line
  printed just after a drain was delayed by up to a whole tick. A command that
  prints exactly once per second therefore looked like it alternated fast/slow.
  `/job/logs` now accepts byte cursors and returns new output **and** the job
  state, answering the moment either the output grows or the state changes, so
  arrivals follow the program instead of the polling interval. Measured gaps for
  a 1 Hz command went from 0-400 ms of jitter to 970-1101 ms (spread 131 ms),
  and `tools/verify.sh` now fails if the gaps widen again.
- A busy warm shell was reported as a job result instead of falling back:
  `wl run` printed `[winbridge] warm shell busy` as the command's output. Only
  the "unavailable" case was handled, so two concurrent runs made the second one
  appear to produce that line and exit 0. Both cases now take the normal spawn
  path, and a command issued while another holds the shell completes normally
  (~120 ms).
- Short commands paid the interpreter start on every call: `cmd.exe` ~110 ms,
  `powershell.exe` ~370 ms. The agent now keeps one shell of each kind resident
  and feeds commands into it, which measures 120 ms -> 16 ms for cmd and
  390 ms -> 1.5 ms for powershell, and a full `wl run` from ~500 ms to ~150 ms.
  The warm-up command runs at agent boot, so the user's *first* call is fast too.
  Correctness is preserved on purpose:
  - every command still executes as a nested `cmd /c`, so `exit`, `set`, `cd`
    and any other state cannot leak into the next call;
  - a command holding the shell longer than `WL_WARM_LOCK_TIMEOUT` falls back to
    spawning instead of queueing behind it;
  - a timeout kills the whole process tree (`taskkill /T`), not just the shell,
    so a hung child cannot keep the pipe open - without that a 2 s timeout took
    29 s to return;
  - commands containing `%` skip the warm cmd path (text fed to `cmd /K` is
    parsed as a batch file, where `%i`/`%var%` expand differently);
  - jobs with their own stdin, cwd, env or an explicit executable always spawn.
  `WL_WARM_SHELLS=0` disables the whole mechanism.
- Output on the warm path is written to the capture file line by line as it
  arrives, so `wl run` keeps streaming instead of showing everything at the end.
- The client speaks HTTP over a bare socket instead of `http.client`, which cost
  ~48 ms of a ~60 ms client startup (it pulls in email/ssl machinery that is
  useless against 127.0.0.1).
- A closed local reader (Ctrl+C, `| head`) no longer crashes the client: streaming
  stops printing, the job keeps running, and the real result is still reported.
- Every `wl` request paid the classic Nagle + delayed-ACK stall. The agent sent
  the status line, headers and body as separate small writes, and the client
  pipelined its headers the same way, so each reply waited for a 40 ms delayed
  ACK twice. The agent now disables Nagle and writes the whole response in one
  `send`; the client sets `TCP_NODELAY` and keeps its connection alive. Request
  cost dropped from ~105 ms to ~4 ms.
- A finished job hashed its output files twice - once to record the digest and
  again when building the summary. Size and digest now come from a single read,
  and the summary reuses the recorded digest.
- `request_id` lookup and registration touched the disk on every `wl run`. The
  mapping is immutable once written, so it is cached in memory and persisted by
  the background flusher instead.
- The client starts its Python helper with `-S -B`: the helper is pure standard
  library, so site initialisation was pure startup cost per call, and byte-code
  caches never belong in the delivery folder.
- `wl run` printed nothing until a command finished, so an endless loop
  (`while (1 -eq 1) { ... }`) looked like a hung terminal. Text mode now streams
  stdout/stderr while the job runs, one line at a time, exactly like a local
  shell; the job is untouched, and stopping the client never kills it.
- Short command latency: the create/RUNNING metadata snapshots no longer pay a
  temp-file create plus rename each, the disk write moved off the manager lock,
  and per-job sequence numbers stop a slow write from publishing a stale
  snapshot (which could roll a finished job back to RUNNING on disk).
- Text mode waits only 1 s in the submit call (`WL_START_WAIT_TEXT`) before
  switching to streaming, instead of holding a slow-but-finished command's
  output back for the whole submit window.
- `wl version` (also `wl --version` / `wl -V`) prints the client version from
  `VERSION` and the agent's version from `/ping`, and warns when they differ, so
  a half-updated deployment is visible immediately.
- Bridge clients reject error/non-object envelopes and missing job identities instead
  of reporting successful submission; JSON output remains JSON on transport errors.
- Client wait budgets include submission time and bound status polls using a
  monotonic clock. Batch disconnects retain the submitted job id for recovery.
- `wl job result` propagates task failure/cancellation/startup errors; unfinished
  results and batches return 124, and batch transport failures return 125.
- Shell-free execution preserves structured argument boundaries; legacy Windows
  command-line strings are passed directly to CreateProcess instead of POSIX shlex.
- Outputs between the head size and head-plus-tail size are no longer omitted.
  Capture caps are reapplied after further writes and before final metadata is saved.
- Results distinguish summary omission from actual disk-capture loss through
  `capture_truncated`, preserve this information on restart, and warn on stderr.
- Capture-limit truncation reuses the child's own write handle and seeks back to the
  new end, so a concurrent reader never sees NUL padding or a file several times
  larger than the cap.
- `wl job status --wait` reports an expired budget as 124 with an explicit
  "state is unknown" message while a plain query stays 0; `wl job logs` exposes a
  `reset` flag and warns when the cursor falls past the file end.
- Server-side execution, cancel and wait deadlines use a monotonic clock, so an NTP
  or manual wall-clock change can neither cut a healthy job short nor extend a
  timeout.
- `wl put` sends the request body on stdin instead of as a curl argument. The old
  form hit `MAX_ARG_STRLEN` and made uploads past roughly 24 KB fail with
  "Argument list too long", which the wrapper reported as "cannot reach the Windows
  side"; uploads now reach the agent's 64 MB limit.
- `wl put` refuses local files above 64 MB before sending, and `wl put`/`wl rm`
  turn an agent error envelope into exit code 2 instead of exiting 0.
- `wl get` creates missing parent directories, refuses a directory target, and
  reports local write failures instead of a bare traceback. Downloads land via a
  temporary `.wl-part` file, so an interrupted transfer leaves no half file.
- `wl get`/`wl put` default the output name correctly for Windows source paths
  (`C:\a\b.txt` now yields `b.txt`).
- `wl` strips CR from `config/bridge.env` when sourcing it, so a hand-copied CRLF
  config no longer makes every request fail with "URL rejected".
- Usage mistakes in `wl` exit 2, matching the documented client exit codes.

### Verification

- `python tools/test_bridge_jobs.py -v`: 26 offline regressions plus real Windows
  process checks for literal arguments, exit codes and persisted capture-limit flags.
- `python tools/test_wl_cli.py -v`: 16 regressions that drive the real `linux/wl`
  against a stand-in agent, including a 5 MB upload, the 64 MB refusal, 403/404
  propagation and download path handling.
- The clock and file-transfer regressions were mutation-checked against the previous
  implementations and fail there, so they guard the fixes rather than the code shape.
- Scope: bridge execution/client only; no CSI capture tools, firmware or GUI changes.
  Physical serial disconnection and the live Linux tunnel still require field checks.

## [1.4.0] - 2026-11-01

Event-driven execution, observable deployment and windowless background operation.

### Added

- Installation progress with named phases and percentages in the GUI; installer,
  update and verification output is streamed into the existing log panel.
- Interruptible filesystem-event log following for supervisor, tunnel
  and agent logs, without repeatedly rereading the whole log files.
- Optional bounded `/job/start` submit-and-wait: short tasks return their result in
  the start response; longer tasks retain their durable job identity for follow-up.
- Millisecond phase timings for request parsing, command preparation, queueing,
  process spawn/run, completion detection, metadata writes and result construction.
- `win/start-gui.vbs` and `win/start-win.vbs` as default windowless launchers;
  scheduled watchdog and login startup use windowless entries instead of `.cmd`.
- Six regression checks covering no-console process creation, argument/output/exit
  preservation, live background logs, windowless entries, structured watchdog registration,
  post-mirror startup refresh and expected HTTP disconnects (44 checks total).

### Changed

- Job status is memory-first and waits on a condition variable. Process completion
  blocks on the operating system wait and notifies an event instead of fixed 150 ms
  process polling; synchronous `/run` uses the same terminal-state wait.
- Noncritical heartbeat metadata is merged by a background event-driven flusher
  (default 2 seconds, configurable 1–5 seconds) without per-heartbeat `fsync`.
  Critical identity/state/pid/exit/cancellation/result changes remain atomic and durable.
- The heartbeat interval defaults to 1 second. Safety timeout/output-cap checks still
  run periodically; folder synchronization and GUI health refresh are not fully event-driven.
- Linux synchronous execution waits up to 8 seconds in the start call by default;
  subsequent status requests use 15-second long polling rather than 2-second sleep polling.
- Background SSH/SCP, key generation, host-key probing, token ACL updates, installer
  refresh, agent and tunnel launches explicitly prevent console creation. Captured
  stdout/stderr and background log files remain available.
- Packaging executes a real task with the portable runtime before replacing an archive.
- Release output is ignored and no longer tracked in Git; distributable archives,
  checksums and release notes are attached to GitHub Releases.

### Fixed

- Installation could show Done while every action button remained disabled:
  a long-lived supervisor inherited the installer output pipe, so waiting for
  EOF never completed. GUI command execution now waits for the installer itself,
  stops its blocking reader with `CancelSynchronousIo` and drains trailing output
  without stopping the supervisor or tunnel.
- Supervisor startup explicitly separates all standard handles from the installer
  and closes inherited handles while retaining no-console creation. Its durable
  logs still reach the GUI; later console writes cannot break after installer exit.
- Worker completion, status updates and button unlocking are delivered through
  the UI queue. Configuration is captured on the UI thread, and repeated status
  refreshes are coalesced instead of reading or mutating Tk controls from workers.
- Log notifications wait on filesystem changes or an explicit shutdown event;
  shutdown wakes the watcher and releases its native handles.
- Real GUI lifecycle checks click the install button repeatedly, keep a fixture
  child alive after completion, verify live/trailing output and UI responsiveness,
  and cover nonzero exit, timeout, exception handling and thread cleanup.
- GUI installation progress reaches 100% as soon as the installer emits the
  exact `== Done` completion marker, rather than remaining at 94% until process
  exit and output-pipe closure. GUI regression checks cover the progress bar,
  percentage label, completion phase and unrelated `done` log text.
- Missing `JobManager` flush/cache/timing helpers and persistence constants crashed
  agent startup despite successful syntax checks.
- Cancellation racing with the process-exit event could be reported as `FAILED`
  instead of `CANCELLED`; cancellation intent is persisted before terminating the job.
- Delayed heartbeat snapshots could overwrite final metadata; snapshot writes and
  critical transitions are serialized by the same lock.
- Installation reported success after agent startup or Linux end-to-end checks failed.
  These failures now produce a nonzero installer result and an actionable error.
- Background operations could briefly show a black console because direct native
  invocation and `.cmd` startup bypassed the GUI's hidden-process flags.
- GUI combined `CREATE_NO_WINDOW` with `DETACHED_PROCESS`, which overrides the former;
  it now uses a separate process group while retaining no-console creation.
- Autostart paths containing non-ASCII characters were not representable in ASCII VBS;
  generated startup entries now use UTF-16.
- Packaging scans Pythonw/VBS entry points too, and uses Python AST values to avoid
  mistaking password type annotations or boolean arguments for hardcoded credentials.
- **Same-version rebuild on 2026-11-01:** normal TCP resets and broken pipes no longer
  print misleading request-processing tracebacks; unexpected exceptions remain visible.
- Watchdog registration now uses structured ScheduledTasks actions with the current
  interactive user and limited privilege, rather than nested `schtasks /TR` quoting.
  Registration failures retain their exact diagnostic instead of only a generic warning.
- Installer startup/watchdog migration is retried unconditionally after mirror refresh,
  with VBS-aware fallback before refresh, even when the mirror path is unchanged.
- Watchdog regression mocks explicitly load the task module first and refuse to run
  if the real registration function is still selected, preventing live-task side effects.

### Verification

- Windows `tools/verify.ps1 -Port 19887`: 44/44 checks passed, including the new
  no-console and filesystem-event live-log checks. GUI checks: 11 selftests and 62 UI checks.
- No universal speedup multiplier is claimed: workload, shell, storage and tunnel
  latency differ. Structured `--exe` + argument lists remain the preferred shell-free path.
- Live Linux installation, reconnect and login/watchdog execution were not revalidated
  on a remote deployment for this release; upgrading must refresh existing startup records.

---

## [1.3.0] - 2026-10-29

Durable execution. This release rebuilds the execution layer around persisted jobs, so that a
client timeout, a tunnel drop or an agent restart can no longer be confused with a failed test.

### Added

- **Durable job engine** (`win/winbridge_jobs.py`) with eight states — `QUEUED`, `RUNNING`,
  `SUCCEEDED`, `FAILED`, `TIMEOUT`, `CANCELLED`, `LOST`, `SPAWN_ERROR` — persisted per job
  as `job.json` plus `stdout.log` / `stderr.log` under `%USERPROFILE%\.winlinuxbridge\jobs\`.
- **`/job/*` endpoints** — `start`, `status`, `logs`, `result`, `cancel`, `list`, with long
  polling on `status`.
- **`/doctor` endpoint** reporting agent version, Python, available shells and versions,
  every timeout, allowed filesystem roots, job statistics and screenshot engine — never
  credentials.
- **Linux job client** (`linux/wl_job.py`) exposed as `wl job ...`, `wl batch ...`, and the
  rebuilt `wl run`.
- **Retry safety** via `request_id`: an identical request returns the original job and is
  flagged `deduplicated`.
- **Scoped cancellation**: `taskkill /T` on the job's own pid only, with a cleanup report
  (`killed`, `alive`).
- **Byte-cursor log streaming** (`wl job logs --since N`) plus bounded result summaries
  carrying `bytes`, `omitted_bytes`, `truncated`, `sha256` and the full-output path.
- **Resource keys** (`--resource serial:COM139`) serialising competing jobs, and `wl batch`
  for multi-step plans submitted in one round trip.
- **Structured execution**: `exe + argv[] + cwd + env`, keeping the string/PowerShell/cmd
  forms for compatibility.
- **`tools/verify_jobs.sh`** (17 checks) and **`tools/verify_cancel.sh`** (6 checks).
- **`tools/package_release.py`** — reproducible zero-install archive with a host-identity
  scan before packaging.
- **`tools/normalize-lf.py`** — enforces LF on every script that runs on Linux.
- Bilingual documentation (`README.md` in Chinese, `README.en.md` in English) and
  `CHANGELOG.md`.

### Changed

- **`/run` is now a synchronous wrapper over the job engine.** The legacy response fields
  (`rc`, `out`, `err`, `timed_out`, `duration_ms`, `shell`) are preserved; new fields
  (`state`, `error_code`, `job_id`, `transport_ok`, `running`, byte counts, hashes) are added
  alongside. There is exactly one execution path.
- **Three timeouts are enforced separately** — connect (client), execution (agent), client
  wait (default: execution + 30 s). A client wait expiry reports *state unknown / still
  running* and exits `124`; it never kills the job and never claims failure.
- **Agent version 1.3.0**; the GUI reports the same version.
- The periodic program refresh now uses a manifest of individual files instead of whole
  directory copies, so the portable runtime is never re-pulled.
- Default configuration no longer carries any server identity: `WL_LINUX_HOST` /
  `WL_LINUX_USER` are empty and `WL_REMOTE_ROOT` is derived as
  `/home/<user>/WinLinuxBridge`.

### Fixed

- Custom writers passed to `Popen` (`no fileno()`) caused silent `SPAWN_ERROR`.
- `tempfile.mkstemp` descriptors were never closed, locking the script file so the child
  could not read it — `powershell -File` returned 1 with empty output.
- `threading.Semaphore` has no `wait()`; resource serialisation failed for every job.
- `taskkill` output is localised, so `"SUCCESS" in output` was always false on non-English
  Windows (`killed` reported 0 while the process was already gone).
- Restart left phantom `RUNNING` jobs; the agent now reclassifies orphaned jobs as `LOST`.
- Large capture files grew unbounded; the 32 MB cap is now enforced while the job runs.
- The packager excluded every `*.zip`, which silently dropped the runtime's own standard
  library archive (`win/runtime/python313.zip`) and made the shipped interpreter abort with
  `ModuleNotFoundError: No module named 'encodings'`. It now excludes only the release
  archive itself, and the stdlib archive is a required entry checked at build time.

### Security

- Packaging refuses to build if any literal IPv4 address, private key block, password
  assignment or long token literal survives in shippable text files.

---

## [1.2.0] - 2026-10-29

Zero-install delivery and a graphical front end.

### Added

- **`win/start-gui.cmd` + `win/WinBridgeGUI.pyw`** — tkinter control panel covering
  configuration, one-click deployment, live status, logs, autostart toggle and self-tests
  (`--selftest`, `--uitest`).
- **Portable CPython runtime** (`win/runtime/`) with working Tcl/Tk, produced by
  `tools/build-runtime.ps1` from the official embeddable package plus the Tcl/Tk files the
  embeddable build omits.
- **Vendored `plink.exe`** (`win/vendor/`) so the one-time password step needs no PuTTY
  installation, with third-party licence texts.
- Optional password storage encrypted with Windows DPAPI, bound to the current account.
- `install-win.ps1 -NonInteractive`, `-SkipKeys`, `-SkipUpload`; SSH port as a first-class
  setting; host key discovered automatically instead of hard coded.

### Changed

- Runtime state moved from `%LOCALAPPDATA%` to `%USERPROFILE%\.winlinuxbridge` because the
  Microsoft Store Python is an MSIX package that redirects writes under AppData into a
  private virtual store invisible to the rest of Windows.
- PNG screenshots are encoded with the standard library (GDI + zlib) instead of falling back
  to 16 MB BMPs when Pillow is absent.
- Autostart is registered only for paths that exist, on a single physical line.

### Fixed

- `scp` single-file downloads do not create local directories, leaving the mirror incomplete
  and autostart pointing at a missing script.
- A `tr -d "\r"` quoted in single quotes deletes every `r` character rather than carriage
  returns, corrupting uploaded shell scripts.
- `scp`'s `-p` (preserve timestamps) was confused with `-P` (port), so the port was treated
  as a source file.
- PowerShell 5.1 decodes BOM-less `.ps1` files as ANSI; Chinese characters could swallow a
  `{` and break parsing. All scripts now ship with a UTF-8 BOM.

---

## [1.1.0] - 2026-10-29

First end-to-end release.

### Added

- Reverse SSH tunnel opened by Windows (`ssh -R 127.0.0.1:18080:127.0.0.1:8787`) and a
  loopback-only control agent with bearer-token authentication.
- Agent endpoints: `/ping`, `/run`, `/screenshot`, `/input`, `/windows`, `/window`,
  `/clipboard`, `/http`, `/file`, `/fs`.
- Supervisor loop keeping the agent and tunnel alive, with restart-on-failure and a five
  minute watchdog task.
- Three-lane shared folder (`shared/from_win`, `shared/to_win`, `shared/shared`) synced with
  `scp` and newest-wins merge.
- Linux CLI `wl` covering execution, GUI control, clipboard, HTTP proxying and file transfer.
- One delivery folder on Linux (`~/WinLinuxBridge`) with an automatically maintained Windows
  mirror, plus login autostart.
- `tools/verify.ps1` and `tools/verify.sh`.

---

[1.4.0]: https://github.com/Fatmear/WinLinuxBridge/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/Fatmear/WinLinuxBridge/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Fatmear/WinLinuxBridge/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Fatmear/WinLinuxBridge/releases/tag/v1.1.0
