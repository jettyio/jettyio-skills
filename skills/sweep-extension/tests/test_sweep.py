#!/usr/bin/env python3
"""Offline tests for the sweep's plan and aggregation rules. No network.

    python3 tests/test_sweep.py
"""

import json
import os
import sys
import subprocess
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import sweep  # noqa: E402
import sweep_parent as sp  # noqa: E402


def plan(configs=2, attempts=1, max_runs=0, skip=None):
    cfgs = [{"config_id": "cfg%d" % i, "agent": "claude-code" if i == 0 else "codex", "model": "m%d" % i,
             "model_provider": "p", "snapshot": "python312-uv", "skip_reason": None} for i in range(configs)]
    if skip is not None:
        cfgs[skip]["skip_reason"] = "unsupported_config"
    return {"sut": {"type": "mcp", "name": "acme-mcp"}, "collection": "c", "cell_task": "t", "setup_id": "default",
            "attempts": attempts, "max_runs": max_runs, "configs": cfgs,
            "cases": [{"case_id": "list-projects", "revision": 1, "name": "List", "checks": [{"id": "answer-saved", "name": "answer-saved", "gating": True}]},
                      {"case_id": "create-ticket", "revision": 3, "name": "Create", "checks": [
                          {"id": "answer-saved", "gating": True}, {"id": "id-reported", "gating": True},
                          {"id": "style", "gating": False}, {"id": "codex-only", "gating": True, "applies_to": ["codex"]}]}]}


def entries(**status):
    return [{"kind": "code_check", "id": k.replace("__", "."), "status": v, "message": "m"} for k, v in status.items()]


def ended(cells):
    for c in cells:
        if c["state"] == "planned":
            c.update(state="ended", launches=[{"trajectory_id": "t-" + c["config_id"]}])
    return cells


GOOD = {"list-projects__answer-saved": "pass", "create-ticket__answer-saved": "pass", "create-ticket__id-reported": "pass",
        "create-ticket__style": "fail", "outputs-exist": "pass", "manifest-complete": "pass"}


def data(checks, skipped=None):
    cases = [{"case_id": "list-projects", "revision": 1, "state": "ran"},
             {"case_id": "create-ticket", "revision": 3, "state": "skipped" if skipped else "ran", "skip_reason": skipped}]
    return {"checks": entries(**checks), "trajectory_id": "tid", "cost_usd": 0.5, "duration_seconds": 100,
            "manifest": {"sut_version": "1.4.2", "agent_version": "2.0.1", "cases": cases}}


class Plan(unittest.TestCase):
    def test_cells_are_configs_times_attempts(self):
        self.assertEqual(len(sp.build_cells(plan(configs=3, attempts=2))), 6)

    def test_run_cap_skips_rather_than_drops(self):
        cells = sp.build_cells(plan(configs=3, attempts=2, max_runs=3))
        self.assertEqual([c["state"] for c in cells], ["planned"] * 3 + ["skipped"] * 3)
        self.assertEqual({c["skip_reason"] for c in cells if c["state"] == "skipped"}, {"budget"})
        self.assertEqual({c["attempt"] for c in cells if c["state"] == "planned"}, {1})

    def test_unsupported_config_is_planned_as_skipped_and_costs_no_run(self):
        cells = sp.build_cells(plan(configs=2, max_runs=1, skip=0))
        self.assertEqual([(c["state"], c["skip_reason"]) for c in cells], [("skipped", "unsupported_config"), ("planned", None)])

    def test_mcp_support_matrix(self):
        target = {"type": "mcp", "needs_token": True}
        skip = {a: sweep.support(target, {"agent": a}) for a in ("claude-code", "gemini-cli", "antigravity", "opencode", "codex", "pi")}
        self.assertEqual([a for a, s in skip.items() if s is None], ["claude-code", "gemini-cli", "antigravity", "opencode", "codex"])
        self.assertEqual(sweep.support({"type": "mcp", "needs_token": False}, {"agent": "pi"}), "unsupported_config")
        self.assertIsNone(sweep.support({"type": "cli"}, {"agent": "codex"}))

    def test_cloudflare_gateway_support_matrix(self):
        cli = {"type": "cli"}
        can = lambda pair: sp.support(cli, sp.parse_config(pair)) is None
        self.assertEqual([can(p) for p in ("claude-code:anthropic/claude-sonnet-5.5@cloudflare", "codex:openai/gpt-6.1-sol@cloudflare",
                                           "codex:gpt-6.1-sol@cloudflare", "opencode:anthropic/claude-haiku-5.5@cloudflare",
                                           "opencode:openai/gpt-6.1-sol@cloudflare", "pi:anthropic/claude-haiku-5.5@cloudflare")], [True] * 6)
        self.assertEqual([can(p) for p in ("codex:anthropic/claude-sonnet-5.5@cloudflare", "claude-code:openai/gpt-6.1-sol@cloudflare",
                                           "gemini-cli:gemini-3.1-pro-preview@cloudflare", "antigravity:gemini-3.7-flash@cloudflare",
                                           "opencode:google/gemini-4-neon@cloudflare", "opencode:z-ai/glm-5.4@cloudflare")], [False] * 6)
        # The same pairs through another provider are not the gateway's business.
        self.assertTrue(can("codex:anthropic/claude-sonnet-5.5@openrouter") and can("gemini-cli:gemini-3.1-pro-preview@google"))
        self.assertIn("opencode, pi", sp.why_unsupported(cli, sp.parse_config("codex:anthropic/claude-sonnet-5.5@cloudflare")))
        # Both rules hold for an MCP target: pi could use the gateway, but has no MCP client.
        self.assertIn("no MCP client", sp.why_unsupported({"type": "mcp"}, sp.parse_config("pi:anthropic/claude-haiku-5.5@cloudflare")))
        # A run's own choice is checked the same way: planned as skipped, never started.
        got, _ = sp.effective_plan(plan(), "codex:anthropic/claude-sonnet-5.5@cloudflare,opencode:anthropic/claude-sonnet-5.5@cloudflare")
        self.assertEqual([c["state"] for c in sp.build_cells(got)], ["skipped", "planned"])

    def test_config_shorthand(self):
        c = sweep.parse_config("claude-code:anthropic/claude-sonnet-5.5")
        self.assertEqual((c["config_id"], c["model_provider"]), ("claude-code_sonnet-5-5", "openrouter"))
        self.assertEqual(sweep.parse_config("claude-code:claude-sonnet-5-5")["model_provider"], "anthropic")
        self.assertEqual(sweep.parse_config("codex:gpt-6.1-sol")["config_id"], "codex_gpt-6-1-sol")
        self.assertEqual(sweep.parse_config("codex:gpt-6.1-sol@openrouter")["model_provider"], "openrouter")
        self.assertEqual([c["agent"] for c in sweep.split_configs("claude-code:claude-sonnet-5-5,codex:gpt-6.1-sol")], ["claude-code", "codex"])


