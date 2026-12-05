# Licensed to the .NET Foundation under one or more agreements.
# The .NET Foundation licenses this file to you under the MIT license.

"""One-shot evidence collector for reproduce-flaky-tests-worker-validation.yml."""

import datetime
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

TEST_CLASS = "Aspire.Hosting.Testing.Tests.TestingFactoryTests"
TEST_METHOD = "HttpClientGetTest"
TEST_NAME = f"{TEST_CLASS}.{TEST_METHOD}"
PROJECT = "tests/Aspire.Hosting.Testing.Tests/Aspire.Hosting.Testing.Tests.csproj"
DOTNET_TEST = ["./dotnet.sh", "test", "--project", PROJECT, "/p:ContinuousIntegrationBuild=true",
               "--no-launch-profile", "--no-restore", "--no-build"]
FILTER = ["--filter-method", TEST_NAME, "--filter-not-trait", "quarantined=true",
          "--filter-not-trait", "outerloop=true"]
LOG_LIMIT = 256 * 1024
POLL_INTERVAL = 0.2
READY_PROBE_INTERVAL = 5
OBSERVATION_LIMIT = 400
BANNER = "Application started."
DCP_EXE = re.compile(r"/mywebapp1-[a-z0-9]+")
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d{1,7}))?(?:Z|[+-]\d{2}:?[0-5]\d)")
RAW_NAME = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}_(out|err)")
ANSI_SGR = re.compile(r"\x1b\[[0-9;:]*m")


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


def timestamp(value):
    match = ISO_TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    # TRX has seven fractional digits (100 ns); datetime only keeps six.
    return parsed, (match[1] or "").ljust(7, "0")[-1]


def redact(text):
    for directory, label in ((Path.cwd(), "$WORKSPACE"), (Path.home(), "$HOME")):
        text = text.replace(str(directory), label)
    text = re.sub(r"(https?://)[^\s/<>\"']+@", r"\1[redacted]@", text, flags=re.I)
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+)\b", "[redacted]", text)
    return re.sub(
        r"""(?im)^([^\r\n=:"']*\b(?:authorization|proxy-authorization|cookie|set-cookie|"""
        r"""[A-Z0-9_]*(?:TOKEN|PASSWORD|SECRET|API_?KEY|CONNECTION_?STRING)[A-Z0-9_]*)["']?\s*[:=]).*$""",
        r"\1 [redacted]", text,
    )


def bounded_text(stream, limit=LOG_LIMIT):
    stream.seek(0, os.SEEK_END)
    truncated = stream.tell() > limit
    stream.seek(-limit, os.SEEK_END) if truncated else stream.seek(0)
    data = stream.read(limit)
    try:
        return data.decode("utf-8"), truncated, False
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace"), truncated, True


def retain_log(source, target):
    with source.open("rb") as stream:
        text, truncated, invalid_encoding = bounded_text(stream)
    target.write_text(("[truncated: showing tail]\n" if truncated else "") + redact(text), encoding="utf-8")
    return text, truncated, invalid_encoding


def finish_process(proc, cleanup_gaps):
    # Keep the leader unreaped until both signals have been sent so its process
    # group ID cannot be reused even if it exits while descendants are active.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        except OSError as error:
            cleanup_gaps.append(f"{sig.name} could not signal the launcher group: {error}")
        if sig == signal.SIGTERM:
            time.sleep(1)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        cleanup_gaps.append("launcher leader did not exit after group cleanup")


def launch(args, output, env, timeout, cleanup_gaps, observe=None):
    with output.open("wb") as stream:
        proc = subprocess.Popen(args, cwd="incident", env=env, stdout=stream,
                                stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + timeout
        try:
            while not (exited := os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)):
                if time.monotonic() >= deadline:
                    break
                if observe is not None:
                    observe()
                time.sleep(POLL_INTERVAL)
        finally:
            finish_process(proc, cleanup_gaps)
        return proc.returncode if exited else 124


