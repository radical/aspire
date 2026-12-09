# Licensed to the .NET Foundation under one or more agreements.
# The .NET Foundation licenses this file to you under the MIT license.

"""Offline contract tests. These do not execute Aspire or establish efficacy."""

import ast
import copy
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import unittest
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import aspire_factory_timeout_overlay as overlay

SPEC = importlib.util.spec_from_file_location("collector", Path(__file__).with_name("aspire-factory-timeout.py"))
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)
ROOT = Path(__file__).resolve().parents[2]
START = "2026-12-05T00:09:35.9666336+00:00"
END = "2026-12-05T00:10:35.9766633+00:00"


def project_trx(outcome="Passed", count=159):
    root = ET.Element("TestRun")
    results = ET.SubElement(root, "Results")
    definitions = ET.SubElement(root, "TestDefinitions")
    for index in range(count):
        name = collector.TEST_NAME if index == 0 else f"Other.Case{index}"
        test_id, execution_id = f"test-{index}", f"execution-{index}"
        row = ET.SubElement(results, "UnitTestResult", testName=name, testId=test_id,
                            executionId=execution_id, startTime=START, endTime=END,
                            outcome=outcome if index == 0 else "Passed")
        definition = ET.SubElement(definitions, "UnitTest", id=test_id)
        ET.SubElement(definition, "Execution", id=execution_id)
        ET.SubElement(definition, "TestMethod", className=collector.TEST_CLASS if index == 0 else "Other",
                      name=collector.TEST_METHOD if index == 0 else f"Case{index}")
        if index == 0 and outcome == "Failed":
            error = ET.SubElement(ET.SubElement(row, "Output"), "ErrorInfo")
            ET.SubElement(error, "Message").text = "System.TimeoutException : The operation has timed out."
            ET.SubElement(error, "StackTrace").text = (
                "   at Aspire.Hosting.Testing.Tests.TestingFactoryTests.HttpClientGetTest() "
                "in /_/tests/Aspire.Hosting.Testing.Tests/TestingFactoryTests.cs:line 53\n")
    ET.SubElement(ET.SubElement(root, "ResultSummary"), "Counters", total=str(count), executed=str(count),
                  passed=str(count - (outcome == "Failed")), failed=str(int(outcome == "Failed")))
    return root


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.folder = ROOT / "artifacts/timeout-baseline/offline" / uuid.uuid4().hex
        self.folder.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.folder)

    def workflow(self):
        import yaml
        return yaml.load((ROOT / ".github/workflows/reproduce-flaky-tests-worker-validation.yml").read_text(),
                         Loader=yaml.BaseLoader)

    def run_workflow_collector(self, receipt, native_exit=0, control=True, status_written=True, status_data=None):
        worker = self.folder / "worker/.github/workflows"
        worker.mkdir(parents=True, exist_ok=True)
        # Execute the workflow's real shell around a process boundary, not a
        # second implementation of its finalization/injection conditions.
        source = ("from pathlib import Path\nimport json, sys\n"
                  "if sys.argv[1:] == ['--finalize']:\n"
                  "    Path('private-cleanup-ran').touch()\n"
                  "    raise SystemExit(0)\n")
        if receipt is not None:
            text = receipt if isinstance(receipt, str) else json.dumps(receipt)
            source += f"Path('evidence/result.json').write_text({json.dumps(text)})\n"
        source += f"raise SystemExit({native_exit})\n"
        (worker / "aspire-factory-timeout.py").write_text(source)
        evidence = self.folder / "evidence"
        evidence.mkdir(exist_ok=True)
        (evidence / "result.json").write_text('{"sample":"non_sample","stage":"not_launched"}')
        (evidence / "status.json").unlink(missing_ok=True)
        if status_written:
            (evidence / "status.json").write_text(status_data if status_data is not None else '{"schema":2}')
        job = self.workflow()["jobs"]["diagnose"]
        step = next(step for step in job["steps"] if step["name"] == "Run the original regular project workload once")
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], cwd=self.folder,
                              env={**os.environ, "FAILURE_RETENTION_CONTROL": str(control).lower()},
                              capture_output=True, text=True, timeout=10)

    def finalized_receipt(self, outcome="Passed"):
        details = self.select(project_trx(outcome))
        return collector.public_receipt({
            "stage": "finalization", "source_identity_verified": True, "private_cleanup_complete": True,
            "runner_index": 1, "sample": collector.classify(details), "trx": details,
            "launcher_exit": 0 if outcome == "Passed" else 2,
        })

    def test_retention_control_admission_uses_actual_job_guard(self):
        workflow = self.workflow()
        declaration = workflow["on"]["workflow_dispatch"]["inputs"]["failure_retention_control"]
        self.assertEqual("boolean", declaration["type"])
        self.assertEqual("false", declaration["default"])
        source = workflow["jobs"]["diagnose"]["if"].replace("&&", " and ").replace("||", " or ")
        tree = ast.parse(source, mode="eval")

        def evaluate(node, context):
            if isinstance(node, ast.Expression):
                return evaluate(node.body, context)
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Name) and node.id in ("true", "false"):
                return node.id == "true"
            if isinstance(node, ast.Attribute):
                return context[f"{node.value.id}.{node.attr}"]
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                left, right = evaluate(node.left, context), evaluate(node.comparators[0], context)
                return type(left) is type(right) and left == right
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value, context) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Call):
                args = [evaluate(arg, context) for arg in node.args]
                return json.loads(args[0]) if node.func.id == "fromJSON" else args[1] in args[0]
            raise AssertionError(ast.dump(node))

        for control in (False, True, "false", "true", None):
            for runners in ("1", "10", "50", "100", "250", "0", "bogus"):
                with self.subTest(control=control, runners=runners):
                    context = {"github.repository": "radical/aspire",
                               "github.ref": "refs/heads/hosting-test-timeout", "github.run_attempt": 1,
                               "inputs.runners": runners, "inputs.failure_retention_control": control}
                    expected = type(control) is bool and runners in ("1", "10", "50", "100", "250")
                    expected = expected and (not control or runners == "1")
                    self.assertEqual(expected, evaluate(tree, context))

    def test_retention_control_marks_startup_before_collector_or_setup_failure(self):
        step = self.workflow()["jobs"]["diagnose"]["steps"][0]
        run = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=self.folder,
                             env={**os.environ, "FAILURE_RETENTION_CONTROL": "true", "REQUESTED_RUNNERS": "10"},
                             capture_output=True, text=True, timeout=10)
        self.assertNotEqual(0, run.returncode)
        receipt = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("non_sample", receipt["sample"])
        self.assertEqual("failure_retention_control", receipt["mode"])
        self.assertFalse(receipt["baseline_sample_eligible"])
        self.assertFalse(receipt["injected_failure"])

    def test_retention_control_startup_mode_survives_native_fallback(self):
        bin_path = self.folder / "bin"
        bin_path.mkdir()
        (bin_path / "uname").write_text("#!/bin/sh\nprintf '%s\\n' x86_64\n")
        (bin_path / "uname").chmod(0o700)
        env = {**os.environ, "PATH": str(bin_path) + os.pathsep + os.environ["PATH"],
               "FAILURE_RETENTION_CONTROL": "true", "REQUESTED_RUNNERS": "1",
               "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", "RUNNER_ENVIRONMENT": "github-hosted",
               "BASELINE_RUNNER_INDEX": "1", "PILOT_WORKFLOW_SHA": "a" * 40,
               "DOTNET_ROOT": "local-test", "GITHUB_PATH": str(self.folder / "github-path")}
        step = self.workflow()["jobs"]["diagnose"]["steps"][0]
        run = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=self.folder, env=env,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(0, run.returncode, run.stderr)
        runner = (self.folder / "evidence/runner.json").read_text()
        receipt = json.loads(runner)
        self.assertEqual("failure_retention_control", receipt["mode"])
        self.assertFalse(receipt["baseline_sample_eligible"])
        run = self.run_workflow_collector(None, native_exit=3)
        self.assertEqual(3, run.returncode)
        self.assertEqual(runner, (self.folder / "evidence/runner.json").read_text())
        self.assertEqual("non_sample", json.loads((self.folder / "evidence/result.json").read_text())["sample"])

    def test_retention_control_injects_only_after_successful_finalization(self):
        receipt = self.finalized_receipt()
        run = self.run_workflow_collector(receipt)
        self.assertEqual(86, run.returncode, run.stderr)
        retained = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("non_sample", retained["sample"])
        self.assertEqual("target_passed", retained["workload_sample"])
        self.assertTrue(retained["collector_finalized"])
        self.assertTrue(retained["injected_failure"])
        self.assertEqual("", run.stdout + run.stderr)
        cleanup = self.workflow()["jobs"]["diagnose"]["steps"][-2]
        run = subprocess.run(["bash", "-e", "-c", cleanup["run"]], cwd=self.folder,
                             env={**os.environ, "FAILURE_RETENTION_CONTROL": "true"},
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertTrue((self.folder / "private-cleanup-ran").is_file())
        self.assertEqual(retained, json.loads((self.folder / "evidence/result.json").read_text()))

    def test_retention_control_preserves_failed_receipt_without_injection(self):
        receipt = self.finalized_receipt("Failed")
        receipt["unrecognized"] = "https://example.invalid/private-payload"
        run = self.run_workflow_collector(receipt, 2)
        self.assertEqual(2, run.returncode)
        retained = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("non_sample", retained["sample"])
        self.assertEqual("reproduced_banner_timeout", retained["workload_sample"])
        self.assertEqual("Failed", retained["target_outcome"])
        self.assertEqual(2, retained["native_collector_exit"])
        self.assertFalse(retained["injected_failure"])
        self.assertNotIn("example.invalid", json.dumps(retained) + run.stdout + run.stderr)

    def test_retention_control_fails_closed_on_missing_or_incomplete_finalization(self):
        complete = self.finalized_receipt()
        cases = [None, "{malformed", [], {}, {"sample": "invalid_sample", "stage": "not_launched"}]
        for key, value in (("stage", "test_run"), ("private_cleanup_complete", False),
                           ("source_identity_verified", False), ("launcher_exit", 2),
                           ("project_result_rows", 0), ("target_outcome", "Failed")):
            cases.append({**complete, key: value})
        for receipt in cases:
            with self.subTest(receipt=receipt):
                run = self.run_workflow_collector(receipt)
                self.assertEqual(1, run.returncode, run.stderr)
                retained = json.loads((self.folder / "evidence/result.json").read_text())
                self.assertEqual("non_sample", retained["sample"])
                self.assertFalse(retained["injected_failure"])
        run = self.run_workflow_collector(complete, status_written=False)
        self.assertEqual(1, run.returncode)
        self.assertFalse(json.loads((self.folder / "evidence/result.json").read_text())["injected_failure"])

    def test_retention_control_always_cleanup_restores_interrupted_non_sample(self):
        steps = self.workflow()["jobs"]["diagnose"]["steps"]
        cleanup, upload = steps[-2:]
        self.assertEqual("always() && steps.worker_checkout.outcome == 'success'", cleanup["if"])
        self.assertEqual("always()", upload["if"])
        self.assertEqual("7", upload["with"]["retention-days"])
        self.assertEqual(["evidence/result.json", "evidence/status.json", "evidence/runner.json", "evidence/overlay.json"],
                         upload["with"]["path"].split())
        worker = self.folder / "worker/.github/workflows"
        worker.mkdir(parents=True)
        (worker / "aspire-factory-timeout.py").write_text(
            "from pathlib import Path\nPath('private-cleanup-ran').touch()\n")
        (self.folder / "evidence").mkdir()
        for value in (self.finalized_receipt(), "{malformed", None):
            with self.subTest(value=value):
                source = self.folder / "evidence/result.json"
                if value is None:
                    source.unlink(missing_ok=True)
                else:
                    source.write_text(value if isinstance(value, str) else json.dumps(value))
                run = subprocess.run(["bash", "-e", "-c", cleanup["run"]], cwd=self.folder,
                                     env={**os.environ, "FAILURE_RETENTION_CONTROL": "true"},
                                     capture_output=True, text=True, timeout=10)
                self.assertEqual(0, run.returncode, run.stderr)
                retained = json.loads(source.read_text())
                self.assertEqual("non_sample", retained["sample"])
                self.assertFalse(retained["injected_failure"])
                self.assertTrue((self.folder / "private-cleanup-ran").is_file())
        # A receipt filesystem failure must not skip private cleanup or expose
        # a Python traceback on the public workflow log.
        source.unlink()
        source.mkdir()
        (self.folder / "private-cleanup-ran").unlink()
        run = subprocess.run(["bash", "-e", "-c", cleanup["run"]], cwd=self.folder,
                             env={**os.environ, "FAILURE_RETENTION_CONTROL": "true"},
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(1, run.returncode)
        self.assertTrue((self.folder / "private-cleanup-ran").is_file())
        self.assertEqual("", run.stdout + run.stderr)

    def test_retention_control_default_preserves_native_result_and_exit(self):
        for outcome, code in (("Passed", 0), ("Failed", 2)):
            with self.subTest(outcome=outcome):
                receipt = self.finalized_receipt(outcome)
                run = self.run_workflow_collector(receipt, code, control=False)
                self.assertEqual(code, run.returncode)
                self.assertEqual(receipt, json.loads((self.folder / "evidence/result.json").read_text()))

    def select(self, root):
        source, target = self.folder / "full.trx", self.folder / "target.trx"
        ET.ElementTree(root).write(source)
        return collector.retain_trx(source, target)

    def test_selects_linked_target_and_preserves_full_project_counters(self):
        root = project_trx("Failed")
        ET.SubElement(root, "UnrelatedOutput").text = "unrelated-sensitive-output" * 250000
        details = self.select(root)
        self.assertNotIn("error", details)
        self.assertEqual("reproduced_banner_timeout", collector.classify(details))
        self.assertEqual("159", details["project_counters"]["executed"])
        reduced = ET.parse(self.folder / "target.trx").getroot()
        self.assertEqual(1, len(reduced.findall("./{*}Results/{*}UnitTestResult")))
        self.assertLess((self.folder / "target.trx").stat().st_size, 4096)

    def test_actual_target_pass_required_even_if_builder_controls_pass(self):
        for outcome, expected in (("Passed", "target_passed"), ("Failed", "reproduced_banner_timeout")):
            with self.subTest(outcome=outcome):
                self.assertEqual(expected, collector.classify(self.select(project_trx(outcome))))

    def test_zero_singleton_and_short_workloads_fail_closed(self):
        for count in (0, 1, 158):
            with self.subTest(count=count):
                details = self.select(project_trx(count=count))
                self.assertEqual("invalid_sample", collector.classify(details))
                self.assertEqual(str(count), details["project_counters"]["executed"])

    def test_ambiguous_mismatched_skipped_and_other_timeout_results_are_not_reproductions(self):
        for mutation in ("duplicate", "definition", "execution", "skip", "wrong-line", "wrong-exception"):
            with self.subTest(mutation=mutation):
                root = project_trx("Failed")
                row = root.find("./Results/UnitTestResult")
                if mutation == "duplicate":
                    root.find("./Results").append(copy.deepcopy(row))
                elif mutation == "definition":
                    root.find("./TestDefinitions/UnitTest/TestMethod").set("className", "Other.Factory")
                elif mutation == "execution":
                    row.set("executionId", "execution-1")
                elif mutation == "skip":
                    row.set("outcome", "NotExecuted")
                elif mutation == "wrong-line":
                    row.find("./Output/ErrorInfo/StackTrace").text = "TestingFactoryTests.cs:line 55"
                else:
                    row.find("./Output/ErrorInfo/Message").text = "System.InvalidOperationException"
                self.assertNotEqual("reproduced_banner_timeout", collector.classify(self.select(root)))

    def test_counter_lies_and_invalid_windows_fail_closed(self):
        for mutation in ("executed", "passed", "window"):
            with self.subTest(mutation=mutation):
                root = project_trx()
                if mutation == "window":
                    root.find("./Results/UnitTestResult").set("endTime", START)
                else:
                    root.find("./ResultSummary/Counters").set(mutation, "0")
                self.assertEqual("invalid_sample", collector.classify(self.select(root)))

    def test_target_output_is_redacted_and_size_bounded(self):
        root = project_trx()
        row = root.find("./Results/UnitTestResult")
        ET.SubElement(row, "Output").text = "Authorization: Bearer private-token"
        self.select(root)
        self.assertNotIn("private-token", (self.folder / "target.trx").read_text())
        row.find("Output").text = "x" * (collector.LOG_LIMIT + 1)
        self.assertIn("error", self.select(root))

    def test_prefixed_forwarded_secrets_are_redacted_without_corrupting_receipts(self):
        value = {"gap": "17: Authorization: Bearer private-token",
                 "details": ["2026-12-05T00:09:40Z TOKEN=other-secret"]}
        encoded = json.dumps(collector.redact_values(value))
        retained = json.loads(encoded)
        self.assertEqual("17: Authorization: [redacted]", retained["gap"])
        self.assertEqual(["2026-12-05T00:09:40Z TOKEN= [redacted]"], retained["details"])

    def trace(self, mutation=None):
        events = [
            {"observed": "2026-12-05T00:09:30Z", "kind": "provider_opened", "content": "mywebapp1"},
            {"observed": "2026-12-05T00:09:40Z", "kind": "line", "content": "Authorization: Bearer secret"},
            {"observed": "2026-12-05T00:10:40Z", "kind": "provider_closed", "content": ""},
        ]
        if mutation == "late-open":
            events[0]["observed"] = "2026-12-05T00:09:39Z"
        elif mutation == "early-close":
            events[-1]["observed"] = "2026-12-05T00:10:30Z"
        elif mutation == "truncated":
            events[-1]["truncated"] = True
        elif mutation == "different-resource":
            events[0]["content"] = "builder-mywebapp1"
        elif mutation == "duplicate":
            events.insert(1, events[0])
        elif mutation == "invalid":
            events[1]["observed"] = "not-a-time"
        source = self.folder / "trace.jsonl"
        source.write_text("".join(json.dumps(event) + "\n" for event in events))
        return collector.retain_forwarded(source, self.folder / "retained.jsonl",
                                          {"startTime": START, "endTime": END, "original_banner_timeout": True})[0]

    def test_sink_evidence_reports_observed_lifetime_without_inferring_subscriptions(self):
        self.assertNotIn("error", self.trace())
        self.assertNotIn("secret", (self.folder / "retained.jsonl").read_text())
        for mutation in ("late-open", "early-close"):
            with self.subTest(mutation=mutation):
                result = self.trace(mutation)
                self.assertNotIn("error", result)
                self.assertFalse(result["provider_lifetime_spans_test"])
                self.assertIsNone(result["forwarder_subscription"])
        for mutation in ("truncated", "different-resource", "duplicate", "invalid"):
            with self.subTest(mutation=mutation):
                self.assertIn("error", self.trace(mutation))

    def observer(self):
        scoped = self.folder / "scope"
        scoped.mkdir()
        dcp = scoped / "dcp"
        dcp.mkdir()
        evidence = self.folder / "evidence"
        evidence.mkdir()
        return collector.DcpEvidence(dcp, evidence, self.folder)

    def replay_dcp(self, records, *, tail="", second_controller=False, shutdown="2026-12-05T00:10:40Z"):
        observer = self.observer()
        marker = {"entryPoint": "Projects.TestingAppHost1_AppHost", "processId": 123,
                  "instance": "a" * 32, "observed": "2026-12-05T00:09:30Z"}
        (observer.folder.parent / "fixture.json").write_text(json.dumps(marker))
        (observer.folder.parent / "fixture-ended.json").write_text(json.dumps(
            {**marker, "observed": shutdown}))
        (observer.folder / "target-run-controllers-1.log").write_text(
            "".join(json.dumps(event) + "\n" for event in records) + tail)
        if second_controller:
            (observer.folder / "other-run-controllers-1.log").write_text("{}\n")
        details = self.select(project_trx("Failed"))
        forwarded, truncated, invalid = collector.retain_forwarded(
            self.folder / "missing-sink.jsonl", self.folder / "retained.jsonl", details)
        self.assertEqual("incomplete", observer.finish(forwarded, truncated, invalid, details))
        self.assertEqual("reproduced_banner_timeout", collector.classify(details))
        return collector.public_diagnostics(observer.status_summary)

    def test_proxy_only_timeout_reports_no_matching_milestones_in_verified_scope(self):
        records = [{"msg": "Service proxy started", "Service": "/mywebapp1-https",
                    "ProxyListenAddress": address, "ProxyListenPort": 443, "ts": START}
                   for address in ("127.0.0.1", "::1")]
        records.append({"msg": "Starting Executable...", "Executable": "/other-app", "ts": START})
        public = self.replay_dcp(records)
        self.assertEqual({"scope": "verified", "windows": {}}, public["dcp_milestones"])
        self.assertEqual("missing", public["sink"]["failure_reason"])
        self.assertEqual(1, public["gap_count"])
        self.assertEqual([], public["raw_streams_observed"])
        for endpoint in public["https_by_address"].values():
            self.assertEqual({"in_window_state": "not_sampled", "attempts_by_window": {}}, endpoint)

    def test_unidentified_lifecycle_milestones_make_proxy_only_scope_incomplete(self):
        proxy = {"msg": "Service proxy started", "Service": "/mywebapp1-https",
                 "ProxyListenAddress": "127.0.0.1", "ProxyListenPort": 443, "ts": START}
        for msg, identity in (
            ("Starting Executable...", {}),
            ("Starting process...", {"Executable": {"name": "private-value"}}),
            ("Executable run changed", {"Executable": "/"}),
            ("Executable run changed", {"Executable": ""}),
        ):
            with self.subTest(msg=msg, identity=identity):
                public = self.replay_dcp([proxy, {"msg": msg, "ts": START, **identity}])
                shutil.rmtree(self.folder / "scope")
                shutil.rmtree(self.folder / "evidence")
                self.assertEqual({"scope": "incomplete", "windows": {}}, public["dcp_milestones"])
                self.assertTrue(public["scope_verified"])
                self.assertEqual(1, public["gap_count"])

    def test_selected_incident_milestones_survive_without_tls_and_keep_their_windows(self):
        executable = "/mywebapp1-abc123"
        raw = self.folder / "aspire-dcp-test"
        raw.mkdir()
        stdout = raw / "00000000-0000-0000-0000-000000000000_out"
        stderr = raw / "00000000-0000-0000-0000-000000000000_err"
        stdout.write_text("private-payload")
        events = [
            {"msg": "Starting Executable...", "ts": "2026-12-05T00:09:34Z", "Executable": executable},
            {"msg": "Starting process...", "ts": START, "Executable": executable,
             "Cmd": "private-command", "Args": ["private-argument"]},
            {"msg": "Starting Executable...", "ts": START, "Executable": "/_other_exe"},
            {"msg": "Starting process...", "ts": START, "Executable": "/_other_exe"},
            {"msg": "Executable run changed", "ts": START, "Executable": "/_other_exe",
             "CurrentRunInfo": "invalid unrelated payload"},
            {"msg": "Executable run changed", "ts": "2026-12-05T00:09:40Z", "Executable": executable,
             "CurrentRunInfo": f"{{exeState=Running, pid=123, executionID=private-id, exitCode=(null), "
             f"startupTimestamp=(empty), finishTimestamp=(empty), stdOutFile={stdout}, stdErrFile={stderr}, "
             "terminalSocketPath=(empty), healthProbeResults=[], healthProbesEnabled=false, "
             "stopAttemptInitiated=false, startupStage=(empty), startResults=(empty)}"},
            {"msg": "New Endpoint(s) created", "ts": "2026-12-05T00:09:41Z",
             "ServiceName": "mywebapp1-https", "Executable": executable, "Workload": executable,
             "Endpoints": "['/mywebapp1-abc123-endpoint (Service: /mywebapp1-https, Address: localhost, Port: 54321)']"},
            {"msg": "Executable run changed", "ts": "2026-12-05T00:10:39Z", "Executable": executable,
             "CurrentRunInfo": "{exeState=Finished, pid=(null), stdOutFile=(empty), stdErrFile=(empty), other=value}"},
        ]
        public = self.replay_dcp(events)
        self.assertEqual({"scope": "verified", "windows": {
            "starting_executable": ["before_test"], "starting_process": ["during_test"],
            "run_running": ["during_test"], "run_other": ["after_test"], "https_backend": ["during_test"],
            "raw_stdout_declared": ["during_test"], "raw_stderr_declared": ["during_test"],
        }}, public["dcp_milestones"])
        self.assertEqual(["out"], public["raw_streams_observed"])
        encoded = json.dumps(public)
        for private in ("private-", str(raw), executable, "54321", "Finished"):
            self.assertNotIn(private, encoded)

    def test_milestone_scope_does_not_treat_partial_or_conflicting_records_as_absence(self):
        event = {"msg": "Starting Executable...", "ts": START, "Executable": "/mywebapp1-abc123"}
        for records, options, expected in (
            ([event], {"tail": '{"msg":'}, {"scope": "incomplete",
                                            "windows": {"starting_executable": ["during_test"]}}),
            ([{**event, "ts": "2026-12-05T00:10:41Z"}], {}, {"scope": "incomplete", "windows": {}}),
            ([{**event, "ts": "invalid"}], {}, {"scope": "incomplete", "windows": {}}),
            ([event], {"shutdown": "2026-12-05T00:09:29Z"}, {"scope": "invalid", "windows": {}}),
            ([event, {**event, "Executable": "/mywebapp1-other"}], {}, {"scope": "ambiguous", "windows": {}}),
            ([event, {"msg": "Executable run changed", "ts": START, "Executable": "/mywebapp1-other",
                      "CurrentRunInfo": "invalid payload"}], {}, {"scope": "ambiguous", "windows": {}}),
            ([event, {"msg": "New Endpoint(s) created", "ts": START, "Executable": "/mywebapp1-other",
                      "ServiceName": "mywebapp1-https", "Endpoints": "invalid payload"}],
             {}, {"scope": "ambiguous", "windows": {}}),
            ([event], {"second_controller": True}, {"scope": "ambiguous", "windows": {}}),
        ):
            with self.subTest(expected=expected, options=options):
                public = self.replay_dcp(records, **options)
                shutil.rmtree(self.folder / "scope")
                shutil.rmtree(self.folder / "evidence")
                self.assertEqual(expected, public["dcp_milestones"])

    def test_sink_receipt_reports_typed_parse_failure_without_changing_availability(self):
        source = self.folder / "sink.jsonl"
        opening = {"observed": START, "kind": "provider_opened", "content": "mywebapp1"}
        closing = {"observed": END, "kind": "provider_closed", "content": ""}
        for data, reason in (
            (b"x" * (80 * 1024 + 1), "oversized"),
            (b'{"private-error":\n', "malformed"),
            (b"\xff\n", "malformed"),
            ([opening, {**closing, "truncated": True}], "truncated"),
            ([{**opening, "content": "private-resource"}, closing], "invalid_open"),
            ([opening], "invalid_close"),
            ([opening, {**opening, "kind": "line"}, {**closing, "observed": "2026-12-05T00:09:30Z"}],
             "invalid_order"),
            ([opening, closing], None),
        ):
            with self.subTest(reason=reason):
                source.write_bytes(data if isinstance(data, bytes) else
                                   "".join(json.dumps(event) + "\n" for event in data).encode())
                result, _, _ = collector.retain_forwarded(
                    source, self.folder / "retained.jsonl", {"startTime": START, "endTime": END})
                sink = collector.public_diagnostics({"sink": result})["sink"]
                self.assertEqual((reason is None, reason), (sink["available"], sink["failure_reason"]))
                self.assertNotIn("private-", json.dumps(sink))

    def test_unrelated_controllers_are_never_probed_without_fixture_marker(self):
        observer = self.observer()
        (observer.folder / "other-run-controllers-1.log").write_text(json.dumps({
            "msg": "Service proxy started", "Service": "/mywebapp1-https",
            "ProxyListenAddress": "127.0.0.1", "ProxyListenPort": 443, "ts": START}) + "\n")
        with patch.object(collector, "probe", side_effect=AssertionError("unrelated app probed")):
            observer.observe()
        self.assertEqual(set(), observer.endpoints)

    def test_unique_fixture_namespace_ignores_neighboring_controllers_and_rejects_replacement(self):
        observer = self.observer()
        marker = {"entryPoint": "Projects.TestingAppHost1_AppHost", "processId": 123,
                  "instance": "a" * 32, "observed": START}
        marker_path = observer.folder.parent / "fixture.json"
        marker_path.write_text(json.dumps(marker))
        (self.folder / "other-run-controllers-1.log").write_text("{}\n")
        (observer.folder / "target-run-controllers-1.log").write_text(json.dumps({
            "msg": "Service proxy started", "Service": "/mywebapp1-https",
            "ProxyListenAddress": "127.0.0.1", "ProxyListenPort": 12345, "ts": START}) + "\n")
        observer.observe()
        self.assertEqual({("127.0.0.1", 12345)}, observer.endpoints)
        marker["processId"] = 456
        marker_path.write_text(json.dumps(marker))
        observer.observe()
        self.assertTrue(observer.invalid)

    def test_ambiguous_controllers_fail_closed(self):
        observer = self.observer()
        (observer.folder.parent / "fixture.json").write_text(json.dumps({
            "entryPoint": "Projects.TestingAppHost1_AppHost", "processId": 123,
            "instance": "a" * 32, "observed": START}))
        for index in range(2):
            (observer.folder / f"{index}-run-controllers-1.log").write_text("{}\n")
        observer.observe()
        self.assertTrue(observer.invalid)
        self.assertEqual(set(), observer.endpoints)

    def test_probe_correlation_does_not_count_before_or_after_target(self):
        observer = self.observer()
        for started, finished in (("2026-12-05T00:09:30Z", "2026-12-05T00:09:31Z"),
                                  ("2026-12-05T00:10:36Z", "2026-12-05T00:10:37Z")):
            observer.probes.append({"started": started, "finished": finished, "address": "127.0.0.1",
                                    "http_200_nonempty_array": True, "dcp_running_pid_at_probe": 123})
        _, correlated = observer.correlate_probes({"startTime": START, "endTime": END})
        self.assertFalse(correlated)

    def test_diagnostic_observation_retention_is_bounded(self):
        observer = self.observer()
        self.assertFalse(observer.record("dcp_executable", resource="x" * 10000))
        self.assertIn("oversized diagnostic observation omitted", observer.gaps)
        for _ in range(collector.OBSERVATION_LIMIT + 25):
            observer.record("process_state", pid=123)
        self.assertTrue(observer.record("fixture_closed"))
        lines = (observer.folder.parent / "readiness.jsonl").read_text().splitlines()
        self.assertEqual(collector.OBSERVATION_LIMIT - collector.TERMINAL_RESERVE + 1, len(lines))
        self.assertIn("diagnostic observation limit reached", observer.gaps)

    def test_positive_discriminator_requires_fixture_and_owned_listener_inside_exact_window(self):
        observer = self.observer()
        marker = {"entryPoint": "Projects.TestingAppHost1_AppHost", "processId": 123,
                  "instance": "a" * 32, "observed": collector.stamp()}
        (observer.folder.parent / "fixture.json").write_text(json.dumps(marker))
        raw = self.folder / "aspire-dcp-test"
        raw.mkdir()
        paths = {kind: raw / f"00000000-0000-0000-0000-000000000000_{kind}" for kind in ("out", "err")}
        for path in paths.values():
            path.write_text("")
        now = datetime.datetime.now(datetime.timezone.utc)
        window = {"startTime": (now - datetime.timedelta(seconds=1)).isoformat(),
                  "endTime": (now + datetime.timedelta(seconds=1)).isoformat()}
        events = [
            {"msg": "Service proxy started", "Service": "/mywebapp1-https", "ProxyListenAddress": "127.0.0.1",
             "ProxyListenPort": 12345, "ts": collector.stamp()},
            {"msg": "Executable run changed", "Executable": "/mywebapp1-abc123", "ts": collector.stamp(),
             "CurrentRunInfo": "{exeState=Running, pid=123, stdOutFile=" + str(paths["out"])
             + ", stdErrFile=" + str(paths["err"]) + ", other=value}"},
            {"msg": "New Endpoint(s) created", "ServiceName": "mywebapp1-https",
             "Executable": "/mywebapp1-abc123", "Workload": "/mywebapp1-abc123", "ts": collector.stamp(),
             "Endpoints": "['/mywebapp1-abc123-endpoint (Service: /mywebapp1-https, Address: localhost, Port: 54321)']"},
        ]
        (observer.folder / "target-run-controllers-1.log").write_text(
            "".join(json.dumps(event) + "\n" for event in events))
        process_ticks = ["12345"]

        def probe(address, port):
            return {"started": collector.stamp(), "finished": collector.stamp(), "address": address,
                    "port": port, "status": 200, "curl_exit": 0, "http_200_nonempty_array": True}

        owner = ((123, "12345"), (456, "45678"), "987", ((123, "12345", 1), (456, "45678", 123)))
        with patch.object(collector, "process_status", side_effect=lambda pid: ((pid, process_ticks[0], 1), "S")), \
                patch.object(collector, "listener_owner", return_value=owner), \
                patch.object(collector, "probe", side_effect=probe):
            observer.observe()
            observer.probe_after = 0
            observer.observe()
        self.assertEqual("confirmed_in_window_response", observer.finish(None, False, False, window))
        observer.probes[0]["started"] = START
        observer.probes[0]["finished"] = END
        self.assertEqual("incomplete", observer.finish({"records": 3}, False, False, window))
        process_ticks[0] = "54321"
        with patch.object(collector, "process_status", side_effect=lambda pid: ((pid, process_ticks[0], 1), "S")), patch.object(
                collector, "probe", side_effect=AssertionError("reused process must not be probed")):
            observer.observe()
        self.assertTrue(observer.invalid)
        self.assertIn("target executable PID was reused", observer.gaps)

    def test_main_preserves_failed_process_exit_and_evidence_when_diagnostics_missing(self):
        (self.folder / "incident/testresults").mkdir(parents=True)
        (self.folder / "baseline-scratch/dcp").mkdir(parents=True)
        (self.folder / "baseline-private").mkdir()
        (self.folder / "evidence").mkdir()

        def fake_launch(args, output, env, timeout, gaps, observe):
            ET.ElementTree(project_trx("Failed")).write(self.folder / "incident/testresults/full.trx")
            self.assertEqual(25 * 60, timeout)
            self.assertEqual(collector.FILTER, args[-4:])
            return 2

        # main resolves paths relative to its process, like the hosted worker.
        original = Path.cwd()
        try:
            os.chdir(self.folder)
            with patch.object(collector, "verify"), patch.object(collector, "launch", side_effect=fake_launch), \
                    patch.object(collector.subprocess, "Popen"), patch.object(collector, "finish_process"):
                with patch.object(collector, "capture_output", return_value=lambda: None):
                    self.assertEqual(2, collector.main())
        finally:
            os.chdir(original)
        receipt = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("reproduced_banner_timeout", receipt["sample"])
        self.assertEqual("incomplete", receipt["diagnostic_evidence"])
        self.assertEqual({"result.json", "status.json"}, {path.name for path in (self.folder / "evidence").iterdir()})
        status = json.loads((self.folder / "evidence/status.json").read_text())
        self.assertEqual({"scope": "incomplete", "windows": {}}, status["dcp_milestones"])
        self.assertEqual("missing", status["sink"]["failure_reason"])
        self.assertFalse((self.folder / "baseline-scratch").exists())
        self.assertFalse((self.folder / "incident/testresults").exists())
        run = self.run_workflow_collector(receipt, native_exit=2, status_data=json.dumps(status))
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertEqual(status, json.loads((self.folder / "evidence/status.json").read_text()))
        retained = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("non_sample", retained["sample"])
        self.assertEqual("reproduced_banner_timeout", retained["workload_sample"])
        self.assertFalse(retained["injected_failure"])

    def test_retention_control_injects_after_real_main_success_receipt(self):
        (self.folder / "incident/testresults").mkdir(parents=True)
        (self.folder / "baseline-scratch/dcp").mkdir(parents=True)
        (self.folder / "baseline-private").mkdir()
        (self.folder / "evidence").mkdir()

        def fake_launch(args, output, env, timeout, gaps, observe):
            ET.ElementTree(project_trx()).write(self.folder / "incident/testresults/full.trx")
            return 0

        original = Path.cwd()
        try:
            os.chdir(self.folder)
            with patch.dict(os.environ, {"BASELINE_RUNNER_INDEX": "1"}), \
                    patch.object(collector, "verify"), patch.object(collector, "launch", side_effect=fake_launch), \
                    patch.object(collector.subprocess, "Popen"), patch.object(collector, "finish_process"), \
                    patch.object(collector, "capture_output", return_value=lambda: None):
                self.assertEqual(0, collector.main())
        finally:
            os.chdir(original)
        native = json.loads((self.folder / "evidence/result.json").read_text())
        native_status = (self.folder / "evidence/status.json").read_text()
        self.assertTrue(native["private_cleanup_complete"])
        run = self.run_workflow_collector(native, status_data=native_status)
        self.assertEqual(86, run.returncode, run.stderr)
        retained = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("non_sample", retained["sample"])
        self.assertTrue(retained["collector_finalized"])
        self.assertTrue(retained["injected_failure"])
        self.assertEqual(native_status, (self.folder / "evidence/status.json").read_text())

    def test_identity_drift_blocks_launch(self):
        (self.folder / "evidence").mkdir()
        (self.folder / "baseline-scratch").mkdir()
        (self.folder / "baseline-scratch/unowned.txt").write_text("preserve")
        original = Path.cwd()
        try:
            os.chdir(self.folder)
            with patch.object(collector, "verify", side_effect=ValueError("identity drift")), \
                    patch.object(collector, "launch") as launch:
                self.assertEqual(1, collector.main())
                launch.assert_not_called()
        finally:
            os.chdir(original)
        receipt = json.loads((self.folder / "evidence/result.json").read_text())
        self.assertEqual("invalid_sample", receipt["sample"])
        self.assertEqual("preserve", (self.folder / "baseline-scratch/unowned.txt").read_text())

    def test_unchanged_raw_streams_survive_long_remaining_project_tail(self):
        observer = self.observer()
        observer.raw = {"out": "unused-out", "err": "unused-err"}
        snapshot = {"state": "captured", "file": "scoped", "tail_truncated": False,
                    "invalid_encoding": False, "banner_in_sample": True}
        with patch.object(observer, "read_controller"), patch.object(
                collector, "raw_snapshot", return_value=(snapshot, "Application started.")):
            for second in range(600):
                with patch.object(collector.time, "monotonic", return_value=second + 10):
                    observer.collect(True)
        self.assertNotIn("diagnostic observation limit reached", observer.gaps)
        self.assertLessEqual(len(observer.raw_samples), 2)
        self.assertTrue(observer.record("raw_stream", stream="out", final=snapshot))

    def test_each_address_checks_listener_owner_again_before_and_after_probe(self):
        observer = self.observer()
        observer.run = {"state": "Running", "pid": 123}
        observer.live_process = True
        observer.process_identity = (123, "12345")
        observer.endpoints = {("127.0.0.1", 443), ("::1", 443)}
        observer.backend = ("/mywebapp1-abc123", "localhost", 54321)
        observer.executable = "/mywebapp1-abc123"
        owner = ((123, "12345"), (456, "45678"), "987")
        response = {"started": START, "finished": END, "address": "127.0.0.1", "port": 54321,
                    "curl_exit": 0, "status": 200, "http_200_nonempty_array": True}
        # Root/owner survive IPv4, then disappear before the IPv6 attempt.
        with patch.object(collector, "listener_owner", create=True, side_effect=[owner, owner, None]), \
                patch.object(collector, "probe", return_value=response) as request:
            observer.probe_endpoints()
        self.assertEqual(1, request.call_count)
        self.assertTrue(observer.probes[0]["attributable"])
        self.assertEqual(54321, request.call_args.args[1])

    def test_in_window_transport_failure_is_not_readiness_evidence(self):
        observer = self.observer()
        observer.probes = [{"started": "2026-12-05T00:09:40Z", "finished": "2026-12-05T00:09:41Z",
                            "address": "127.0.0.1", "curl_exit": 28, "status": 0,
                            "http_200_nonempty_array": False, "dcp_running_pid_at_probe": 123,
                            "attributable": True}]
        by_address, positive = observer.correlate_probes({"startTime": START, "endTime": END})
        self.assertFalse(positive)
        self.assertEqual("transport_indeterminate", by_address["127.0.0.1"]["in_window_state"])

    def test_backend_change_overlapping_cached_positive_disqualifies_it(self):
        observer = self.observer()
        observer.executable = "/mywebapp1-abc123"
        observer.endpoints = {("127.0.0.1", 443), ("::1", 443)}
        event = {"msg": "New Endpoint(s) created", "ServiceName": "mywebapp1-https",
                 "Executable": observer.executable, "Workload": observer.executable, "ts": START,
                 "Endpoints": "['/mywebapp1-abc123-endpoint (Service: /mywebapp1-https, Address: localhost, Port: 54321)']"}
        observer.accept(event)
        observation = {
            "started": "2026-12-05T00:09:40Z", "finished": "2026-12-05T00:09:41Z",
            "address": "127.0.0.1", "port": 54321, "curl_exit": 0, "status": 200,
            "http_200_nonempty_array": True, "attributable": True,
        }
        observer.probes = [observation]
        self.assertTrue(observer.correlate_probes({"startTime": START, "endTime": END})[1])
        for endpoints in (event["Endpoints"].replace("54321", "54322"), "[]"):
            with self.subTest(endpoints=endpoints):
                observer.accept({**event, "ts": "2026-12-05T00:09:40.500Z", "Endpoints": endpoints})
                addresses, positive = observer.correlate_probes({"startTime": START, "endTime": END})
                self.assertFalse(positive)
                self.assertEqual("transport_indeterminate", addresses["127.0.0.1"]["in_window_state"])
                self.assertEqual({}, addresses["127.0.0.1"]["first_success_by_window"])
                self.assertEqual("not_sampled", addresses["::1"]["in_window_state"])
                observer.fixture = {"entryPoint": "Projects.TestingAppHost1_AppHost"}
                with patch.object(observer, "observe"):
                    self.assertEqual("incomplete", observer.finish(None, False, False,
                                                                 {"startTime": START, "endTime": END}))

    def test_terminal_process_state_preserves_positive_but_real_pid_reuse_invalidates_scope(self):
        observer = self.observer()
        observer.run = {"state": "Running", "pid": 123}
        observer.process_identity = (123, "12345")
        observer.live_process = True
        observer.fixture = {"entryPoint": "Projects.TestingAppHost1_AppHost"}
        observer.probes = [{
            "started": "2026-12-05T00:09:40Z", "finished": "2026-12-05T00:09:41Z",
            "address": "127.0.0.1", "port": 54321, "curl_exit": 0, "status": 200,
            "http_200_nonempty_array": True, "attributable": True,
        }]
        for state, ticks, invalid in (("Z", "12345", False), ("X", "12345", False),
                                      ("x", "12345", False), ("Z", "99999", True)):
            with self.subTest(state=state, ticks=ticks):
                line = "123 (target ) process) " + " ".join([state, "1"] + ["0"] * 17 + [ticks])
                with patch.object(observer, "read_controller"), \
                        patch.object(collector, "proc_text", return_value=line), \
                        patch.object(collector, "probe", side_effect=AssertionError("terminal process probed")):
                    observer.observe()
                self.assertEqual(invalid, observer.invalid)
                self.assertFalse(observer.live_process)
                with patch.object(observer, "observe"):
                    expected = "incomplete" if invalid else "confirmed_in_window_response"
                    self.assertEqual(expected, observer.finish(None, False, False,
                                                              {"startTime": START, "endTime": END}))
                if invalid:
                    self.assertIn("target executable PID was reused", observer.gaps)

    def test_public_positive_control_outside_fast_trx_is_labeled_not_timeout_evidence(self):
        owner = ((123, "12345"), (456, "45678"), "987", ((123, "12345", 1), (456, "45678", 123)))
        trx = {"startTime": START, "endTime": "2026-12-05T00:09:36.2576336+00:00", "outcome": "Passed"}
        payload = "private-response https://example.invalid/body"
        for started, finished, window in (
            ("2026-12-05T00:09:35Z", "2026-12-05T00:09:35.500Z", "before_test"),
            ("2026-12-05T00:09:37Z", "2026-12-05T00:09:38Z", "after_test"),
            ("2026-12-05T00:09:36Z", "2026-12-05T00:09:36.100Z", "during_test"),
        ):
            with self.subTest(window=window):
                observer = collector.DcpEvidence(self.folder, self.folder, self.folder)
                observer.endpoints = {("127.0.0.1", 443), ("::1", 443)}
                observer.probes = [{
                    "started": started, "finished": finished, "address": "127.0.0.1", "port": 54321,
                    "curl_exit": 0, "status": 200, "http_200_nonempty_array": True, "attributable": True,
                    "listener_before": owner, "listener_after": owner, "body": payload,
                }]
                addresses, in_window = observer.correlate_probes(trx)
                self.assertEqual(window == "during_test", in_window)
                public = collector.public_diagnostics({"scope_verified": True, "https_by_address": addresses})
                ipv4 = public["https_by_address"]["ipv4_loopback"]
                positive = ipv4["first_confirmed_response"]
                self.assertEqual(window, positive["window"])
                self.assertEqual(54321, positive["port"])
                self.assertEqual(collector.public_listener(owner), positive["listener_before"])
                self.assertEqual(positive["listener_before"], positive["listener_after"])
                self.assertEqual("confirmed_attributable_response" if in_window else "not_sampled",
                                 ipv4["in_window_state"])
                self.assertNotIn("first_confirmed_response", public["https_by_address"]["ipv6_loopback"])
                self.assertNotIn(payload, json.dumps(public))
                self.assertEqual("target_passed", collector.classify(trx))
                # Missing ownership cannot create a modeled positive control.
                observer.probes[0]["attributable"] = False
                addresses, _ = observer.correlate_probes(trx)
                public = collector.public_diagnostics({"scope_verified": True, "https_by_address": addresses})
                self.assertNotIn("first_confirmed_response", public["https_by_address"]["ipv4_loopback"])
        observer.probes = [
            {**observer.probes[0], "started": "2026-12-05T00:09:35Z",
             "finished": "2026-12-05T00:09:35.500Z", "attributable": True},
            {**observer.probes[0], "started": "2026-12-05T00:09:37Z",
             "finished": "2026-12-05T00:09:38Z", "address": "::1", "attributable": True},
        ]
        addresses, in_window = observer.correlate_probes(trx)
        public = collector.public_diagnostics({"scope_verified": True, "https_by_address": addresses})
        self.assertFalse(in_window)
        self.assertEqual(["before_test", "after_test"], [
            public["https_by_address"][family]["first_confirmed_response"]["window"]
            for family in ("ipv4_loopback", "ipv6_loopback")])
        # If both controls exist for an address, retain only the in-window one.
        observer.probes.append({**observer.probes[0], "started": "2026-12-05T00:09:36Z",
                                "finished": "2026-12-05T00:09:36.100Z"})
        addresses, in_window = observer.correlate_probes(trx)
        public = collector.public_diagnostics({"scope_verified": True, "https_by_address": addresses})
        self.assertTrue(in_window)
        self.assertEqual("during_test", public["https_by_address"]["ipv4_loopback"]["first_confirmed_response"]["window"])
        invalid_positive = observer.probes[-1]
        for mutation in ({"port": 0}, {"port": payload}, {"listener_after": None},
                         {"listener_after": (owner[0], (456, "99999"), owner[2], owner[3])}):
            observer.probes = [{**invalid_positive, **mutation}]
            addresses, _ = observer.correlate_probes(trx)
            public = collector.public_diagnostics({"scope_verified": True, "https_by_address": addresses})
            self.assertNotIn("first_confirmed_response", public["https_by_address"]["ipv4_loopback"])
            self.assertNotIn(payload, json.dumps(public))

    def test_addresses_have_separate_exact_window_states(self):
        observer = self.observer()
        observer.endpoints = {("127.0.0.1", 443), ("::1", 443)}
        observer.probes = [
            {"started": "2026-12-05T00:09:40Z", "finished": "2026-12-05T00:09:41Z",
             "address": "127.0.0.1", "curl_exit": 0, "status": 200,
             "http_200_nonempty_array": True, "dcp_running_pid_at_probe": 123, "attributable": True},
            {"started": "2026-12-05T00:09:30Z", "finished": "2026-12-05T00:09:31Z",
             "address": "::1", "curl_exit": 0, "status": 200,
             "http_200_nonempty_array": True, "dcp_running_pid_at_probe": 123, "attributable": True},
        ]
        addresses, positive = observer.correlate_probes({"startTime": START, "endTime": END})
        self.assertTrue(positive)
        self.assertEqual("confirmed_attributable_response", addresses["127.0.0.1"]["in_window_state"])
        self.assertEqual("not_sampled", addresses["::1"]["in_window_state"])

    def test_empty_sink_trace_does_not_claim_forwarder_or_waiter_subscription(self):
        source = self.folder / "sink.jsonl"
        source.write_text("\n".join(json.dumps(event) for event in [
            {"observed": "2026-12-05T00:09:30Z", "kind": "provider_opened", "content": "mywebapp1"},
            {"observed": "2026-12-05T00:10:40Z", "kind": "provider_closed", "content": ""},
        ]) + "\n")
        result, _, _ = collector.retain_forwarded(source, self.folder / "private.jsonl",
                                                 {"startTime": START, "endTime": END})
        self.assertNotIn("error", result)
        self.assertEqual("inconclusive", result["banner_delivery"])
        self.assertIsNone(result["forwarder_subscription"])
        self.assertIsNone(result["waiter_subscription"])

    def test_workflow_deadlines_reserve_upload_and_original_mtp_budget(self):
        import yaml
        workflow = yaml.safe_load((ROOT / ".github/workflows/reproduce-flaky-tests-worker-validation.yml").read_text())
        job = workflow["jobs"]["diagnose"]
        budgets = [step.get("timeout-minutes") for step in job["steps"]]
        self.assertTrue(all(type(value) is int and value > 0 for value in budgets))
        self.assertLess(sum(budgets), job["timeout-minutes"])
        test_step = next(step for step in job["steps"] if step["name"] == "Run the original regular project workload once")
        self.assertGreaterEqual(test_step["timeout-minutes"], 27)
        self.assertGreaterEqual(job["steps"][-1]["timeout-minutes"], 5)
        self.assertEqual(["--timeout", "20m"], collector.MTP_ARGS[-2:])

    def test_public_receipt_cannot_copy_arbitrary_counter_values_or_error_payloads(self):
        payload = "arbitrary-publication-probe https://example.invalid/private-body"
        details = self.select(project_trx("Failed"))
        details["project_counters"]["unrecognized"] = payload
        details["error"] = payload
        status = {"sample": "invalid_sample", "trx": details, "gap": payload,
                  "launch": [payload], "launcher_exit": 2}
        # Publication must be an explicit projection, never recursive redaction.
        public = collector.public_receipt(status)
        serialized = json.dumps(public)
        self.assertNotIn(payload, serialized)
        self.assertNotIn("https://", serialized)
        self.assertEqual(159, public["project_counters"]["executed"])

    def test_native_proc_resolver_requires_unique_inode_owner_and_stable_parent_chain(self):
        def stat(pid, ticks, parent):
            return f"{pid} (test ) process) " + " ".join(["S", str(parent)] + ["0"] * 17 + [ticks])

        row = "0: 0100007F:D431 00000000:0000 0A 0:0 00:0 0 501 0 987\n"
        inputs = {
            "/proc/123/stat": stat(123, "12345", 1),
            "/proc/456/stat": stat(456, "45678", 123),
            "/proc/123/net/tcp": "header\n" + row,
            "/proc/123/net/tcp6": "header\n",
            "/proc/123/task/123/children": "456",
            "/proc/456/task/456/children": "",
        }
        entries = {"/proc/123/fd": ["0"], "/proc/456/fd": ["3"],
                   "/proc/123/task": ["123"], "/proc/456/task": ["456"]}
        links = {"/proc/123/ns/net": "net:[1]", "/proc/456/ns/net": "net:[1]",
                 "/proc/123/fd/0": "/dev/null", "/proc/456/fd/3": "socket:[987]"}
        expected = ((123, "12345"), (456, "45678"), "987", ((123, "12345", 1), (456, "45678", 123)))
        with patch.object(collector, "proc_text", side_effect=lambda path, _: inputs[path]), \
                patch.object(collector, "bounded_entries", side_effect=lambda path, _: entries[path]), \
                patch.object(collector.os, "readlink", side_effect=lambda path: links[path]):
            self.assertEqual(expected, collector.listener_owner(123, "127.0.0.1", 54321, (123, "12345")))
            for key, value in (
                ("/proc/123/stat", stat(123, "99999", 1)),
                ("/proc/456/stat", stat(456, "45678", 789)),
                ("/proc/123/net/tcp", "header\n" + row + row.replace("987", "988")),
                ("/proc/123/net/tcp", "header\n" + row.replace("0100007F", "00000000")),
            ):
                previous = inputs[key]
                inputs[key] = value
                with self.subTest(mutation=key, value=value):
                    self.assertIsNone(collector.listener_owner(123, "127.0.0.1", 54321, (123, "12345")))
                inputs[key] = previous
            links["/proc/456/fd/3"] = "socket:[988]"
            self.assertIsNone(collector.listener_owner(123, "127.0.0.1", 54321, (123, "12345")))

    def test_owner_identity_change_during_probe_cannot_confirm_response(self):
        observer = self.observer()
        observer.executable = "/mywebapp1-abc123"
        observer.backend = (observer.executable, "localhost", 54321)
        observer.run = {"state": "Running", "pid": 123}
        observer.live_process = True
        observer.process_identity = (123, "12345")
        observer.endpoints = {("127.0.0.1", 443)}
        owner = ((123, "12345"), (456, "45678"), "987", ((123, "12345", 1), (456, "45678", 123)))
        response = {"started": "2026-12-05T00:09:40Z", "finished": "2026-12-05T00:09:41Z",
                    "address": "127.0.0.1", "port": 54321, "curl_exit": 0, "status": 200,
                    "http_200_nonempty_array": True}
        for after in (None, (owner[0], (456, "99999"), owner[2], owner[3])):
            with self.subTest(after=after), patch.object(collector, "listener_owner", side_effect=[owner, after]), \
                    patch.object(collector, "probe", return_value=response.copy()):
                observer.last_probe.clear()
                observer.probes.clear()
                observer.probe_endpoints()
                states, positive = observer.correlate_probes({"startTime": START, "endTime": END})
                self.assertFalse(positive)
                self.assertEqual("transport_indeterminate", states["127.0.0.1"]["in_window_state"])

    def test_empty_proxy_backend_config_never_authorizes_a_probe(self):
        observer = self.observer()
        observer.executable = "/mywebapp1-abc123"
        observer.run = {"state": "Running", "pid": 123}
        observer.live_process = True
        observer.process_identity = (123, "12345")
        observer.accept({"msg": "Service proxy started", "Service": "/mywebapp1-https",
                         "ProxyListenAddress": "127.0.0.1", "ProxyListenPort": 443, "ts": START})
        observer.accept({"msg": "Initial endpoint configuration loaded",
                         "Service": {"name": "mywebapp1-https"}, "Config": "[]", "ts": START})
        with patch.object(collector, "probe", side_effect=AssertionError("proxy is not a backend")):
            observer.probe_endpoints()
        event = {"msg": "New Endpoint(s) created", "ServiceName": "mywebapp1-https",
                 "Executable": observer.executable, "Workload": observer.executable, "ts": START,
                 "Endpoints": "['/mywebapp1-abc123-endpoint (Service: /mywebapp1-https, Address: localhost, Port: 54321)']"}
        observer.accept(event)
        self.assertEqual((observer.executable, "localhost", 54321), observer.backend)
        event["Endpoints"] = event["Endpoints"].replace("54321", "54322")
        observer.accept(event)
        self.assertTrue(observer.backend_invalid)
        with patch.object(collector, "probe", side_effect=AssertionError("changed backend must stay unknown")):
            observer.probe_endpoints()

    def test_verified_fixture_shutdown_freezes_capture_and_malformed_marker_fails_closed(self):
        observer = self.observer()
        marker = {"entryPoint": "Projects.TestingAppHost1_AppHost", "processId": 123,
                  "instance": "a" * 32, "observed": START}
        (observer.folder.parent / "fixture.json").write_text(json.dumps(marker))
        (observer.folder.parent / "fixture-ended.json").write_text(json.dumps({**marker, "observed": END}))
        observer.observe()
        self.assertTrue(observer.closed)
        observations = observer.observations
        with patch.object(observer, "read_controller", side_effect=AssertionError("closed fixture reread")):
            for _ in range(600):
                observer.observe()
        self.assertEqual(observations, observer.observations)
        # A separate instance's incomplete published marker is invalid, not retried.
        (observer.folder.parent / "fixture.json").write_text("{")
        other = collector.DcpEvidence(observer.folder, observer.evidence, self.folder)
        other.observe()
        self.assertTrue(other.invalid)

    def test_raw_stage_output_is_bounded_private_and_failed_exit_is_preserved(self):
        incident = self.folder / "incident"
        incident.mkdir()
        (self.folder / "baseline-private").mkdir()
        payload = "arbitrary-private-stage-output https://example.invalid/body"
        script = incident / "dotnet.sh"
        script.write_text("#!/usr/bin/env python3\nimport sys\n"
                          f"sys.stdout.write({payload!r} * 100000)\nsys.stderr.write({payload!r})\nraise SystemExit(3)\n")
        script.chmod(0o700)
        original = Path.cwd()
        try:
            os.chdir(self.folder)
            self.assertEqual(3, collector.run_stage("prerequisites"))
            retained = Path("baseline-private/prerequisites-0.log")
            self.assertEqual(collector.LOG_LIMIT, retained.stat().st_size)
            self.assertIn(payload, retained.read_text())
            collector.finalize_private()
            self.assertFalse(retained.exists())
        finally:
            os.chdir(original)

    def test_public_diagnostics_drop_free_form_payloads_and_require_verified_scope(self):
        payload = "private-marker https://example.invalid/body\narbitrary-stack"
        summary = {
            "fixture_observed": True, "scope_verified": False, "fixture_shutdown_observed": True,
            "gap_count": 1, "raw_streams_observed": ["out", "err", payload],
            "marker": {"content": payload}, "gaps": [payload],
            "sink": {"records": 2, "records_during_test": 0, "content": payload,
                     "error": payload, "failure_reason": payload},
            "dcp_milestones": {"scope": "verified", "windows": {"run_running": ["during_test", payload],
                                                                 payload: ["during_test"]}},
            "https_by_address": {
                "127.0.0.1": {"in_window_state": "confirmed_attributable_response",
                             "attempts_by_window": {"during_test": 1, payload: 100},
                             "first_success_during_test_with_running_pid": {
                                 "started": "2026-12-05T00:09:40Z",
                                 "finished": "2026-12-05T00:09:41Z", "body": payload,
                                 "listener_before": [payload], "listener_after": [payload]}},
                payload: {"content": payload},
            },
        }
        public = collector.public_diagnostics(summary)
        self.assertNotIn(payload, json.dumps(public))
        self.assertEqual(["out", "err"], public["raw_streams_observed"])
        self.assertEqual("transport_indeterminate", public["https_by_address"]["ipv4_loopback"]["in_window_state"])
        self.assertFalse(public["scope_verified"])
        self.assertNotIn("first_confirmed_response", public["https_by_address"]["ipv4_loopback"])
        self.assertEqual({"scope": "incomplete", "windows": {}}, public["dcp_milestones"])
        self.assertEqual("unknown", public["sink"]["failure_reason"])
        scoped = collector.public_diagnostics({**summary, "scope_verified": True})
        self.assertEqual({"scope": "verified", "windows": {"run_running": ["during_test"]}}, scoped["dcp_milestones"])

    def test_linux_proc_inputs_enforce_bounded_reads_and_directories(self):
        path = self.folder / "bounded-proc"
        path.write_text("a" * 17)
        with self.assertRaises(ValueError):
            collector.proc_text(path, 16)
        directory = self.folder / "bounded-fd"
        directory.mkdir()
        for value in ("0", "1", "2"):
            (directory / value).touch()
        with self.assertRaises(ValueError):
            collector.bounded_entries(directory, 2)


class OverlayTests(unittest.TestCase):
    def test_overlay_rejects_source_drift_and_only_rewrites_fixture(self):
        source = subprocess.check_output(
            ["git", "--no-pager", "-C", str(ROOT), "show", f"{overlay.INCIDENT}:{overlay.FIXTURE}"], text=True)
        generated = overlay.overlay_sources(source)
        self.assertEqual({overlay.FIXTURE}, set(generated))
        with self.assertRaises(ValueError):
            overlay.overlay_sources(source.replace("base.OnBuilderCreated(applicationBuilder);", ""))

    def test_identity_verifier_rejects_source_scope_and_blob_drift(self):
        folder = ROOT / "artifacts/timeout-baseline/offline" / uuid.uuid4().hex
        folder.mkdir(parents=True)
        receipt = {"incident": overlay.INCIDENT, "overlay": "overlay-blob", "files": {
            overlay.FIXTURE: {"original": "original-blob", "overlaid": "patched-blob"}}}
        (folder / "overlay.json").write_text(json.dumps(receipt))
        answers = {("rev-parse", "HEAD"): overlay.INCIDENT, ("diff", "--name-only"): overlay.FIXTURE,
                   ("diff", "--cached", "--name-only"): "", ("ls-files", "--others", "--exclude-standard"): "",
                   ("rev-parse", f"HEAD:{overlay.FIXTURE}"): "original-blob",
                   ("hash-object", overlay.FIXTURE): "patched-blob"}
        try:
            with patch.object(overlay, "git_blob", return_value="overlay-blob"), \
                    patch.object(overlay, "git", side_effect=lambda *args: answers[args]):
                overlay.verify(folder)
                for key, bad in (
                    (("rev-parse", "HEAD"), "other-commit"),
                    (("diff", "--name-only"), overlay.FIXTURE + "\nsrc/Aspire.Hosting/Changed.cs"),
                    (("diff", "--cached", "--name-only"), "src/Aspire.Hosting/Changed.cs"),
                    (("ls-files", "--others", "--exclude-standard"), "unexpected.cs"),
                    (("hash-object", overlay.FIXTURE), "other-overlay")):
                    old = answers[key]
                    answers[key] = bad
                    with self.subTest(key=key), self.assertRaises(ValueError):
                        overlay.verify(folder)
                    answers[key] = old
        finally:
            shutil.rmtree(folder)


if __name__ == "__main__":
    unittest.main()