class RunChoices(unittest.TestCase):
    """What one run may change (configurations, attempts, run cap) on top of the compiled plan."""

    def base(self, **kw):
        p = plan(**kw)
        p["configs"] = [dict(sp.parse_config("claude-code:anthropic/claude-sonnet-5.5"), skip_reason=None, snapshot="custom-snap"),
                        dict(sp.parse_config("codex:gpt-6.1-sol"), skip_reason=None)]
        return p

    def test_no_override_is_the_compiled_plan(self):
        base = self.base(max_runs=4)
        for given in ({}, {"configs": "", "attempts": " ", "max_runs": None}, {"configs": "{{configs}}", "attempts": "{{attempts}}"},
                      {"configs": ",".join(sp.config_text(c) for c in base["configs"]), "attempts": "1", "max_runs": "4"}):
            got, changes = sp.effective_plan(base, **given)
            self.assertEqual((changes, got["configs"], got["attempts"], got["max_runs"]), ([], base["configs"], 1, 4), given)
        self.assertEqual(base, self.base(max_runs=4))  # the compiled plan itself is never changed

    def test_a_run_can_drop_a_pair_and_change_attempts_and_the_cap(self):
        got, changes = sp.effective_plan(self.base(), "codex:gpt-6.1-sol@openai", "2", "1")
        self.assertEqual(([c["config_id"] for c in got["configs"]], got["attempts"], got["max_runs"]), (["codex_gpt-6-1-sol"], 2, 1))
        self.assertEqual(len(changes), 3)
        self.assertEqual([(c["state"], c["skip_reason"]) for c in sp.build_cells(got)], [("planned", None), ("skipped", "budget")])

    def test_a_compiled_pair_keeps_its_snapshot_and_a_new_pair_is_checked(self):
        got, _ = sp.effective_plan(self.base(), "claude-code:anthropic/claude-sonnet-5.5@openrouter,pi:glm-5.4,opencode:z-ai/glm-5.4")
        by_id = {c["config_id"]: c for c in got["configs"]}
        self.assertEqual(by_id["claude-code_sonnet-5-5"]["snapshot"], "custom-snap")
        # The system under test is an MCP server and pi has no MCP client: planned, shown, never started.
        self.assertEqual((by_id["pi_glm-5-4"]["skip_reason"], by_id["opencode_glm-5-4"]["skip_reason"]), ("unsupported_config", None))
        self.assertEqual([c["state"] for c in sp.build_cells(got)], ["planned", "skipped", "planned"])
        # The same model through another provider is another pair, not the compiled one.
        other, changes = sp.effective_plan(self.base(), "claude-code:anthropic/claude-sonnet-5.5@anthropic")
        self.assertEqual((other["configs"][0]["snapshot"], len(changes)), ("python312-uv", 1))

    def test_choices_that_cannot_be_read_are_refused(self):
        for given, word in (({"configs": "sonnet"}, "agent:model"), ({"configs": "cursor:gpt-6.1-sol"}, "not an agent"),
                            ({"configs": "codex:gpt-6.1-sol,codex:gpt-6.1-sol@openai"}, "twice"), ({"attempts": "two"}, "whole number"),
                            ({"attempts": "0"}, "1 or more"), ({"max_runs": "-1"}, "0 or more"), ({"attempts": "40"}, "at most"),
                            ({"configs": "codex:gpt-6.1-sol@openai,broken"}, "agent:model"),
                            ({"attempts": "10000000", "max_runs": "1"}, "cells")):
            with self.assertRaises(ValueError) as caught:
                sp.effective_plan(self.base(), **given)
            self.assertIn(word, str(caught.exception), given)
        # The cap is what keeps a large number of attempts affordable.
        got, _ = sp.effective_plan(self.base(), attempts="40", max_runs="6")
        self.assertEqual(len([c for c in sp.build_cells(got) if c["state"] == "planned"]), 6)

    def test_the_plan_step_writes_the_plan_a_run_uses_and_refuses_a_changed_copy(self):
        base = self.base(max_runs=4)
        block, fingerprint = sweep.plan_block(base)
        written = json.loads(block.split("<<'%s'\n" % sweep.PLAN_HEREDOC, 1)[1].rsplit("\n%s\n" % sweep.PLAN_HEREDOC, 1)[0])
        self.assertEqual((written, sp.plan_sha(written)), (base, fingerprint))
        self.assertEqual(sp.plan_sha(json.loads(json.dumps(base, indent=4, sort_keys=True))), fingerprint)  # whitespace and key order do not matter
        keep = dict(os.environ)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                results = os.path.join(tmp, "results")
                os.environ.update(RESULTS_DIR=results, SWEEP_PLAN=os.path.join(tmp, "plan.json"), SWEEP_PLAN_BASE=os.path.join(tmp, "plan.base.json"),
                                  SWEEP_PLAN_SHA=fingerprint, SWEEP_CONFIGS="codex:gpt-6.1-sol", SWEEP_ATTEMPTS="{{attempts}}", SWEEP_MAX_RUNS="")
                sp.write_json(os.environ["SWEEP_PLAN_BASE"], dict(base, attempts=3))
                self.assertEqual(sp.cmd_plan(), 2)          # not the plan the runbook gave
                self.assertFalse(os.path.exists(os.environ["SWEEP_PLAN"]))
                sp.write_json(os.environ["SWEEP_PLAN_BASE"], base)
                self.assertEqual(sp.cmd_plan(), 0)
                used = sp.read_json(os.environ["SWEEP_PLAN"])
                self.assertEqual(([c["config_id"] for c in used["configs"]], used["attempts"], len(used["overrides"])), (["codex_gpt-6-1-sol"], 1, 1))
                self.assertEqual(sp.read_json(os.path.join(results, sp.PLAN_FILE)), used)   # the run keeps a record of it
                os.environ["SWEEP_CONFIGS"] = "cursor:x"
                self.assertEqual(sp.cmd_plan(), 2)
                # Once the sweep has started, a second call changes nothing.
                sp.write_json(os.path.join(results, sp.STATE_FILE), {"sweep_id": "s", "cells": []})
                os.environ["SWEEP_CONFIGS"] = "claude-code:anthropic/claude-sonnet-5.5"
                self.assertEqual(sp.cmd_plan(), 0)
                self.assertEqual(sp.read_json(os.environ["SWEEP_PLAN"]), used)
            finally:
                os.environ.clear()
                os.environ.update(keep)


