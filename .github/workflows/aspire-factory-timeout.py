# Licensed to the .NET Foundation under one or more agreements.
# The .NET Foundation licenses this file to you under the MIT license.

"""One full incident project per runner; diagnostics observe only the factory fixture."""

import copy
import datetime
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from aspire_factory_timeout_overlay import INCIDENT, prepare, verify

TEST_CLASS = "Aspire.Hosting.Testing.Tests.TestingFactoryTests"
TEST_METHOD = "HttpClientGetTest"
TEST_NAME = f"{TEST_CLASS}.{TEST_METHOD}"
PROJECT = "tests/Aspire.Hosting.Testing.Tests/Aspire.Hosting.Testing.Tests.csproj"
MTP_ARGS = ["--ignore-exit-code", "8", "--crashdump", "--hangdump", "--hangdump-type", "none",
            "--hangdump-timeout", "10m", "--timeout", "20m"]
FILTER = ["--filter-not-trait", "quarantined=true", "--filter-not-trait", "outerloop=true"]
EXPECTED_EXECUTED = 159
LOG_LIMIT = 256 * 1024
POLL_INTERVAL = 0.2
READY_PROBE_INTERVAL = 5
OBSERVATION_LIMIT = 400
TERMINAL_RESERVE = 20
BANNER = "Application started."
DCP_EXE = re.compile(r"/mywebapp1-[a-z0-9]+")
# Other executables in the incident archive can start with an underscore.
DCP_RESOURCE_NAME = re.compile(r"/[A-Za-z0-9_][A-Za-z0-9_-]*")
DCP_START_MESSAGES = {"Starting Executable...": "starting_executable", "Starting process...": "starting_process"}
DCP_RAW_FIELDS = (("stdOutFile", "out", "raw_stdout_declared"), ("stdErrFile", "err", "raw_stderr_declared"))
DCP_MILESTONES = (*DCP_START_MESSAGES.values(), "run_running", "run_other", "https_backend",
                  *(milestone for _, _, milestone in DCP_RAW_FIELDS))
DCP_WINDOWS = ("before_test", "during_test", "after_test")
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d{1,7}))?(?:Z|[+-]\d{2}:?[0-5]\d)")
RAW_NAME = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}_(out|err)")


def test_command(results):
    # Primary source: incident run-tests.yml "Run tests (Linux/macOS)", verified
    # against upstream job 145455185245. Only artifact paths differ.
    return ["./dotnet.sh", "test", "--project", str(Path("incident", PROJECT).absolute()),
            "/p:ContinuousIntegrationBuild=true", "/p:TrxFileNamePrefix=Hosting.Testing",
            f"-bl:{results}/test.binlog", "--no-launch-profile", "--no-restore", "--no-build",
            "--", *MTP_ARGS, "--report-trx", "--results-directory", str(results), *FILTER]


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
        r"""(?im)(\b(?:authorization|proxy-authorization|cookie|set-cookie|"""
        r"""[A-Z0-9_]*(?:TOKEN|PASSWORD|SECRET|API_?KEY|CONNECTION_?STRING)[A-Z0-9_]*)["']?\s*[:=]).*$""",
        r"\1 [redacted]", text,
    )


def redact_values(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redact_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_values(item) for item in value]
    return value


def bounded_text(stream, limit=LOG_LIMIT):
    stream.seek(0, os.SEEK_END)
    truncated = stream.tell() > limit
    stream.seek(-limit, os.SEEK_END) if truncated else stream.seek(0)
    data = stream.read(limit)
    try:
        return data.decode("utf-8"), truncated, False
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace"), truncated, True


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


def capture_output(proc, output, cleanup_gaps):
    # Drain stdout continuously, retaining a bounded private tail, not an
    # ever-growing redirected file or free-form workflow output.
    tail = bytearray()

    def drain():
        try:
            while chunk := proc.stdout.read(8192):
                tail.extend(chunk)
                del tail[:-LOG_LIMIT]
        except OSError:
            cleanup_gaps.append("launcher output capture unavailable")

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    def finish_capture():
        reader.join(timeout=3)
        if reader.is_alive():
            cleanup_gaps.append("launcher output capture did not finish")
        else:
            proc.stdout.close()
        output.write_bytes(bytes(tail[-LOG_LIMIT:]))

    return finish_capture


