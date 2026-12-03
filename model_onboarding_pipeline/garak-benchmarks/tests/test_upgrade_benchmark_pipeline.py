import copy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "upgrade-benchmark-pipeline.py"
spec = spec_from_file_location("upgrade_benchmark_pipeline", path)
upgrade = module_from_spec(spec)
spec.loader.exec_module(upgrade)


def binding(name, value):
    return {"name": name, "value": value}


def task(name, **values):
    return {"name": name, "taskRef": {"name": name}, **values}


def sample():
    reporter, submitter, gate = upgrade.REPORTER, upgrade.SUBMITTER, upgrade.GATE
    opt_in = [{"input": "$(params.run-garak-benchmarks)", "operator": "in", "values": ["true"]}]
    params = [binding("intake-uid", "$(context.pipelineRun.uid)"),
              binding("model-digest", "$(tasks.prepare-modelcar.results.internal-modelcar-digest)"),
              binding("benchmark-id", "$(params.garak-benchmark-id)"),
              binding("benchmark-ids", "$(params.garak-benchmark-ids)")]
    submit_params = [*params, binding("model-name", "$(params.model-name)"),
                     binding("target-namespace", "$(params.target-namespace)"),
                     binding("target", "http://$(params.model-name)-predictor.$(params.target-namespace).svc.cluster.local:8080/v1")]
    nodes = [task("prepare-modelcar"), task("openshift-qa-eval"),
             task("garak-owasp-scan", when=[
                 {"input": "$(params.run-garak-owasp)", "operator": "in", "values": ["true"]},
                 {"input": "$(params.run-garak-benchmarks)", "operator": "notin", "values": ["true"]}]),
             task(submitter, when=copy.deepcopy(opt_in), runAfter=["openshift-qa-eval"], params=submit_params,
                  onError="continue"),
             task(reporter, when=copy.deepcopy(opt_in), runAfter=["openshift-qa-eval", submitter], params=params, timeout="5h15m0s"),
             task("teardown-model", runAfter=["garak-owasp-scan", reporter]),
             task("publish-modelcar", runAfter=["teardown-model"]),
             task(gate, when=opt_in, runAfter=["publish-modelcar"],
                  params=[binding("scan-state", f"$(tasks.{reporter}.results.scan-state)"),
                          binding(upgrade.FAIL_ON_CRITERIA, f"$(params.{upgrade.FAIL_ON_CRITERIA})")]),
             task(upgrade.HANDOFF, runAfter=["publish-modelcar", gate])]
    return {"metadata": {"resourceVersion": "321"}, "spec": {"tasks": nodes, "params": [
        {"name": "run-garak-benchmarks", "type": "string", "default": "false"},
        {"name": "garak-benchmark-ids", "type": "string", "default": ""},
        {"name": "garak-benchmark-id", "type": "string", "default": ""},
        {"name": upgrade.FAIL_ON_CRITERIA, "type": "string", "default": "false"}]}}


def node(doc, name):
    return upgrade.indexed(doc["spec"]["tasks"])[name][1]


def earlier_install():
    doc = sample()
    del doc["spec"]["params"][-2:]
    doc["spec"]["tasks"].remove(node(doc, upgrade.GATE))
    node(doc, upgrade.REPORTER)["params"].pop(2)
    node(doc, upgrade.REPORTER)["timeout"] = "15m0s"
    node(doc, upgrade.REPORTER)["runAfter"].remove(upgrade.SUBMITTER)
    node(doc, upgrade.HANDOFF)["runAfter"].remove(upgrade.GATE)
    doc["spec"]["tasks"].remove(node(doc, upgrade.SUBMITTER))
    return doc


def apply(doc, ops):
    result = copy.deepcopy(doc)
    for op in ops:
        collection = result
        *parents, key = op["path"].strip("/").split("/")
        for part in parents:
            collection = collection[int(part)] if isinstance(collection, list) else collection[part]
        if op["op"] == "test":
            assert collection[key] == op["value"]
        elif op["op"] == "replace":
            assert key in collection
            collection[key] = op["value"]
        else:
            assert op["op"] == "add" and key == "-"
            collection.append(op["value"])
    return result