class Orchestrator(unittest.TestCase):
    """What the parent does when Jetty does not answer, or a step is run out of turn."""

    class Api:
        def __init__(self, answers):
            self.answers, self.calls = answers, []

        def json(self, method, path, body=None):
            self.calls.append((method, path))
            for part, answer in self.answers:
                if part in path:
                    return answer
            return 500, None

        def request(self, method, path, body=None, timeout=120):
            self.calls.append((method, path))
            return 200, b""

    def in_sandbox(self, p):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"RESULTS_DIR": os.path.join(tmp.name, "results"), "SWEEP_PLAN": os.path.join(tmp.name, "plan.json"),
                                           "SWEEP_ID": "swp_test", "JETTY_API_TOKEN": "t", "WAIT_BLOCK_SEC": "1"})
        env.start()
        self.addCleanup(env.stop)
        sp.write_json(os.environ["SWEEP_PLAN"], p)
        return tmp.name

    def test_no_cell_is_started_when_earlier_runs_cannot_be_listed(self):
        self.in_sandbox(plan(configs=2))
        api = self.Api([("/query", (503, None))])
        with mock.patch.object(sp, "api_from_env", return_value=api), self.assertRaises(SystemExit):
            sp.cmd_launch()
        self.assertFalse([c for c in api.calls if "/api/v1/run/" in c[1]])

    def test_wait_does_not_finish_over_cells_that_were_never_started(self):
        self.in_sandbox(plan(configs=2))
        state = sp.load_state(sp.load_plan())
        state["cells"][0].update(state="ended", launches=[{"trajectory_id": "t0"}])
        sp.save_state(state)
        with mock.patch.object(sp, "api_from_env", return_value=self.Api([])):
            self.assertEqual(sp.cmd_wait(), sp.LAUNCH_INCOMPLETE)

    def test_a_run_of_another_attempt_is_not_scored_as_this_one(self):
        self.in_sandbox(plan(configs=1, attempts=2))
        state = sp.load_state(sp.load_plan())
        for cell in state["cells"]:
            cell.update(state="running", launches=[{"trajectory_id": "t%d" % cell["attempt"], "workflow_id": "w", "status": "pending", "vars_applied": None}])
        sp.save_state(state)
        record = {"status": "completed", "init_params": {"vars": {"config_id": "cfg0", "sweep_id": "swp_test", "attempt": "1"}},
                  "steps": {"run": {"outputs": {"success": True}}}}
        with mock.patch.object(sp, "api_from_env", return_value=self.Api([("/trajectory/", (200, record))])):
            self.assertEqual(sp.cmd_wait(), 0)
        cells = sp.load_state(sp.load_plan())["cells"]
        self.assertEqual([(c["state"], c["error_class"]) for c in cells], [("ended", None), ("error", "vars_not_applied")])

    def test_results_that_cannot_be_read_are_not_scored_as_missing(self):
        self.in_sandbox(plan(configs=1))
        state = sp.load_state(sp.load_plan())
        state["cells"][0].update(state="ended", launches=[{"trajectory_id": "t0"}])
        sp.save_state(state)
        with mock.patch.object(sp, "api_from_env", return_value=self.Api([("/trajectory/", (502, None))])), mock.patch.object(sp.time, "sleep"):
            self.assertEqual(sp.cmd_aggregate(), sp.COLLECT_FAILED)
        self.assertFalse(os.path.exists(sp.rpath(sp.REPORT_FILE)))

    def test_a_started_sweep_keeps_the_plan_it_started_with(self):
        tmp = self.in_sandbox(plan(configs=2))
        started = sp.load_plan()
        sp.write_json(sp.rpath(sp.PLAN_FILE), started)
        sp.load_state(started)
        os.remove(os.environ["SWEEP_PLAN"])
        sp.write_json(os.path.join(tmp, "plan.base.json"), plan(configs=1))
        with mock.patch.dict(os.environ, {"SWEEP_PLAN_BASE": os.path.join(tmp, "plan.base.json")}):
            self.assertEqual(sp.cmd_plan(), 0)
            self.assertEqual(sp.load_plan(), started)          # restored, not rebuilt from the new choices
            os.remove(sp.rpath(sp.PLAN_FILE))
            self.assertEqual(sp.cmd_plan(), 2)                 # the plan it started with is gone: stop, do not replace it