def probe(address, port):
    host = "[::1]" if address == "::1" else "127.0.0.1"
    started = stamp()
    # Ignore curl config, proxies and the development certificate for this probe
    # only. No redirects; body stays in memory and both time and transfer are capped.
    result = subprocess.run(
        ["curl", "--disable", "--silent", "--noproxy", "*", "--proto", "=https",
         "--insecure", "--connect-timeout", "0.5", "--max-time", "1", "--limit-rate", "64K",
         "--max-filesize", "65536", "--write-out", "\n%{http_code}",
         f"https://{host}:{port}/weatherforecast"],
        capture_output=True, check=False, timeout=2,
    )
    body, _, status = result.stdout.rpartition(b"\n")
    nonempty_array = False
    if result.returncode == 0 and status == b"200":
        try:
            value = json.loads(body)
            nonempty_array = isinstance(value, list) and bool(value)
        except (ValueError, RecursionError):
            pass
    return {"started": started, "finished": stamp(), "address": address, "port": port,
            "curl_exit": result.returncode, "status": int(status) if status.isdigit() else None,
            "http_200_nonempty_array": nonempty_array}


def raw_snapshot(value, stream_name, temp_root):
    path = Path(value)
    raw_name = RAW_NAME.fullmatch(path.name)
    if (path.parent.parent != temp_root or not re.fullmatch(r"aspire-dcp[A-Za-z0-9_-]+", path.parent.name)
            or not raw_name or raw_name[1] != stream_name):
        return {"state": "unsupported path"}, None
    # Open only a regular file under the validated directory; neither may be a link.
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_nlink != 1:
                    return {"state": "not a private regular file"}, None
                text, truncated, invalid_encoding = bounded_text(stream, 64 * 1024)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return {"state": "missing"}, None
    except OSError as error:
        return {"state": "unreadable", "errno": error.errno}, None
    return {"state": "captured", "file": path.name, "tail_truncated": truncated,
            "invalid_encoding": invalid_encoding, "banner_in_sample": BANNER in text}, redact(text)