def launch(args, output, env, timeout, cleanup_gaps, observe=None):
    proc = subprocess.Popen(args, cwd="incident", env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    finish_capture = capture_output(proc, output, cleanup_gaps)
    try:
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
    finally:
        finish_capture()


def run_stage(stage):
    private = Path("baseline-private").absolute()
    gaps = []
    env = dict(os.environ)
    if stage == "prerequisites":
        env["WSL_INTEROP"] = ""
        commands = [(["./dotnet.sh", "dev-certs", "https", "--trust"], (0, 4)),
                    (["docker", "info", "--format", "{{.ServerVersion}}"], (0,))]
        deadline = time.monotonic() + 210
    elif stage == "build":
        verify(private)
        project = str(Path("incident", PROJECT).absolute())
        if env.get("TEST_PROJECT") != project:
            raise ValueError("unexpected original build project")
        commands = [(["./build.sh", "-restore", "-ci", "-build", "-projects", project,
                     "/p:InstallBrowsersForPlaywright=false"], (0,))]
        deadline = time.monotonic() + 14 * 60 + 30
    else:
        raise ValueError("unsupported stage")
    for index, (command, accepted) in enumerate(commands):
        proc = subprocess.Popen(command, cwd="incident", env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        finish_capture = capture_output(proc, private / f"{stage}-{index}.log", gaps)
        try:
            try:
                result = proc.wait(timeout=max(1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                finish_process(proc, gaps)
                result = 124
        finally:
            finish_capture()
        # Do not kill successful build process groups: the original workload
        # can retain compiler servers. Only deadline failures trigger cleanup.
        if result not in accepted:
            if Path("evidence").is_dir():
                Path("evidence/result.json").write_text(json.dumps({
                    "schema": 2, "sample": "invalid_sample", "stage": stage,
                    "stage_exit": result if -128 <= result <= 255 else None}) + "\n")
            return result or 1
    return 0


def finalize_private():
    for value in ("baseline-private", "baseline-scratch", "incident/testresults"):
        path = Path(value)
        if path.exists():
            if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
                raise ValueError("private cleanup ownership unavailable")
            shutil.rmtree(path)


def proc_text(path, limit):
    with Path(path).open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("bounded proc input exceeded")
    return value.decode("ascii")


def process_status(pid):
    # Linux field 22 is starttime; comm can itself contain ')' characters.
    # https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html
    line = proc_text(f"/proc/{pid}/stat", 4096)
    fields = line.rsplit(") ", 1)[1].split()
    if (not line.startswith(f"{pid} (") or not re.fullmatch("[A-Za-z]", fields[0])
            or not fields[1].isdigit() or not fields[19].isdigit()):
        raise ValueError("unavailable process identity")
    return (pid, fields[19], int(fields[1])), fields[0]


def process_record(pid):
    record, state = process_status(pid)
    if state in ("Z", "X", "x"):
        raise ValueError("unavailable live process identity")
    return record


def bounded_entries(path, limit):
    with os.scandir(path) as entries:
        result = []
        for entry in entries:
            if len(result) == limit:
                raise ValueError("bounded proc directory exceeded")
            if not entry.name.isdigit():
                raise ValueError("unsupported proc directory entry")
            result.append(entry.name)
        return result


def listener_owner(pid, address, port, expected_root):
    """Positive-only direct listener attribution; unavailable or ambiguous is None."""
    try:
        root = process_record(pid)
        if root[:2] != expected_root:
            return None
        namespace = os.readlink(f"/proc/{pid}/ns/net")
        # /proc/PID/net/tcp* describes the namespace, NOT sockets owned by PID.
        # Require one exact listener inode, then find its owner through /fd.
        # Kernel x64 prints IPv4 and each IPv6 word in host byte order:
        # 127.0.0.1 -> 0100007F; ::1 -> ...01000000.
        # https://docs.kernel.org/networking/proc_net_tcp.html
        expected_hex = "0100007F" if address == "127.0.0.1" else "0" * 24 + "01000000"
        candidates = []
        for table in ("tcp", "tcp6"):
            for line in proc_text(f"/proc/{pid}/net/{table}", LOG_LIMIT).splitlines()[1:]:
                fields = line.split()
                if len(fields) < 10:
                    raise ValueError("unsupported TCP table record")
                host, local_port = fields[1].split(":")
                if fields[3] != "0A" or int(local_port, 16) != port:
                    continue
                relevant = (table == ("tcp" if address == "127.0.0.1" else "tcp6")
                            and host in (expected_hex, "0" * len(expected_hex)))
                if address == "127.0.0.1" and table == "tcp6":
                    # A wildcard/mapped IPv6 listener could also receive IPv4.
                    relevant |= host in ("0" * 32, "0" * 16 + "FFFF00000100007F")
                if relevant:
                    if not fields[9].isdigit() or fields[9] == "0":
                        return None
                    candidates.append((host, fields[9]))
        if len(candidates) != 1 or candidates[0][0] != expected_hex:
            return None
        inode = candidates[0][1]
        owners = []
        queue = [(root, (root,))]
        visited = set()
        while queue:
            current, chain = queue.pop(0)
            current_pid = current[0]
            if current_pid in visited or len(visited) >= 16 or len(chain) > 4:
                return None
            visited.add(current_pid)
            if os.readlink(f"/proc/{current_pid}/ns/net") != namespace:
                return None
            # socket:[12345] is an inode link, not a path to follow.
            # https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html
            sockets = {os.readlink(f"/proc/{current_pid}/fd/{fd}")
                       for fd in bounded_entries(f"/proc/{current_pid}/fd", 512)}
            if f"socket:[{inode}]" in sockets:
                if any(process_record(item[0]) != item for item in chain):
                    return None
                owners.append((root[:2], current[:2], inode, chain))
            # dotnet run may own the application as a child. These lists are
            # candidate discovery ONLY: live-child omissions cannot prove absence.
            # A positive owner must have a validated PPID/starttime chain above.
            # https://man7.org/linux/man-pages/man5/proc_tid_children.5.html
            children = set()
            for tid in bounded_entries(f"/proc/{current_pid}/task", 128):
                children.update(proc_text(f"/proc/{current_pid}/task/{tid}/children", 4096).split())
            if len(children) > 16 or any(not child.isdigit() for child in children):
                return None
            for child in sorted(children):
                child_record = process_record(int(child))
                if child_record[2] != current_pid:
                    return None
                queue.append((child_record, (*chain, child_record)))
        return owners[0] if len(owners) == 1 else None
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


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
        self.process_identity = None
        self.live_process = False
        self.probes = []
        self.last_probe = {}
        self.probe_after = 0
        self.matched_http_ready = False
        self.invalid = False
        self.observations = 0
        self.gaps = set()
        self.fixture = None
        self.closed = False
        self.fixture_end = None
        self.milestones = []
        self.milestone_executable = None
        self.milestone_ambiguous = False
        self.milestone_incomplete = False
        self.backend = None
        self.backend_invalid = False
        self.raw_samples = []
        self.last_raw_sample = {}
        self.status_summary = {}

    def can_record_observation(self, terminal=False):
        if self.observations >= OBSERVATION_LIMIT - (0 if terminal else TERMINAL_RESERVE):
            self.gaps.add("diagnostic observation limit reached")
            return False
        return True

    def record(self, kind, **data):
        if not self.can_record_observation(kind in ("summary", "raw_stream", "fixture_closed")):
            return False
        line = json.dumps({"observed": stamp(), "kind": kind, **data}) + "\n"
        if len(line.encode("utf-8")) > 4096:
            self.gaps.add("oversized diagnostic observation omitted")
            return False
        self.observations += 1
        # This trace is runner-private. Public output is projected once from
        # typed counters/status below, never from these arbitrary payloads.
        with (self.folder.parent / "readiness.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(line)
        return True

    def read_controller(self, live):
        # A unique, private folder is configured on the factory instance only.
        # Other tests also use "mywebapp1": never fall back to their controllers.
        marker = self.folder.parent / "fixture.json"
        if not marker.exists():
            return
        if marker.stat().st_size > 4096:
            raise ValueError("oversized fixture marker")
        value = json.loads(marker.read_text())
        if (not isinstance(value, dict) or value.get("entryPoint") != "Projects.TestingAppHost1_AppHost"
                or type(value.get("processId")) is not int
                or value["processId"] <= 0
                or not isinstance(value.get("instance"), str)
                or re.fullmatch("[0-9a-f]{32}", value["instance"]) is None
                or timestamp(value.get("observed")) is None):
            raise ValueError("invalid factory fixture marker")
        if self.fixture is not None and value != self.fixture:
            raise ValueError("factory fixture marker changed")
        if self.fixture is None:
            self.fixture = value
        logs = list(self.folder.glob("*-run-controllers-*.log"))
        if not logs:
            if self.controller is not None:
                raise ValueError("DCP controller log disappeared")
            return
        if len(logs) != 1 or (self.controller is not None and logs[0] != self.controller):
            self.milestone_ambiguous = True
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
                self.milestone_incomplete = True
                self.gaps.add("DCP controller log not fully captured")
            self.offset += len(complete) + len(newline)
            for line in complete.split(b"\n") if newline else ():
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    self.milestone_incomplete = True
                    self.gaps.add("unparseable DCP record")
                    continue
                if not isinstance(event, dict) or not isinstance(event.get("msg"), str):
                    self.milestone_incomplete = True
                    self.gaps.add("invalid DCP record")
                    continue
                self.accept(event)

    def note_milestone_executable(self, executable):
        # Distinct executable names across message types make the receipt
        # ambiguous, but must not change the existing probing/admission logic.
        if self.milestone_executable not in (None, executable):
            self.milestone_ambiguous = True
        self.milestone_executable = executable

    def note_milestone(self, milestone, observed):
        if observed is None or len(self.milestones) >= OBSERVATION_LIMIT:
            self.milestone_incomplete = True
            return
        self.milestones.append((milestone, observed))

    def accept(self, event):
        event_time = event.get("ts")
        observed = timestamp(event_time)
        if observed is None:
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
        start_milestone = DCP_START_MESSAGES.get(event.get("msg"))
        if start_milestone or event.get("msg") == "Executable run changed":
            if isinstance(executable, str) and DCP_EXE.fullmatch(executable):
                self.note_milestone_executable(executable)
                if start_milestone:
                    self.note_milestone(start_milestone, observed)
            elif (not isinstance(executable, str) or not DCP_RESOURCE_NAME.fullmatch(executable)
                  or executable == "/mywebapp1" or executable.startswith("/mywebapp1-")):
                self.milestone_incomplete = True
        if event.get("msg") == "New Endpoint(s) created" and event.get("ServiceName") == "mywebapp1-https":
            if isinstance(executable, str) and DCP_EXE.fullmatch(executable):
                self.note_milestone_executable(executable)
            # Exact incident shape, distinct from proxy/listener/Config=[] records:
            # "['/mywebapp1-qruykvws-u543gs6nm8 (Service: /mywebapp1-https, Address: localhost, Port: 28765)']"
            endpoint = re.fullmatch(
                r"\['/([a-z0-9-]+) \(Service: /mywebapp1-https, "
                r"Address: (localhost|127\.0\.0\.1|::1), Port: ([0-9]{1,5})\)'\]",
                str(event.get("Endpoints")))
            if (not isinstance(executable, str) or not DCP_EXE.fullmatch(executable)
                    or event.get("Workload") != executable or endpoint is None
                    or not endpoint[1].startswith(executable.lstrip("/") + "-")
                    or not 0 < int(endpoint[3]) <= 65535 or event_time is None):
                self.backend_invalid = True
                self.gaps.add("direct HTTPS backend linkage unavailable")
                return
            backend = (executable, endpoint[2], int(endpoint[3]))
            self.note_milestone("https_backend", observed)
            if self.backend not in (None, backend):
                self.backend_invalid = True
                self.gaps.add("direct HTTPS backend linkage changed")
                return
            self.backend = backend
            self.record("dcp_backend", resource=executable, event_time=event_time, port=backend[2])
        if event.get("msg") != "Executable run changed" or not str(executable).startswith("/mywebapp1-"):
            return
        if not DCP_EXE.fullmatch(executable):
            self.gaps.add("unsupported mywebapp1 executable name")
            return
        if self.executable not in (None, executable):
            self.milestone_ambiguous = True
            raise ValueError("ambiguous mywebapp1 executable")
        self.executable = executable
        if event_time is None:
            self.gaps.add("invalid executable event timestamp")
        # CurrentRunInfo is a string, e.g. {exeState=Running, pid=123, ..., stdOutFile=/.../UUID_out, ...}.
        info = str(event.get("CurrentRunInfo"))
        run = re.search(r"\{exeState=([A-Za-z]+), pid=([0-9]{1,10}|\(null\)),", info)
        if not run:
            self.milestone_incomplete = True
            self.gaps.add("unsupported CurrentRunInfo format")
            self.run = {}
            return
        self.run = {"state": run[1], "pid": int(run[2]) if run[2].isdigit() else None}
        self.record("dcp_executable", resource=executable, event_time=event_time, **self.run)
        if run.start() != 0 or (run[1] == "Running" and not self.run["pid"]):
            self.milestone_incomplete = True
        else:
            self.note_milestone("run_running" if run[1] == "Running" else "run_other", observed)
        if self.run["state"] == "Running":
            if not self.run["pid"]:
                self.gaps.add("missing PID for running mywebapp1 executable")
                return
            if self.running_pid not in (None, self.run["pid"]):
                self.milestone_ambiguous = True
                raise ValueError("ambiguous mywebapp1 process run")
            if self.running_pid is None:
                # DCP can report Running just before xUnit enters the test method.
                self.probe_after = time.monotonic() + POLL_INTERVAL
            self.running_pid = self.run["pid"]
        for field, stream_name, milestone in DCP_RAW_FIELDS:
            value = re.search(rf", {field}=([^,]+),", info)
            if value is None and run[1] == "Running":
                self.milestone_incomplete = True
            if value and value[1] not in ("(empty)", "(null)"):
                if stream_name in self.raw and self.raw[stream_name] != value[1]:
                    self.milestone_ambiguous = True
                    raise ValueError("ambiguous mywebapp1 raw stream path")
                self.raw[stream_name] = value[1]
                if run.start() == 0:
                    self.note_milestone(milestone, observed)

    def collect(self, live):
        if self.closed:
            return
        self.read_controller(live)
        ended = self.folder.parent / "fixture-ended.json"
        if ended.exists():
            if ended.stat().st_size > 4096:
                raise ValueError("oversized fixture shutdown marker")
            terminal = json.loads(ended.read_text())
            if (self.fixture is None or not isinstance(terminal, dict)
                    or any(terminal.get(key) != self.fixture[key] for key in ("entryPoint", "processId", "instance"))
                    or timestamp(terminal.get("observed")) is None
                    or timestamp(terminal["observed"]) < timestamp(self.fixture["observed"])):
                raise ValueError("invalid fixture shutdown marker")
            # Consume final source/raw evidence once, then freeze the fixture.
            # The remaining full-project workload must not exhaust its budget.
            self.read_controller(False)
            live = False
            self.closed = True
            self.fixture_end = timestamp(terminal["observed"])
            self.record("fixture_closed", observed_shutdown=terminal["observed"])
        ports = {port for _, port in self.endpoints}
        if len(ports) > 1:
            self.gaps.add("ambiguous HTTPS proxy port")
        for kind, value in self.raw.items():
            snapshot, text = raw_snapshot(value, kind, self.temp_root)
            if text is not None:
                if snapshot["tail_truncated"] or snapshot["invalid_encoding"]:
                    self.gaps.add(f"raw {kind} contains truncated or invalid text")
                log = self.folder.parent / f"mywebapp1-{kind}.log"
                log.write_text(("[truncated: showing tail]\n" if snapshot["tail_truncated"] else "") + text,
                               encoding="utf-8")
                self.captured[kind] = {"observed": stamp(), **snapshot}
                # A stable tail is one observation, not one per second for the
                # rest of an eight-minute suite. Final records have reserved capacity.
                if live and (snapshot, text) != self.last_raw_sample.get(kind):
                    sample = {"stream": kind, "sampled": stamp(), **snapshot}
                    if self.record("raw_sample", **sample):
                        self.raw_samples.append(sample)
                    self.last_raw_sample[kind] = (snapshot.copy(), text)
            if not live:
                if snapshot["state"] != "captured":
                    self.gaps.add(f"final raw {kind} stream {snapshot['state']}")
                self.record("raw_stream", stream=kind, final=snapshot, retained=self.captured.get(kind))
        if not live:
            return
        self.live_process = False
        if self.run.get("state") == "Running" and (pid := self.run.get("pid")):
            try:
                # Linux /proc/<pid>/stat starts with "pid (comm) state"; comm can contain ')'.
                # Field 22 (starttime) is index 19 after pid/comm and guards PID reuse.
                # https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html
                identity, process_state = process_status(pid)
                _, start_ticks, _ = identity
                if self.process_identity not in (None, (pid, start_ticks)):
                    raise ValueError("target executable PID was reused")
                self.process_identity = (pid, start_ticks)
                self.process_sampled = True
                self.live_process = process_state not in ("Z", "X", "x")
            except (OSError, IndexError, UnicodeError):
                process_state = "unavailable"
            if (pid, process_state) != self.last_proc:
                self.record("process_state", pid=pid, linux_stat_state=process_state)
                self.last_proc = (pid, process_state)
        if len(ports) == 1 and not self.backend_invalid:
            self.probe_endpoints()

    def probe_endpoints(self):
        pid = self.run.get("pid") if self.run.get("state") == "Running" else None
        if (not pid or not self.live_process or self.process_identity is None
                or self.backend is None or self.backend_invalid
                or self.backend[0] != self.executable
                or time.monotonic() < self.probe_after):
            return
        for address, _ in sorted(self.endpoints):  # IPv4 first, without excluding IPv6.
            if self.backend[1] not in ("localhost", address):
                continue
            port = self.backend[2]
            # A setup-time 200 can precede the TRX window. Keep sampling sparsely
            # after readiness, with no delay for an address we haven't tried yet.
            interval = READY_PROBE_INTERVAL if self.matched_http_ready else 1
            last_probe = self.last_probe.get(address)
            if last_probe is not None and time.monotonic() < last_probe + interval:
                continue
            if not self.can_record_observation():
                return
            self.last_probe[address] = time.monotonic()
            before = listener_owner(pid, address, port, self.process_identity)
            if before is None:
                self.record("listener_linkage", address=address, state="unknown")
                continue
            started = stamp()
            try:
                observation = probe(address, port)
            except (OSError, subprocess.TimeoutExpired) as error:
                self.gaps.add(f"HTTPS probe tool error: {type(error).__name__}")
                observation = {"started": started, "finished": stamp(), "address": address, "port": port,
                               "error": type(error).__name__, "http_200_nonempty_array": False}
            after = listener_owner(pid, address, port, self.process_identity)
            observation["dcp_running_pid_at_probe"] = pid
            observation["attributable"] = before == after
            observation["listener_pid"] = before[1][0]
            observation["linux_process_start_ticks"] = before[1][1]
            observation["listener_before"] = before
            observation["listener_after"] = after
            self.matched_http_ready |= observation["http_200_nonempty_array"] and observation["attributable"]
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
            self.milestone_incomplete = True
            self.gaps.add(f"{type(error).__name__}: {redact(str(error))}")

    def correlate_probes(self, trx):
        start, end = timestamp(trx.get("startTime")), timestamp(trx.get("endTime"))
        exact_window = not trx.get("error") and start is not None and end is not None and start < end
        by_address = {address: {"attempts_by_window": {}, "first_success_by_window": {},
                               "in_window_state": "not_sampled"} for address, _ in self.endpoints}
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
                "first_success_by_window": {}, "in_window_state": "not_sampled"})
            attempts = address["attempts_by_window"]
            attempts[window] = attempts.get(window, 0) + 1
            # A later-read reassignment/ambiguity can overlap a cached probe.
            # Invalidate this unique backend's positives rather than infer ordering.
            success = (observation.get("curl_exit") == 0 and observation.get("status") == 200
                       and observation["http_200_nonempty_array"] and observation.get("attributable") is True
                       and not self.backend_invalid)
            if success:
                address["first_success_by_window"].setdefault(window, observation)
            if window == "during_test":
                if success:
                    correlated_in_test = True
                    address["in_window_state"] = "confirmed_attributable_response"
                    address.setdefault("first_success_during_test_with_running_pid", observation)
                elif address["in_window_state"] == "not_sampled":
                    address["in_window_state"] = "transport_indeterminate"
        return by_address, correlated_in_test

    def summarize_milestones(self, trx):
        if self.milestone_ambiguous or self.invalid:
            return {"scope": "ambiguous" if self.milestone_ambiguous else "invalid", "windows": {}}
        fixture_start = timestamp(self.fixture.get("observed")) if self.fixture else None
        start, end = timestamp(trx.get("startTime")), timestamp(trx.get("endTime"))
        if (fixture_start is None or trx.get("error") or start is None or end is None or start >= end
                or fixture_start > end or (self.fixture_end is not None and self.fixture_end < start)):
            return {"scope": "incomplete", "windows": {}}
        complete = self.closed and self.offset and not self.milestone_incomplete and not self.backend_invalid
        windows = {}
        # Timestamp the record, not when the collector reads it. An after-test
        # lifecycle record must not replace a Running record from the window.
        for milestone, observed in self.milestones:
            if observed < fixture_start or (self.fixture_end is not None and observed > self.fixture_end):
                complete = False
                continue
            if milestone == "https_backend" and self.backend_invalid:
                continue
            window = "before_test" if observed < start else "after_test" if observed > end else "during_test"
            windows.setdefault(milestone, set()).add(window)
        return {"scope": "verified" if complete else "incomplete", "windows": {
            milestone: [window for window in DCP_WINDOWS if window in observed]
            for milestone, observed in windows.items()}}

    def finish(self, forwarded, truncated, invalid_encoding, trx):
        self.observe(live=False)
        https_by_address, correlated_in_test = self.correlate_probes(trx)
        start, end = timestamp(trx.get("startTime")), timestamp(trx.get("endTime"))
        raw_during_test = {
            sample["stream"] for sample in self.raw_samples
            if start is not None and end is not None and start <= timestamp(sample["sampled"]) <= end
        }
        for present, reason in (
            (self.controller, "no DCP controller log observed"),
            (self.offset, "no complete DCP controller record observed"),
            (not trx.get("error"), "exact TRX result or test window unavailable"),
            (self.fixture, "unique factory fixture marker unavailable"),
            (forwarded is not None and not forwarded.get("error"), "sink trace unavailable or incomplete"),
            (not truncated and not invalid_encoding, "sink trace contains truncated or invalid text"),
        ):
            if not present:
                self.gaps.add(reason)
        # Negative/absent raw or sink observations cannot establish subscriber
        # delivery or app unavailability. An independently attributable positive
        # response is useful even when those diagnostic lanes are incomplete.
        evidence_state = "incomplete"
        if correlated_in_test and not self.invalid and self.fixture and not trx.get("error"):
            evidence_state = "confirmed_in_window_response"
        self.status_summary = {
            "diagnostic_evidence": evidence_state,
            "fixture_observed": self.fixture is not None,
            "fixture_shutdown_observed": self.closed,
            "scope_verified": not self.invalid and self.fixture is not None,
            "capture_limited": "diagnostic observation limit reached" in self.gaps,
            "raw_streams_observed": sorted(self.captured),
            "raw_streams_sampled_during_test": sorted(raw_during_test),
            "dcp_milestones": self.summarize_milestones(trx),
            "https_by_address": https_by_address,
            "sink": forwarded,
            "gap_count": len(self.gaps),
        }
        self.record("summary", evidence_state=evidence_state, controller=self.controller.name if self.controller else None,
                    resource=self.executable, test_start=trx.get("startTime"), test_end=trx.get("endTime"),
                    https_by_address=https_by_address, probe_attempts=len(self.probes),
                    forwarded=forwarded,
                    gaps=sorted(self.gaps))
        return evidence_state


def retain_trx(source, target):
    if not source.is_file() or source.stat().st_size > 64 * 1024 * 1024:
        return {"error": "TRX missing or oversized"}
    try:
        tree = ET.parse(source)
    except (ET.ParseError, LookupError, ValueError):
        return {"error": "TRX is malformed"}
    root = tree.getroot()
    definitions = root.findall("./{*}TestDefinitions/{*}UnitTest")
    results = root.findall("./{*}Results/{*}UnitTestResult")
    counters = root.find("./{*}ResultSummary/{*}Counters")
    details = {"project_counters": dict(counters.attrib) if counters is not None else {},
               "project_result_rows": len(results)}
    named = [node for node in results if node.get("testName") == TEST_NAME]
    if len(named) != 1 or counters is None:
        return {**details, "error": "TRX does not contain exactly one literal target result and project counters"}
    result = named[0]
    linked = [node for node in definitions if node.get("id") == result.get("testId")]
    if len(linked) != 1:
        return {**details, "error": "TRX target definition link is missing or ambiguous"}
    definition = linked[0]
    method, execution = definition.find("{*}TestMethod"), definition.find("{*}Execution")
    if (method is None or method.get("className") != TEST_CLASS or method.get("name") != TEST_METHOD
            or result.get("testName") != TEST_NAME or result.get("outcome") not in ("Passed", "Failed")
            or not definition.get("id") or result.get("testId") != definition.get("id")
            or execution is None or not execution.get("id") or result.get("executionId") != execution.get("id")
            or sum(node.get("executionId") == result.get("executionId") for node in results) != 1):
        return {**details, "error": "TRX target is skipped, mismatched, or not a single execution"}
    try:
        executed = sum(node.get("outcome") in ("Passed", "Failed") for node in results)
        if (int(counters.get("executed", "-1")) != EXPECTED_EXECUTED or executed != EXPECTED_EXECUTED
                or int(counters.get("total", "-1")) != len(results)
                or int(counters.get("passed", "-1")) != sum(node.get("outcome") == "Passed" for node in results)
                or int(counters.get("failed", "-1")) != sum(node.get("outcome") == "Failed" for node in results)):
            details["error"] = "regular incident project workload not established (expected 159 executed)"
    except ValueError:
        details["error"] = "invalid full-project TRX counters"
    # Keep one linked target, not the multi-MB full-project stdout or other tests'
    # potentially sensitive diagnostics. Full-project counters remain explicitly labeled.
    reduced = ET.Element(root.tag, root.attrib)
    namespace = root.tag.rpartition("}")[0] + "}" if "}" in root.tag else ""
    for section, node in (("Results", result), ("TestDefinitions", definition), ("ResultSummary", counters)):
        container = ET.SubElement(reduced, namespace + section)
        container.append(copy.deepcopy(node))
    for node in reduced.iter():
        for key, value in list(node.attrib.items()):
            node.set(key, redact(value))
        if node.text:
            node.text = redact(node.text)
    serialized = ET.tostring(reduced, encoding="utf-8", xml_declaration=True)
    if len(serialized) > LOG_LIMIT:
        return {**details, "error": "reduced target TRX exceeds retention limit"}
    target.write_bytes(serialized)
    details.update({key: result.get(key) for key in ("testName", "outcome", "startTime", "endTime", "duration")})
    message = result.findtext("./{*}Output/{*}ErrorInfo/{*}Message") or ""
    stack = result.findtext("./{*}Output/{*}ErrorInfo/{*}StackTrace") or ""
    details["original_banner_timeout"] = (
        result.get("outcome") == "Failed"
        and message.strip() == "System.TimeoutException : The operation has timed out."
        and re.search(r"TestingFactoryTests\.HttpClientGetTest\(\) in [^\r\n]*TestingFactoryTests\.cs:line 53(?:\r?\n|$)", stack)
        is not None
    )
    start, end = timestamp(details["startTime"]), timestamp(details["endTime"])
    if start is None or end is None or start >= end:
        details["error"] = "TRX test timestamps are missing, invalid, or out of order"
    return details


def retain_forwarded(source, target, trx):
    if not source.is_file():
        return {"error": "sink trace missing or exceeds bounded overlay output", "failure_reason": "missing"}, False, False
    if source.stat().st_size > 80 * 1024:
        return {"error": "sink trace missing or exceeds bounded overlay output", "failure_reason": "oversized"}, False, False
    with source.open("rb") as stream:
        text, truncated, invalid = bounded_text(stream, 80 * 1024)

    def failure(reason):
        # Preserve the parser's admission checks. A truncated bounded read can
        # also fail a later parse or lifetime check; keep the upstream reason.
        return {"error": "sink trace unavailable or incomplete",
                "failure_reason": "truncated" if truncated else "malformed" if invalid else reason}, truncated, invalid

    try:
        events = [json.loads(line) for line in text.splitlines()]
    except (ValueError, RecursionError):
        return failure("malformed")
    if any(not isinstance(event, dict) or not isinstance(event.get("kind"), str)
           or event.get("content") is not None and not isinstance(event["content"], str) for event in events):
        return failure("malformed")
    start, end = timestamp(trx.get("startTime")), timestamp(trx.get("endTime"))
    if not start or not end or start >= end:
        return failure("test_window_unavailable")
    if any(event.get("truncated") for event in events):
        return failure("truncated")
    if (not events or events[0].get("kind") != "provider_opened"
            or events[0].get("content") != "mywebapp1"
            or sum(event["kind"] == "provider_opened" for event in events) != 1):
        return failure("invalid_open")
    if events[-1]["kind"] != "provider_closed" or sum(event["kind"] == "provider_closed" for event in events) != 1:
        return failure("invalid_close")
    observed_times = [timestamp(event.get("observed")) for event in events]
    if (None in observed_times
            or any(event["kind"] not in ("provider_opened", "line", "provider_closed") for event in events)):
        return failure("malformed")
    if observed_times != sorted(observed_times):
        return failure("invalid_order")
    in_window = [event for event, observed in zip(events, observed_times) if start <= observed <= end]
    for event in events:
        if isinstance(event.get("content"), str):
            event["content"] = redact(event["content"])
    target.write_text("".join(json.dumps(event) + "\n" for event in events))
    positive = any(event["kind"] == "line" and BANNER in (event.get("content") or "") for event in in_window)
    return {"records": len(events), "records_during_test": len(in_window),
            "provider_lifetime_spans_test": timestamp(events[0]["observed"]) <= start
                and timestamp(events[-1]["observed"]) >= end,
            "banner_delivery": "positive_sink_observation" if positive else "inconclusive",
            "forwarder_subscription": None, "waiter_subscription": None,
            "banner_observed_during_test": any(
                event["kind"] == "line" and BANNER in (event.get("content") or "") for event in in_window),
            "banner_observed_before_test": any(
                event["kind"] == "line" and BANNER in (event.get("content") or "")
                and timestamp(event["observed"]) < start for event in events)}, truncated, invalid


def classify(trx):
    if trx.get("error") or trx.get("outcome") not in ("Passed", "Failed"):
        return "invalid_sample"
    if trx.get("outcome") == "Passed":
        return "target_passed"
    return "reproduced_banner_timeout" if trx.get("original_banner_timeout") else "unrelated_target_failure"


def public_number(value, maximum=1000000):
    if isinstance(value, str) and re.fullmatch("[0-9]{1,20}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def public_time(value):
    return value if timestamp(value) is not None else None


def public_listener(value):
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return None
    root, owner, inode, chain = value
    if (not isinstance(chain, (tuple, list)) or not 1 <= len(chain) <= 4
            or any(not isinstance(item, (tuple, list)) or len(item) != 3 for item in chain)
            or any(not isinstance(item, (tuple, list)) or len(item) != 2 for item in (root, owner))):
        return None
    result = {"root_pid": public_number(root[0], 2147483647),
              "root_start_ticks": public_number(root[1], 2**64 - 1),
              "listener_pid": public_number(owner[0], 2147483647),
              "listener_start_ticks": public_number(owner[1], 2**64 - 1),
              "socket_inode": public_number(inode, 2**64 - 1),
              "ancestry": [[public_number(item[0], 2147483647), public_number(item[1], 2**64 - 1),
                            public_number(item[2], 2147483647)] for item in chain]}
    return result if all(result[key] is not None for key in result if key != "ancestry") and all(
        item is not None for row in result["ancestry"] for item in row) else None


def public_milestones(summary):
    data = summary.get("dcp_milestones")
    if not isinstance(data, dict):
        return {"scope": "incomplete", "windows": {}}
    scope = data.get("scope")
    if scope in ("invalid", "ambiguous"):
        return {"scope": scope, "windows": {}}
    windows = data.get("windows")
    if summary.get("scope_verified") is not True or scope not in ("verified", "incomplete") or not isinstance(windows, dict):
        return {"scope": "incomplete", "windows": {}}
    return {"scope": scope, "windows": {
        milestone: retained for milestone in DCP_MILESTONES
        if isinstance(values := windows.get(milestone), list)
        and (retained := [window for window in DCP_WINDOWS if window in values])}}


def public_diagnostics(summary):
    # No recursive copying/redaction: unknown keys, messages, paths, payloads and
    # arbitrary marker fields are excluded even if they look like safe text.
    summary = summary if isinstance(summary, dict) else {}
    addresses = summary.get("https_by_address", {})
    retained = {}
    for address, family in (("127.0.0.1", "ipv4_loopback"), ("::1", "ipv6_loopback")):
        data = addresses.get(address, {}) if isinstance(addresses, dict) else {}
        state = data.get("in_window_state")
        windows = data.get("attempts_by_window", {})
        item = {"in_window_state": state if state in (
                    "confirmed_attributable_response", "transport_indeterminate", "not_sampled") else "not_sampled",
                "attempts_by_window": {window: public_number(windows.get(window), OBSERVATION_LIMIT)
                    for window in ("before_test", "during_test", "after_test", "overlaps_test_boundary", "unknown")
                    if isinstance(windows, dict) and public_number(windows.get(window), OBSERVATION_LIMIT) is not None}}
        if summary.get("scope_verified") is not True:
            item["in_window_state"] = "transport_indeterminate" if item["attempts_by_window"].get("during_test") else "not_sampled"
        positives = data.get("first_success_by_window", {})
        if isinstance(positives, dict) and summary.get("scope_verified") is True:
            # Keep one attributable control per address even for a fast test
            # whose TRX window contains no probe. Prefer in-window evidence, but
            # never let a before/after control change the in-window state.
            for window in ("during_test", "before_test", "after_test", "overlaps_test_boundary"):
                positive = positives.get(window)
                if not isinstance(positive, dict):
                    continue
                before = public_listener(positive.get("listener_before"))
                after = public_listener(positive.get("listener_after"))
                port = public_number(positive.get("port"), 65535)
                started, finished = public_time(positive.get("started")), public_time(positive.get("finished"))
                if (before is None or before != after or not port or started is None or finished is None
                        or timestamp(started) > timestamp(finished)
                        or positive.get("attributable") is not True
                        or positive.get("curl_exit") != 0 or positive.get("status") != 200
                        or positive.get("http_200_nonempty_array") is not True):
                    continue
                item["first_confirmed_response"] = {
                    "window": window, "started": started, "finished": finished, "port": port, "status": 200,
                    "listener_before": before, "listener_after": after}
                break
        retained[family] = item
    sink = summary.get("sink")
    sink = sink if isinstance(sink, dict) else {}
    available = not sink.get("error") and bool(sink)
    reason = sink.get("failure_reason")
    return {"schema": 2, "fixture_observed": summary.get("fixture_observed") is True,
            "scope_verified": summary.get("scope_verified") is True,
            "fixture_shutdown_observed": summary.get("fixture_shutdown_observed") is True,
            "capture_limited": summary.get("capture_limited") is True,
            "gap_count": public_number(summary.get("gap_count")),
            "raw_streams_observed": [kind for kind in ("out", "err")
                                    if kind in summary.get("raw_streams_observed", [])],
            "raw_streams_sampled_during_test": [kind for kind in ("out", "err")
                                             if kind in summary.get("raw_streams_sampled_during_test", [])],
            "dcp_milestones": public_milestones(summary),
            "https_by_address": retained,
            "sink": {"available": available,
                     "failure_reason": None if available else reason if reason in (
                         "missing", "oversized", "malformed", "truncated", "invalid_open",
                         "invalid_close", "invalid_order", "test_window_unavailable") else "unknown",
                     "provider_lifetime_spans_test": sink.get("provider_lifetime_spans_test") is True,
                     "records": public_number(sink.get("records"), 258),
                     "records_during_test": public_number(sink.get("records_during_test"), 258),
                     "banner_observed_during_test": sink.get("banner_observed_during_test") is True,
                     "banner_delivery": "positive_sink_observation"
                         if sink.get("banner_delivery") == "positive_sink_observation" else "inconclusive",
                     "forwarder_subscription": None, "waiter_subscription": None}}


def public_receipt(status):
    trx = status.get("trx", {})
    counters = trx.get("project_counters", {})
    sample = status.get("sample")
    diagnostic = status.get("diagnostic_evidence")
    stage = status.get("stage")
    return {"schema": 2, "incident": INCIDENT, "method": TEST_NAME, "iterations_per_runner": 1,
            "runner_index": public_number(status.get("runner_index"), 250),
            "sample": sample if sample in ("invalid_sample", "target_passed", "reproduced_banner_timeout",
                                           "unrelated_target_failure") else "invalid_sample",
            "launcher_exit": status.get("launcher_exit") if type(status.get("launcher_exit")) is int
                and -128 <= status["launcher_exit"] <= 255 else None,
            "source_identity_verified": status.get("source_identity_verified") is True
                and not status.get("identity_gap"),
            "private_cleanup_complete": status.get("private_cleanup_complete") is True,
            "stage": stage if stage in ("admission", "test_run", "finalization") else "admission",
            "target_outcome": trx.get("outcome") if trx.get("outcome") in ("Passed", "Failed") else None,
            "original_banner_timeout": trx.get("original_banner_timeout") is True,
            "test_start": public_time(trx.get("startTime")), "test_end": public_time(trx.get("endTime")),
            "project_counters": {key: public_number(counters.get(key)) for key in ("total", "executed", "passed", "failed")},
            "project_result_rows": public_number(trx.get("project_result_rows")),
            "diagnostic_evidence": diagnostic if diagnostic == "confirmed_in_window_response" else "incomplete"}


def main():
    evidence = Path("evidence").absolute()
    private = Path("baseline-private").absolute()
    scratch = Path("baseline-scratch").absolute()
    status = {"method": TEST_NAME, "incident": INCIDENT, "iterations_per_runner": 1,
              "runner_index": os.environ.get("BASELINE_RUNNER_INDEX"), "sample": "invalid_sample",
              "stage": "admission"}
    result = 1
    owned_scratch = False
    try:
        verify(private)
        status["source_identity_verified"] = True
        if (not scratch.is_dir() or scratch.is_symlink() or not (scratch / "dcp").is_dir()
                or scratch.stat().st_uid != os.getuid()):
            raise ValueError("prepared diagnostic scratch directory is unavailable or unsafe")
        owned_scratch = True
        results = Path("incident/testresults").absolute()
        results.mkdir(exist_ok=True)
        if list(results.glob("*.trx")):
            raise ValueError("stale project TRX exists before the single launch")
        status["launch"] = test_command(results)
        status["stage"] = "test_run"
        env = {**os.environ, "MSBUILDTERMINALLOGGER": "false"}
        env["FACTORY_TIMEOUT_DIAGNOSTICS"] = str(scratch)
        observer = DcpEvidence(scratch / "dcp", evidence, Path(os.environ.get("TMPDIR") or "/tmp"))
        status["launcher_started"] = stamp()
        cleanup_gaps = []
        heartbeat_gaps = []
        # Preserve the incident's 20m MTP session timeout, plus bounded launcher
        # shutdown overhead. A 180s wrapper would change the original workload.
        heartbeat = subprocess.Popen(
            ["./dotnet.sh", str(Path("incident/tools/scripts/Heartbeat.cs").absolute()), "60"],
            cwd="incident", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        finish_heartbeat_capture = capture_output(heartbeat, scratch / "heartbeat.log", heartbeat_gaps)
        try:
            result = launch(status["launch"], scratch / "launcher.log", env, 25 * 60, cleanup_gaps, observer.observe)
        finally:
            finish_process(heartbeat, heartbeat_gaps)
            finish_heartbeat_capture()
        if heartbeat_gaps:
            status["heartbeat_cleanup_gaps"] = heartbeat_gaps
            observer.gaps.add("heartbeat process-group cleanup not confirmed")
        if cleanup_gaps:
            status["launcher_cleanup_gaps"] = cleanup_gaps
            observer.gaps.add("launcher process-group cleanup not confirmed")
        status["launcher_exit"] = result
        status["launcher_finished"] = stamp()
        status["stage"] = "finalization"
        try:
            verify(private)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            status["identity_gap"] = redact(str(error))
            observer.invalid = True
            observer.gaps.add("source or overlay identity changed during the project execution")
        try:
            files = list(results.glob("*.trx"))
            status["trx"] = (retain_trx(files[0], scratch / "target.trx") if len(files) == 1 else
                             {"error": "expected exactly one full-project TRX"})
        except OSError as error:
            status["trx"] = {"error": redact(str(error))}
        status["sample"] = classify(status["trx"])
        if status.get("identity_gap"):
            status["sample"] = "invalid_sample"
        forwarded, truncated, invalid_encoding = retain_forwarded(
            scratch / "forwarded.jsonl", scratch / "retained-sink.jsonl", status["trx"])
        try:
            status["diagnostic_evidence"] = observer.finish(forwarded, truncated, invalid_encoding, status["trx"])
            status["diagnostics"] = observer.status_summary
        except OSError as error:
            status["diagnostic_evidence"] = "incomplete"
            status["diagnostic_gap"] = redact(str(error))
        return result or (0 if status["sample"] == "target_passed" else 1)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        status["gap"] = redact(str(error))
        return result or 1
    finally:
        if owned_scratch:
            # Generated project results are inputs, never public artifacts.
            # Do not touch an unverified/unowned checkout on prelaunch rejection.
            status["private_cleanup_complete"] = True
            for path in (scratch, Path("incident/testresults"), private):
                try:
                    if path.exists():
                        shutil.rmtree(path)
                except OSError:
                    status["cleanup_gap"] = "private evidence cleanup incomplete"
                    status["private_cleanup_complete"] = False
        try:
            (evidence / "result.json").write_text(json.dumps(public_receipt(status), indent=2) + "\n", encoding="utf-8")
            (evidence / "status.json").write_text(json.dumps(public_diagnostics(status.get("diagnostics")), indent=2) + "\n",
                                                 encoding="utf-8")
        except OSError:
            print("Baseline receipt unavailable", file=sys.stderr)


if __name__ == "__main__":
    if sys.argv[1:] == ["--prepare"]:
        try:
            receipt = prepare(Path("baseline-private"), Path("baseline-scratch").absolute())
            (Path("evidence") / "overlay.json").write_text(json.dumps(receipt, indent=2) + "\n")
        except Exception:
            raise SystemExit("Baseline preparation failed")
    elif len(sys.argv) == 3 and sys.argv[1] == "--stage" and sys.argv[2] in ("prerequisites", "build"):
        try:
            raise SystemExit(run_stage(sys.argv[2]))
        except Exception:
            raise SystemExit("Baseline stage failed")
    elif sys.argv[1:] == ["--finalize"]:
        try:
            finalize_private()
        except Exception:
            raise SystemExit("Baseline private cleanup failed")
    elif sys.argv[1:]:
        raise SystemExit("Unsupported baseline operation")
    else:
        try:
            raise SystemExit(main())
        except Exception:
            # Unanticipated diagnostic exceptions must not publish a traceback or
            # payload. main's finally retains the allowlisted receipt when possible.
            raise SystemExit("Baseline run failed")