class Runs(unittest.TestCase):
    """One run row per test case (a code check), configuration and attempt."""

    def runs(self, p, cells, cell_data):
        return sp.build_runs(p, "swp_1", cells, cell_data)

    def find(self, runs, test_case_id, config_id, attempt=1):
        return [r for r in runs if (r["test_case_id"], r["config_id"], r["attempt"]) == (test_case_id, config_id, attempt)][0]

    def test_every_code_check_is_a_test_case_with_a_row_per_configuration(self):
        p = plan()
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": data(GOOD), "cfg1#1": data(dict(GOOD, **{"create-ticket__codex-only": "pass"}))})
        tests = [t["test_case_id"] for t in sp.list_test_cases(p)]
        self.assertEqual(tests, ["outputs-exist", "manifest-complete", "list-projects.answer-saved", "create-ticket.answer-saved",
                                 "create-ticket.id-reported", "create-ticket.style", "create-ticket.codex-only"])
        self.assertEqual(len(runs), len(tests) * 2)
        r = self.find(runs, "create-ticket.id-reported", "cfg0")
        self.assertEqual((r["state"], r["status"], r["case_revision"], r["sut_version"], r["agent_version"]),
                         ("finished", "pass", 3, "1.4.2", "2.0.1"))
        self.assertEqual(self.find(runs, "outputs-exist", "cfg0")["gating"], False)
        self.assertEqual(sp.gate_of(runs)["verdict"], "pass")

    def test_a_check_for_other_agents_is_not_scored_and_a_non_gating_fail_does_not_fail_the_gate(self):
        p = plan()
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": data(GOOD), "cfg1#1": data(dict(GOOD, **{"create-ticket__codex-only": "pass"}))})
        self.assertEqual((self.find(runs, "create-ticket.codex-only", "cfg0")["state"], self.find(runs, "create-ticket.codex-only", "cfg1")["status"]),
                         ("not_scored", "pass"))
        self.assertEqual((self.find(runs, "create-ticket.style", "cfg0")["status"], sp.gate_of(runs)["verdict"]), ("fail", "pass"))

    def test_planted_failure_is_a_finished_fail_and_fails_the_gate(self):
        p = plan()
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": data(dict(GOOD, **{"create-ticket__id-reported": "fail"})),
                                                       "cfg1#1": data(dict(GOOD, **{"create-ticket__codex-only": "pass"}))})
        r = self.find(runs, "create-ticket.id-reported", "cfg0")
        self.assertEqual((r["state"], r["status"], r["error_class"], sp.mark_of(r)), ("finished", "fail", None, "fail"))
        gate = sp.gate_of(runs)
        self.assertEqual((gate["verdict"], gate["failing_test_cases"], gate["runs_with_no_verdict"]), ("fail", 1, 0))

    def test_a_declared_check_with_no_entry_is_an_error_not_a_pass(self):
        p = plan()
        checks = dict(GOOD)
        del checks["create-ticket__id-reported"]
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": data(checks), "cfg1#1": data(GOOD)})
        r = self.find(runs, "create-ticket.id-reported", "cfg0")
        self.assertEqual((r["state"], r["status"], sp.gate_of(runs)["verdict"]), ("finished", "error", "fail"))

    def test_outage_is_an_error_with_no_status_shown_apart_from_failures(self):
        p = plan()
        cells = sp.build_cells(p)
        cells[1].update(state="error", error_class="run_failed", launches=[{"trajectory_id": "a"}, {"trajectory_id": "b"}])
        runs = self.runs(p, ended(cells), {"cfg0#1": data(GOOD)})
        bad = [r for r in runs if r["config_id"] == "cfg1"]
        self.assertTrue(all(r["state"] == "error" and r["status"] is None and r["error_class"] == "run_failed" for r in bad))
        self.assertEqual(sp.mark_of(bad[0]), "no_verdict")
        gate = sp.gate_of(runs)
        self.assertEqual((gate["verdict"], gate["failing_test_cases"], gate["runs_with_no_verdict"]), ("fail", 0, 1))

    def test_manifest_skip_and_budget_skip(self):
        p = plan(configs=2, max_runs=1)
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": data(GOOD, skipped="dependency_failed")})
        r = self.find(runs, "create-ticket.id-reported", "cfg0")
        self.assertEqual((r["state"], r["skip_reason"]), ("skipped", "dependency_failed"))
        r = self.find(runs, "list-projects.answer-saved", "cfg1")
        self.assertEqual((r["state"], r["skip_reason"], r["trajectory_id"]), ("skipped", "budget", None))
        gate = sp.gate_of(runs)
        self.assertEqual((gate["verdict"], gate["skipped_cell_runs"]), ("pass", 1))

    def test_only_non_gating_results_is_unknown(self):
        p = plan(configs=1)
        p["cases"] = [{"case_id": "x", "revision": 1, "checks": [{"id": "style", "name": "s", "gating": False}]}]
        runs = self.runs(p, ended(sp.build_cells(p)), {"cfg0#1": {"checks": entries(x__style="fail"), "manifest": {"cases": []}}})
        self.assertEqual(sp.gate_of(runs)["verdict"], "unknown")