class DcpEvidence:
    def __init__(self, folder, evidence, temp_root):
        self.folder, self.evidence, self.temp_root = folder, evidence, temp_root
        self.offset = 0
        self.controller = None
        self.controller_identity = None
        self.endpoints = set()
        self.executable = None
        self.run = {}
        self.raw = {}
        self.captured = {}
        self.running_pid = None
        self.last_proc = None
        self.process_sampled = False
        self.probes = []
        self.last_probe = {}
        self.probe_after = 0
        self.matched_http_ready = False
        self.invalid = False
        self.observations = 0
        self.gaps = set()

    def can_record_observation(self):
        if self.observations >= OBSERVATION_LIMIT:
            self.gaps.add("diagnostic observation limit reached")
            return False
        return True

    def record(self, kind, **data):
        if kind != "summary" and not self.can_record_observation():
            return False
        self.observations += 1
        with (self.evidence / "readiness.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"observed": stamp(), "kind": kind, **data}) + "\n")
        return True

    def read_controller(self, live):
        logs = list(self.folder.glob("*-run-controllers-*.log"))
        if not logs:
            if self.controller is not None:
                raise ValueError("DCP controller log disappeared")
            return
        if len(logs) != 1 or (self.controller is not None and logs[0] != self.controller):
            raise ValueError("ambiguous DCP controller instance")
        self.controller = logs[0]
        # DCP writes JSON lines, e.g. Service=/mywebapp1-https with ProxyListenPort=59290.
        with self.controller.open("rb") as stream:
            metadata = os.fstat(stream.fileno())
            identity = (metadata.st_dev, metadata.st_ino)
            if self.controller_identity not in (None, identity) or metadata.st_size < self.offset:
                raise ValueError("DCP controller log was replaced or truncated")
            self.controller_identity = identity
            stream.seek(self.offset)
            batch = stream.read(LOG_LIMIT)
            complete, newline, partial = batch.rpartition(b"\n")
            if len(batch) == LOG_LIMIT and not newline:
                raise ValueError("oversized DCP record")
            if not live and (partial or metadata.st_size > self.offset + len(batch)):
                self.gaps.add("DCP controller log not fully captured")
            self.offset += len(complete) + len(newline)
            for line in complete.split(b"\n") if newline else ():
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    self.gaps.add("unparseable DCP record")
                    continue
                if not isinstance(event, dict) or not isinstance(event.get("msg"), str):
                    self.gaps.add("invalid DCP record")
                    continue
                self.accept(event)

    def accept(self, event):
        event_time = event.get("ts")
        if timestamp(event_time) is None:
            event_time = None
        if event.get("msg") == "Service proxy started" and event.get("Service") == "/mywebapp1-https":
            if event_time is None:
                self.gaps.add("invalid HTTPS proxy event timestamp")
            address = str(event.get("ProxyListenAddress")).strip("[]")
            port = event.get("ProxyListenPort")
            if address in ("127.0.0.1", "::1") and type(port) is int and 0 < port <= 65535:
                if (address, port) in self.endpoints:
                    self.gaps.add("repeated HTTPS proxy startup for an address")
                self.endpoints.add((address, port))
                self.record("dcp_proxy", address=address, port=port, event_time=event_time)
            else:
                self.gaps.add("unsupported HTTPS proxy address or port")
        executable = event.get("Executable")
        if event.get("msg") != "Executable run changed" or not str(executable).startswith("/mywebapp1-"):
            return
        if not DCP_EXE.fullmatch(executable):
            self.gaps.add("unsupported mywebapp1 executable name")
            return
        if self.executable not in (None, executable):
            raise ValueError("ambiguous mywebapp1 executable")
        self.executable = executable
        if event_time is None:
            self.gaps.add("invalid executable event timestamp")
        # CurrentRunInfo is a string, e.g. {exeState=Running, pid=123, ..., stdOutFile=/.../UUID_out, ...}.
        info = str(event.get("CurrentRunInfo"))
        run = re.search(r"\{exeState=([A-Za-z]+), pid=([0-9]{1,10}|\(null\)),", info)
        if not run:
            self.gaps.add("unsupported CurrentRunInfo format")
            self.run = {}
            return
        self.run = {"state": run[1], "pid": int(run[2]) if run[2].isdigit() else None}
        self.record("dcp_executable", resource=executable, event_time=event_time, **self.run)
        if self.run["state"] == "Running":
            if not self.run["pid"]:
                self.gaps.add("missing PID for running mywebapp1 executable")
                return
            if self.running_pid not in (None, self.run["pid"]):
                raise ValueError("ambiguous mywebapp1 process run")
            if self.running_pid is None:
                # DCP can report Running just before xUnit enters the test method.
                self.probe_after = time.monotonic() + POLL_INTERVAL
            self.running_pid = self.run["pid"]
        for field, stream_name in (("stdOutFile", "out"), ("stdErrFile", "err")):
            value = re.search(rf", {field}=([^,]+),", info)
            if value and value[1] not in ("(empty)", "(null)"):
                if stream_name in self.raw and self.raw[stream_name] != value[1]:
                    raise ValueError("ambiguous mywebapp1 raw stream path")
                self.raw[stream_name] = value[1]

    def collect(self, live):
        self.read_controller(live)
        ports = {port for _, port in self.endpoints}
        if len(ports) > 1:
            self.gaps.add("ambiguous HTTPS proxy port")
        for kind, value in self.raw.items():
            snapshot, text = raw_snapshot(value, kind, self.temp_root)
            if text is not None:
                if snapshot["tail_truncated"] or snapshot["invalid_encoding"]:
                    self.gaps.add(f"raw {kind} contains truncated or invalid text")
                log = self.evidence / f"mywebapp1-{kind}.log"
                log.write_text(("[truncated: showing tail]\n" if snapshot["tail_truncated"] else "") + text,
                               encoding="utf-8")
                self.captured[kind] = {"observed": stamp(), **snapshot}
            if not live:
                if snapshot["state"] != "captured":
                    self.gaps.add(f"final raw {kind} stream {snapshot['state']}")
                self.record("raw_stream", stream=kind, final=snapshot, retained=self.captured.get(kind))
        if not live:
            return
        if self.run.get("state") == "Running" and (pid := self.run.get("pid")):
            try:
                # Linux /proc/<pid>/stat starts with "pid (comm) state"; comm can contain ')'.
                stat_line = Path(f"/proc/{pid}/stat").read_text()
                process_state = stat_line.rsplit(") ", 1)[1].split()[0]
                if not stat_line.startswith(f"{pid} (") or not re.fullmatch(r"[A-Za-z]", process_state):
                    raise ValueError("invalid Linux process state sample")
                self.process_sampled = True
            except (OSError, IndexError, UnicodeError):
                process_state = "unavailable"
            if (pid, process_state) != self.last_proc:
                self.record("process_state", pid=pid, linux_stat_state=process_state)
                self.last_proc = (pid, process_state)
        if len(ports) == 1:
            self.probe_endpoints()

    def probe_endpoints(self):
        pid = self.run.get("pid") if self.run.get("state") == "Running" else None
        if not pid or time.monotonic() < self.probe_after:
            return
        for address, port in sorted(self.endpoints):  # IPv4 first, without excluding IPv6.
            # A setup-time 200 can precede the TRX window. Keep sampling sparsely
            # after readiness, with no delay for an address we haven't tried yet.
            interval = READY_PROBE_INTERVAL if self.matched_http_ready else 1
            last_probe = self.last_probe.get(address)
            if last_probe is not None and time.monotonic() < last_probe + interval:
                continue
            if not self.can_record_observation():
                return
            started = stamp()
            try:
                observation = probe(address, port)
            except (OSError, subprocess.TimeoutExpired) as error:
                self.gaps.add(f"HTTPS probe tool error: {type(error).__name__}")
                observation = {"started": started, "finished": stamp(), "address": address, "port": port,
                               "error": type(error).__name__, "http_200_nonempty_array": False}
            observation["dcp_running_pid_at_probe"] = pid
            self.matched_http_ready |= observation["http_200_nonempty_array"]
            self.last_probe[address] = time.monotonic()
            if self.record("https_probe", **observation):
                self.probes.append(observation)

    def observe(self, live=True):
        try:
            if not self.invalid:
                self.collect(live)
        except ValueError as error:
            self.invalid = True
            self.gaps.add(redact(str(error)))
        except (OSError, RecursionError, subprocess.TimeoutExpired) as error:
            # Lack of diagnostic evidence must not interrupt the running test.
            self.gaps.add(f"{type(error).__name__}: {redact(str(error))}")

    def correlate_probes(self, trx):
        start, end = timestamp(trx.get("startTime")), timestamp(trx.get("endTime"))
        exact_window = not trx.get("error") and start is not None and end is not None and start < end
        by_address = {}
        correlated_in_test = False
        for observation in self.probes:
            started, finished = timestamp(observation["started"]), timestamp(observation["finished"])
            if started is None or finished is None or finished < started:
                self.gaps.add("invalid HTTPS probe timestamps")
                window = "unknown"
            elif not exact_window:
                window = "unknown"
            elif finished < start:
                window = "before_test"
            elif started > end:
                window = "after_test"
            elif started >= start and finished <= end:
                window = "during_test"
            else:
                window = "overlaps_test_boundary"
            address = by_address.setdefault(observation["address"], {"attempts_by_window": {},
                                                                     "first_success_by_window": {}})
            attempts = address["attempts_by_window"]
            attempts[window] = attempts.get(window, 0) + 1
            if observation["http_200_nonempty_array"]:
                address["first_success_by_window"].setdefault(window, observation)
            if window == "during_test" and observation["dcp_running_pid_at_probe"] is not None:
                correlated_in_test = True
                if observation["http_200_nonempty_array"]:
                    address.setdefault("first_success_during_test_with_running_pid", observation)
        return by_address, correlated_in_test

    def finish(self, launcher, truncated, invalid_encoding, trx):
        self.observe(live=False)
        https_by_address, correlated_in_test = self.correlate_probes(trx)
        for present, reason in (
            (self.controller, "no DCP controller log observed"),
            (self.offset, "no complete DCP controller record observed"),
            (not trx.get("error"), "exact TRX result or test window unavailable"),
            (launcher is not None, "launcher log unavailable"),
            (not truncated and not invalid_encoding, "launcher log contains truncated or invalid text"),
        ):
            if not present:
                self.gaps.add(reason)
        if not self.gaps and not self.endpoints and self.executable is None:
            evidence_state = "no_startup_evidence"
        else:
            if any(address not in https_by_address for address, _ in self.endpoints):
                self.gaps.add("not all observed loopback addresses were probed")
            for present, reason in (
                (self.endpoints, "no matching loopback HTTPS proxy observed"),
                (self.executable, "no matching executable event observed"),
                (self.process_sampled, "no usable Linux process state sample"),
                (self.captured.get("out"), "no raw stdout captured"),
                (self.captured.get("err"), "no raw stderr captured"),
                (correlated_in_test, "no HTTPS probe during the exact test window with a known running PID"),
            ):
                if not present:
                    self.gaps.add(reason)
            evidence_state = "incomplete" if self.gaps else "qualified"
        lines = launcher.splitlines() if launcher is not None else []
        forwarded_banner = any(re.search(r"\bmywebapp1\[0\]$", line) and BANNER in following
                               for line, following in zip(lines, lines[1:]))
        self.record("summary", evidence_state=evidence_state, controller=self.controller.name if self.controller else None,
                    resource=self.executable, test_start=trx.get("startTime"), test_end=trx.get("endTime"),
                    https_by_address=https_by_address, probe_attempts=len(self.probes),
                    forwarded_banner_in_sample=forwarded_banner, launcher_truncated=truncated,
                    gaps=sorted(self.gaps))
        return evidence_state


def retain_trx(source, target):
    if not source.is_file() or source.stat().st_size > 2 * 1024 * 1024:
        return {"error": "TRX missing or oversized"}
    try:
        tree = ET.parse(source)
    except (ET.ParseError, LookupError, ValueError):
        retain_log(source, target.with_suffix(".invalid-trx.txt"))
        return {"error": "TRX is malformed"}
    root = tree.getroot()
    definitions = root.findall("./{*}TestDefinitions/{*}UnitTest")
    results = root.findall("./{*}Results/{*}UnitTestResult")
    counters = root.find("./{*}ResultSummary/{*}Counters")
    for node in root.iter():
        for key, value in node.attrib.items():
            node.set(key, redact(value))
        if node.text:
            node.text = redact(node.text)
    tree.write(target, encoding="utf-8", xml_declaration=True)
    if len(definitions) != 1 or len(results) != 1 or counters is None:
        return {"error": "TRX does not contain exactly one test definition and result"}
    definition, result = definitions[0], results[0]
    method, execution = definition.find("{*}TestMethod"), definition.find("{*}Execution")
    if (method is None or method.get("className") != TEST_CLASS or method.get("name") != TEST_METHOD
            or result.get("testName") != TEST_NAME or result.get("outcome") not in ("Passed", "Failed")
            or not definition.get("id") or result.get("testId") != definition.get("id")
            or execution is None or not execution.get("id") or result.get("executionId") != execution.get("id")
            or counters.get("total") != "1" or counters.get("executed") != "1"):
        return {"error": "TRX result is skipped, mismatched, or not a single execution"}
    details = {key: result.get(key) for key in ("testName", "outcome", "startTime", "endTime", "duration")}
    start, end = timestamp(details["startTime"]), timestamp(details["endTime"])
    if start is None or end is None or start >= end:
        details["error"] = "TRX test timestamps are missing, invalid, or out of order"
    return details


def main():
    evidence = Path("evidence").absolute()
    scratch = Path("pilot-scratch").absolute()
    scratch.mkdir(mode=0o700)
    dcp_folder = scratch / "dcp"
    dcp_folder.mkdir()
    status = {"method": TEST_NAME, "launch": DOTNET_TEST + ["--"] + FILTER}
    result = 1
    try:
        env = {**os.environ, "MSBUILDTERMINALLOGGER": "false"}
        discovery_cleanup_gaps = []
        status["discovery_exit"] = launch(DOTNET_TEST + ["--list-tests", "--"] + FILTER,
                                          scratch / "discovery.log", env, 45, discovery_cleanup_gaps)
        if discovery_cleanup_gaps:
            status["discovery_cleanup_gaps"] = discovery_cleanup_gaps
        discovery, truncated, invalid_encoding = retain_log(scratch / "discovery.log", evidence / "discovery.log")
        # MTP can emit "\x1b[32mDiscovered 1 tests.\n\x1b[m\n"; remove only styling for matching.
        lines = [line.strip() for line in ANSI_SGR.sub("", discovery).splitlines()]
        status["named_discovery"] = (
            status["discovery_exit"] == 0 and not (truncated or invalid_encoding) and lines.count(TEST_NAME) == 1
            and [line for line in lines if re.fullmatch(r"Discovered \d+ tests\.", line)] == ["Discovered 1 tests."]
        )
        if not status["named_discovery"]:
            status["gap"] = "discovery did not prove exactly one named test; not launched"
            return result
        env.update(DcpPublisher__DiagnosticsLogFolder=str(dcp_folder),
                   DcpPublisher__DiagnosticsLogLevel="debug", DcpPublisher__PreserveExecutableLogs="true")
        observer = DcpEvidence(dcp_folder, evidence, Path(os.environ.get("TMPDIR") or "/tmp"))
        status["launch"] += ["--report-trx", "--report-trx-filename", "factory.trx",
                             "--results-directory", "../pilot-scratch"]
        # Use an absolute results directory: test host cwd need not equal the launcher cwd.
        status["launcher_started"] = stamp()
        cleanup_gaps = []
        result = launch(status["launch"][:-1] + [str(scratch)], scratch / "launcher.log",
                        env, 180, cleanup_gaps, observer.observe)
        if cleanup_gaps:
            status["launcher_cleanup_gaps"] = cleanup_gaps
            observer.gaps.add("launcher process-group cleanup not confirmed")
        status["launcher_exit"] = result
        status["launcher_finished"] = stamp()
        launcher, truncated, invalid_encoding = None, False, False
        try:
            launcher, truncated, invalid_encoding = retain_log(scratch / "launcher.log", evidence / "launcher.log")
        except OSError as error:
            status["launcher_log_gap"] = redact(str(error))
        try:
            status["trx"] = retain_trx(scratch / "factory.trx", evidence / "factory.trx")
        except OSError as error:
            status["trx"] = {"error": redact(str(error))}
        try:
            status["diagnostic_evidence"] = observer.finish(launcher, truncated, invalid_encoding, status["trx"])
        except OSError as error:
            status["diagnostic_evidence"] = "incomplete"
            status["diagnostic_gap"] = redact(str(error))
        return result or (0 if not status["trx"].get("error") and status["trx"].get("outcome") == "Passed" else 1)
    except OSError as error:
        status["gap"] = redact(str(error))
        return result or 1
    finally:
        try:
            shutil.rmtree(scratch)
        except OSError as error:
            status["cleanup_gap"] = redact(str(error))
        try:
            (evidence / "result.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            print(f"Could not write the evidence receipt: {redact(str(error))}")


if __name__ == "__main__":
    raise SystemExit(main())
