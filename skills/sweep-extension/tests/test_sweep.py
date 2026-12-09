#!/usr/bin/env python3
"""Offline tests for the sweep's plan and aggregation rules. No network.

    python3 tests/test_sweep.py
"""

import json
import os
import sys
import tempfile
import unittest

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

    def test_config_shorthand(self):
        c = sweep.parse_config("claude-code:anthropic/claude-sonnet-5.5")
        self.assertEqual((c["config_id"], c["model_provider"]), ("claude-code_sonnet-5-5", "openrouter"))
        self.assertEqual(sweep.parse_config("claude-code:claude-sonnet-5-5")["model_provider"], "anthropic")
        self.assertEqual(sweep.parse_config("codex:gpt-6.1-sol")["config_id"], "codex_gpt-6-1-sol")
        self.assertEqual(sweep.parse_config("codex:gpt-6.1-sol@openrouter")["model_provider"], "openrouter")
        self.assertEqual([c["agent"] for c in sweep.split_configs("claude-code:claude-sonnet-5-5,codex:gpt-6.1-sol")], ["claude-code", "codex"])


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
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(RESULTS_DIR=tmp, SWEEP_PLAN=os.path.join(tmp, "plan.json"))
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

    def test_subcommands_from_help(self):
        text = "Usage: x <cmd>\n\nCommands:\n  list     List things\n  delete   Delete a thing\n  help     Show help\n\nOptions:\n  -v  verbose\n"
        self.assertEqual([s["name"] for s in sweep.parse_subcommands(text)], ["list", "delete"])

    def test_batch_argument_string_configs(self):
        got = sweep.split_configs("claude-code:claude-sonnet-4-6,codex:gpt-5.4")
        self.assertEqual([c["config_id"] for c in got], ["claude-code_sonnet-4-6", "codex_gpt-5-4"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