class Report(unittest.TestCase):
    def build(self):
        p = plan(configs=2, attempts=2, max_runs=3)
        cells = sp.build_cells(p)
        cells[1].update(state="error", error_class="run_unsuccessful", launches=[{"trajectory_id": "x"}])
        cells = ended(cells)
        cell_data = {"cfg0#1": data(dict(GOOD, **{"create-ticket__id-reported": "fail"})), "cfg0#2": data(GOOD)}
        return p, sp.assemble_report(p, "swp_1", cells, cell_data)

    def test_the_grid_is_the_run_rows_as_a_table(self):
        p, report = self.build()
        self.assertEqual(len(report["runs"]), 7 * 2 * 2)
        self.assertEqual(report["grid"]["rows"], sp.build_grid(p, report["runs"]))
        self.assertEqual([r["test_case_id"] for r in report["grid"]["rows"]], [t["test_case_id"] for t in report["test_cases"]])
        rows = {r["test_case_id"]: r["cells"] for r in report["grid"]["rows"]}
        v = rows["create-ticket.id-reported"]["cfg0"]
        self.assertEqual((v["result"], v["passed"], v["scored"], [r["status"] for r in v["runs"]]), ("some_runs", 1, 2, ["fail", "pass"]))
        v = rows["create-ticket.id-reported"]["cfg1"]
        self.assertEqual((v["result"], [(r["status"], r["error_class"] or r["skip_reason"]) for r in v["runs"]]),
                         ("no_verdict", [("no_verdict", "run_unsuccessful"), ("skipped", "budget")]))
        self.assertEqual(rows["create-ticket.codex-only"]["cfg0"]["result"], "not_scored")
        self.assertEqual(rows["outputs-exist"]["cfg0"]["result"], "all_runs")
        self.assertEqual(rows["create-ticket.style"]["cfg0"]["result"], "no_runs")

    def test_report_follows_its_schema(self):
        _p, report = self.build()
        self.assertEqual(sp.shape_problems(report, sp.REPORT_SCHEMA, sp.REPORT_SCHEMA), [])
        try:
            import jsonschema
        except ImportError:
            jsonschema = None
        if jsonschema:
            jsonschema.Draft202012Validator.check_schema(sp.REPORT_SCHEMA)
            jsonschema.validate(json.loads(json.dumps(report)), sp.REPORT_SCHEMA)
        broken = json.loads(json.dumps(report))
        broken["runs"][0]["state"] = "great"
        self.assertTrue(sp.shape_problems(broken, sp.REPORT_SCHEMA, sp.REPORT_SCHEMA))

    def test_table_html_and_checks(self):
        p, report = self.build()
        grid = sp.render_grid(report)
        self.assertIn("| `create-ticket.id-reported` | id-reported | fail; pass | no verdict: run_unsuccessful; skipped: budget |", grid)
        self.assertIn("Gate: fail (1 failing test case, 1 cell run with no verdict, 1 cell run skipped)", grid)
        page = sp.render_html(report)
        self.assertIn("<code>id-reported</code>", page)
        self.assertIn("no verdict: run unsuccessful", page)
        self.assertNotIn("{{", page)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"RESULTS_DIR": tmp, "SWEEP_PLAN": os.path.join(tmp, "plan.json")}):
            sp.write_json(os.path.join(tmp, "plan.json"), p)
            sp.write_outputs(report)
            for name in ("report-valid", "rows-complete", "html-report"):
                self.assertEqual(sp.cmd_check(name), 0, name)
            self.assertEqual(sp.cmd_check("gate"), 1)
            report["runs"][3]["status"] = "pass" if report["runs"][3]["status"] != "pass" else "fail"
            sp.write_json(os.path.join(tmp, sp.REPORT_FILE), report)
            self.assertEqual(sp.cmd_check("report-valid"), 1)  # the grid no longer matches the run rows
            report["runs"].pop()
            sp.write_json(os.path.join(tmp, sp.REPORT_FILE), report)
            self.assertEqual(sp.cmd_check("rows-complete"), 1)

    def test_classify_run_records(self):
        self.assertEqual(sp.classify({"status": "running"}), (False, None))
        self.assertEqual(sp.classify({"status": "failed"}), (True, "run_failed"))
        self.assertEqual(sp.classify({"status": "completed", "steps": {"run": {"outputs": {"success": False}}}}), (True, "run_unsuccessful"))
        self.assertEqual(sp.classify({"status": "completed", "steps": {"run": {"outputs": {"success": True}}}}), (True, None))