class TestUpgrade(unittest.TestCase):
    def test_preserve_custom_defaults_and_idempotence(self):
        desired, live = sample(), earlier_install()
        live["spec"]["tasks"].reverse()
        node(live, upgrade.REPORTER)["timeout"] = "31m0s"
        node(live, upgrade.HANDOFF)["runAfter"].append("site-image-sign")
        live["spec"]["params"].append({"name": "site-region", "default": "a"})
        ops = upgrade.changes(live, desired)
        self.assertEqual(len(ops), 8)
        self.assertEqual(ops[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "321"})
        updated = apply(live, ops)
        self.assertEqual(node(updated, upgrade.REPORTER)["timeout"], "31m0s")
        self.assertIn("site-image-sign", node(updated, upgrade.HANDOFF)["runAfter"])
        self.assertIn({"name": "site-region", "default": "a"}, updated["spec"]["params"])
        self.assertEqual(upgrade.changes(updated, desired), [])
        live["metadata"]["resourceVersion"] = "322"
        with self.assertRaises(AssertionError):
            apply(live, ops)

    def test_only_previous_timeout_defaults_are_migrated(self):
        previous_defaults = ("15m", "15m0s", "70m", "70m0s", "1h10m", "1h10m0s")
        for timeout in (*previous_defaults, "5h15m0s", None, "40m", "6h0m0s"):
            with self.subTest(timeout=timeout):
                desired, live = sample(), earlier_install()
                if timeout is None:
                    node(live, upgrade.REPORTER).pop("timeout")
                else:
                    node(live, upgrade.REPORTER)["timeout"] = timeout
                updated = apply(live, upgrade.changes(live, desired))
                expected = "5h15m0s" if timeout in previous_defaults else timeout
                self.assertEqual(node(updated, upgrade.REPORTER).get("timeout"), expected)
                self.assertEqual(upgrade.changes(updated, desired), [])

    def test_existing_gate_gains_policy_and_upgrades_idempotently(self):
        desired, live = sample(), sample()
        live["spec"]["params"].pop()
        node(live, upgrade.GATE)["params"].pop()
        updated = apply(live, upgrade.changes(live, desired))
        self.assertEqual(updated, desired)
        self.assertEqual(upgrade.changes(updated, desired), [])

    def test_conflicting_binding_or_gate_fails(self):
        desired, live = sample(), earlier_install()
        node(live, upgrade.REPORTER)["params"].append(binding("benchmark-id", "site-hardcoded"))
        with self.assertRaisesRegex(ValueError, "Conflicting reporter"):
            upgrade.changes(live, desired)
        live = copy.deepcopy(desired)
        node(live, upgrade.GATE)["onError"] = "continue"
        with self.assertRaisesRegex(ValueError, "failure handling"):
            upgrade.changes(live, desired)
        node(live, upgrade.GATE).pop("onError")
        node(live, upgrade.GATE)["params"][0]["value"] = "complete"
        with self.assertRaisesRegex(ValueError, "Conflicting gate"):
            upgrade.changes(live, desired)

    def test_original_installer_bootstrap(self):
        desired, live = sample(), earlier_install()
        live["spec"]["params"].clear()
        live["spec"]["tasks"].remove(node(live, upgrade.REPORTER))
        node(live, "teardown-model")["runAfter"].remove(upgrade.REPORTER)
        node(live, "garak-owasp-scan")["when"].pop()
        upgraded = apply(live, upgrade.changes(live, desired))
        self.assertEqual(upgrade.changes(upgraded, desired), [])
        self.assertEqual(node(upgraded, upgrade.GATE), node(desired, upgrade.GATE))
        self.assertEqual(node(upgraded, upgrade.REPORTER), node(desired, upgrade.REPORTER))

    def test_dry_run_precedes_optional_apply(self):
        ready_reporter = {"spec": {"params": [{"name": "benchmark-id"}, {"name": "benchmark-ids"}],
                                   "results": [{"name": "scan-state"}]}}
        ready_gate = {"spec": {"params": [{"name": "scan-state"}, {"name": upgrade.FAIL_ON_CRITERIA}]}}
        ready_submitter = {"metadata": {"name": upgrade.SUBMITTER}, "spec": {
            "params": [{"name": name} for name in ("intake-uid", "model-digest", "benchmark-id",
                "benchmark-ids", "model-name", "target-namespace", "target")],
            "results": [{"name": "evalhub-job-id"}]}}
        for persist in (False, True):
            with self.subTest(persist=persist), patch.object(upgrade, "resource", side_effect=[
                sample(), earlier_install(), ready_reporter, ready_gate, ready_submitter
            ]), patch.object(upgrade.subprocess, "run") as run, patch("builtins.print"):
                upgrade.install("site-namespace", persist)
                calls = [call.args[0] for call in run.call_args_list]
                self.assertEqual(len(calls), 2 if persist else 1)
                self.assertEqual(calls[0][:3], ["oc", "-n", "site-namespace"])
                self.assertEqual(calls[0][-1], "--dry-run=server")
                if persist:
                    self.assertEqual(calls[0][:-1], calls[1])


if __name__ == "__main__":
    unittest.main()