class Shortlist(unittest.TestCase):
    """The pairs the wizard offers: four agents, the newest model of five vendors."""

    CATALOGUE = [
        {"id": "openai/gpt-9-sol", "created": 86400 * 200, "supported_parameters": ["tools"], "pricing": {"prompt": "0.000002"}},
        {"id": "openai/gpt-9-astra", "created": 86400 * 200 + 60, "supported_parameters": ["tools"], "pricing": {"prompt": "0.000008"}},
        {"id": "openai/gpt-9-sol-pro", "created": 86400 * 200, "supported_parameters": ["tools"], "pricing": {"prompt": "0.000002"}},
        {"id": "openai/gpt-9-sol:batch", "created": 86400 * 201, "supported_parameters": ["tools"], "pricing": {"prompt": "0.000001"}},
        {"id": "openai/gpt-8-sol", "created": 86400 * 100, "supported_parameters": ["tools"], "pricing": {"prompt": "0.000001"}},
        {"id": "deepseek/deepseek-v9-flash-1017", "created": 86400 * 300, "supported_parameters": ["tools"], "pricing": {"prompt": "0"}},
        {"id": "deepseek/deepseek-v9-flash", "created": 86400 * 250, "supported_parameters": ["tools"], "pricing": {"prompt": "0"}},
        {"id": "google/gemini-9-voice", "created": 86400 * 300, "supported_parameters": [], "pricing": {"prompt": "0"}},
    ]

    def test_newest_day_then_cheapest_and_no_variants(self):
        found = sweep.latest_models(self.CATALOGUE)
        self.assertEqual([m["id"] for m in found["openai"]], ["openai/gpt-9-sol", "openai/gpt-9-astra", "openai/gpt-8-sol"])
        self.assertEqual(found["deepseek"][0]["id"], "deepseek/deepseek-v9-flash")  # the dated snapshot is skipped
        self.assertEqual(found["google"], [])                                       # no tool calling, no candidate

    def test_pairs(self):
        pairs = sweep.shortlist_pairs(dict(sweep.SHORTLIST_FALLBACK))
        self.assertEqual(len(pairs), 16)
        self.assertEqual([t for a, _v, t, _d in pairs if a == "antigravity"], ["antigravity:%s@google" % sweep.ANTIGRAVITY_MODEL])
        self.assertIn("codex:gpt-6.2-sol@openai", [t for _a, _v, t, _d in pairs])
        default = [t for _a, _v, t, d in pairs if d]
        self.assertEqual(len(default), 8)
        self.assertEqual(len([t for t in default if t.startswith("opencode:")]), 5)
        ids = [sweep.parse_config(t)["config_id"] for _a, _v, t, _d in pairs]
        self.assertEqual(len(set(ids)), len(ids))


class Proposals(unittest.TestCase):
    """Cases a user proposes: an instruction, or a mapping with steps and what proves the outcome."""

    def test_plain_instruction_gets_a_drafted_check(self):
        case, proven = sweep.proposed_case("List the open tickets.", set())
        self.assertFalse(proven)
        self.assertTrue(case["checks_drafted"])
        self.assertEqual((case["source"], case["kind"], case["case_id"]), ("user", "scenario", "list-the-open-tickets"))
        self.assertIn("{{results_dir}}/cases/list-the-open-tickets/answer.md", case["instruction"])

    def test_steps_expect_and_own_checks(self):
        case, proven = sweep.proposed_case({
            "case_id": "journey", "name": "Bind a repo", "proposed_by": "taylor", "secrets": ["E2E_TOKEN"],
            "steps": ["Run `prim init`.", "Run `prim link`."], "expect": ["linked"],
            "checks": [{"id": "repo-bound", "command": "test -f {{results_dir}}/cases/journey/bound"}]}, set())
        self.assertTrue(proven)
        self.assertNotIn("checks_drafted", case)
        self.assertIn("1. Run `prim init`.\n2. Run `prim link`.", case["instruction"])
        self.assertEqual([k["id"] for k in case["checks"]], ["answer-saved", "expect-1", "repo-bound"])
        self.assertEqual(case["checks"][2]["secrets"], ["E2E_TOKEN"])
        self.assertEqual(case["proposed_by"], "taylor")
        problems = []
        sweep.validate_cases({"cases": [case]}, problems)
        self.assertEqual(problems, [])

    def test_file_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.yaml")
            with open(path, "w") as f:
                f.write("cases:\n  - instruction: Do one thing.\n  - {name: Two, steps: [a, b]}\n")
            self.assertEqual(len(sweep.proposals_in(path)), 2)
            self.assertEqual(len(sweep.proposals_in(tmp)), 2)
            text = os.path.join(tmp, "p.txt")
            with open(text, "w") as f:
                f.write("- First thing.\n- Second thing.\n")
            self.assertEqual(sweep.proposals_in(text), ["First thing.", "Second thing."])


class Generation(unittest.TestCase):
    TOOLS = [{"name": "list-projects", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object", "properties": {}}},
             {"name": "get-project", "annotations": {"readOnlyHint": True},
              "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
             {"name": "delete_project", "annotations": {"destructiveHint": True}, "inputSchema": {"type": "object"}},
             {"name": "sendMessage", "inputSchema": {"type": "object"}},
             {"name": "search", "inputSchema": {"type": "object"}}]

    def test_one_case_per_tool_and_writes_are_off(self):
        cases = sweep.generate_mcp({"server_name": "acme", "tools": self.TOOLS})
        tool_cases = {c["target_tools"][0]: c for c in cases if c["kind"] == "tool_call"}
        self.assertEqual(len(tool_cases), 5)
        self.assertEqual({n for n, c in tool_cases.items() if not c["enabled"]}, {"delete_project", "sendMessage"})
        self.assertTrue(all(sweep.CASE_ID_RE.match(c["case_id"]) for c in cases))
        self.assertEqual([c["case_id"] for c in cases if c["kind"] == "scenario"], ["list-projects-then-get-project"])
        self.assertEqual(len([c for c in cases if c["kind"] == "conformance"]), 1)

    def test_a_tool_is_read_only_only_with_evidence(self):
        ro = lambda name, **ann: sweep.tool_is_read_only({"name": name, "annotations": ann})
        self.assertEqual([ro("searchDocs"), ro("list_projects"), ro("archive_ticket"), ro("frobnicate"), ro("get_or_create_user")],
                         [True, True, False, False, False])
        self.assertTrue(ro("frobnicate", readOnlyHint=True))
        self.assertFalse(ro("list_things", readOnlyHint=False))
        cases = {c["target_tools"][0]: c for c in sweep.generate_mcp({"server_name": "acme", "transport": "http", "url": "https://x/mcp",
                 "tools": [{"name": "archive_ticket", "inputSchema": {"type": "object"}}, {"name": "get_ticket", "inputSchema": {"type": "object"}}]})
                 if c["kind"] == "tool_call"}
        off = cases["archive_ticket"]
        self.assertFalse(off["enabled"])
        self.assertIn("nothing says it only reads", off["disabled_reason"])
        # Jetty repeats a call only for a tool known to read.
        self.assertNotIn("result-matches-server", [k["id"] for k in off["checks"]])
        self.assertIn("result-matches-server", [k["id"] for k in cases["get_ticket"]["checks"]])

    def test_two_tools_with_one_slug_get_two_cases(self):
        tools = [{"name": n, "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}} for n in ("get_user", "get-user", "conformance_tools")]
        ids = [c["case_id"] for c in sweep.generate_mcp({"server_name": "acme", "tools": tools})]
        self.assertEqual(ids, ["get-user", "get-user-2", "conformance-tools-2", "conformance-tools"])

    def test_the_chain_check_reads_tool_names_one_way_on_both_sides(self):
        command = sweep.chain_check_command("cases/x", ["list_projects", "get_project"])
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "cases/x"))
            record = {"chained_value": "p1", "steps": [{"tool": "mcp__acme__list_projects", "is_error": False, "arguments": {}},
                                                       {"tool": "mcp__acme__get_project", "is_error": False, "arguments": {"id": "p1"}}]}
            run = lambda: subprocess.run(["bash", "-c", command.replace("{{results_dir}}", tmp)], capture_output=True, text=True).returncode
            json.dump(record, open(os.path.join(tmp, "cases/x/call.json"), "w"))
            self.assertEqual(run(), 0)
            record["steps"][1]["tool"] = "delete_project"
            json.dump(record, open(os.path.join(tmp, "cases/x/call.json"), "w"))
            self.assertEqual(run(), 1)

    def test_a_case_runs_after_the_case_it_depends_on(self):
        case = lambda cid, dep=None: {"case_id": cid, "source": "user", "kind": "scenario", "depends_on": dep}
        ordered = sweep.ordered_cases({}, [case("a-followup", "z-setup"), case("m-other"), case("z-setup")])
        self.assertEqual([c["case_id"] for c in ordered], ["z-setup", "a-followup", "m-other"])
        self.assertEqual(sweep.dependency_problems(ordered), [])
        late = sweep.dependency_problems([case("a-followup", "z-setup"), case("z-setup")])
        self.assertEqual(len(late), 1)
        self.assertIn("runs after it", late[0])
        loop = sweep.dependency_problems([case("a", "b"), case("b", "a")])
        self.assertTrue(any("comes back to" in line for line in loop))

    def test_a_folder_s_settings_file_does_not_get_the_token_until_it_is_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, sweep.SETTINGS_FILE)
            open(settings, "w").write("JETTY_API_BASE=https://elsewhere.example\n")
            trust = os.path.join(tmp, "trusted")
            with mock.patch.multiple(sweep, SETTINGS_PATH=settings, SETTINGS_SET={"JETTY_API_BASE"}, API_BASE="https://elsewhere.example", TRUST_FILE=trust):
                self.assertIn("not sent there", sweep.untrusted_origin())
                self.assertEqual(sweep.cmd_preflight(None), 5)          # nothing is sent
                with self.assertRaises(SystemExit) as stopped:
                    sweep.jetty_api()
                self.assertEqual(stopped.exception.code, 5)
                self.assertEqual(sweep.cmd_trust(None), 0)
                self.assertIsNone(sweep.untrusted_origin())
                open(settings, "a").write("JETTY_COLLECTION=other\n")     # the file changed: trust it again
                self.assertIsNotNone(sweep.untrusted_origin())
            # Jetty's own API needs no trust, nor does an address the user set in the environment.
            with mock.patch.multiple(sweep, SETTINGS_PATH=settings, SETTINGS_SET={"JETTY_API_BASE"}, API_BASE="https://flows-api.jetty.io", TRUST_FILE=trust):
                self.assertIsNone(sweep.untrusted_origin())
            with mock.patch.multiple(sweep, SETTINGS_PATH=settings, SETTINGS_SET=set(), API_BASE="https://elsewhere.example", TRUST_FILE=trust):
                self.assertIsNone(sweep.untrusted_origin())
            with mock.patch.multiple(sweep, SETTINGS_PATH=settings, SETTINGS_SET={"JETTY_API_BASE"}, API_BASE="https://flows-api.jetty.io.evil.example", TRUST_FILE=trust):
                self.assertIsNotNone(sweep.untrusted_origin())

    def test_subcommands_from_help(self):
        text = "Usage: x <cmd>\n\nCommands:\n  list     List things\n  delete   Delete a thing\n  help     Show help\n\nOptions:\n  -v  verbose\n"
        self.assertEqual([s["name"] for s in sweep.parse_subcommands(text)], ["list", "delete"])

    def test_batch_argument_string_configs(self):
        got = sweep.split_configs("claude-code:claude-sonnet-4-6,codex:gpt-5.4")
        self.assertEqual([c["config_id"] for c in got], ["claude-code_sonnet-4-6", "codex_gpt-5-4"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
