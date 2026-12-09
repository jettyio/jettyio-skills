#!/usr/bin/env python3
"""Sweep orchestrator: start one cell run per configuration, wait, aggregate, report.

Runs inside the parent runbook's sandbox, and also locally for testing. Standard library only.

    python3 sweep_parent.py plan                write the plan this run uses: the compiled plan with this run's overrides
    python3 sweep_parent.py launch              start the planned cells (idempotent per sweep_id)
    python3 sweep_parent.py wait                poll until every cell has ended; exit 3 = run it again
    python3 sweep_parent.py aggregate           build sweep_report.json, its schema, grid.md and report.html
    python3 sweep_parent.py rebuild             the same, from a saved sweep_state.json; starts nothing
    python3 sweep_parent.py digest              print the numbers summary.md may quote
    python3 sweep_parent.py report              write the parent's validation_report.json (v2)
    python3 sweep_parent.py check NAME          report-valid | rows-complete | html-report | gate | no-secret-leak

Environment: JETTY_API_TOKEN (launch, wait, aggregate), RESULTS_DIR (default ./results),
SWEEP_PLAN (default ./plan.json), SWEEP_ID (optional; minted when empty).
`plan` also reads SWEEP_PLAN_BASE (the compiled plan, default ./plan.base.json), SWEEP_PLAN_SHA (its
fingerprint, optional) and the overrides SWEEP_CONFIGS (agent:model[@provider], comma-separated),
SWEEP_ATTEMPTS and SWEEP_MAX_RUNS. An override that is empty leaves the compiled value.

Rows follow the TDD's aggregation rules, first match wins:
  1. no child started because of the run cap      -> skipped / budget
     (a configuration the plan marks unsupported  -> skipped / unsupported_config)
  2. child failed, cancelled, or completed with outputs.success false -> error, no verdict
  3. the cell manifest marks the case skipped     -> skipped / its reason
  4. otherwise finished; verdict from the gating check entries "<case_id>.<check_id>"
"""

import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

UA = "sweep-extension/0.1"
TERMINAL = ("completed", "failed", "cancelled", "archived")
SCHEMA_ID = "jetty.sweep/0.3"
STATE_FILE = "sweep_state.json"
SCHEMA_FILE = "sweep_report_schema.json"
HTML_FILE = "report.html"
REPORT_FILE = "sweep_report.json"
GRID_FILE = "grid.md"
PLAN_FILE = "plan.json"
STILL_RUNNING = 3
LAUNCH_INCOMPLETE = 4
COLLECT_FAILED = 5

# The agent runtimes Jetty runs, and how each reports its version.
AGENT_VERSION_CMD = {"claude-code": "claude --version", "codex": "codex --version", "gemini-cli": "gemini --version",
                     "opencode": "opencode --version", "antigravity": "agy --version", "pi": "pi --version"}
# The provider an agent uses when a configuration names none.
DEFAULT_PROVIDER = {"codex": "openai", "gemini-cli": "google", "antigravity": "google", "opencode": "openrouter", "pi": "openrouter"}
MCP_AGENTS = {"claude-code", "codex", "gemini-cli", "antigravity", "opencode"}        # pi ships no MCP client
MCP_TOKEN_AGENTS = {"claude-code", "codex", "gemini-cli", "antigravity", "opencode"}  # each gets the server's bearer token
# The most cell runs one sweep may start, whatever a run's overrides ask for.
MAX_CELL_RUNS = 60
# The most cells (configurations x attempts) one sweep plans, started or skipped: every one is a column of the report.
MAX_GRID_CELLS = 600


def _ssl_context():
    """Some Python builds (python.org on macOS) ship no CA bundle; fall back to the system's or certifi's."""
    ctx = ssl.create_default_context()
    if not ctx.cert_store_stats().get("x509_ca"):
        for bundle in (os.environ.get("SSL_CERT_FILE"), "/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if bundle and os.path.isfile(bundle):
                ctx.load_verify_locations(bundle)
                break
        else:
            try:
                import certifi  # type: ignore
                ctx.load_verify_locations(certifi.where())
            except ImportError:
                pass
    return ctx


SSL_CTX = _ssl_context()


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def results_dir():
    return os.environ.get("RESULTS_DIR") or "./results"


def load_plan():
    path = os.environ.get("SWEEP_PLAN") or "plan.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def rpath(name):
    return os.path.join(results_dir(), name)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, value):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


class Api:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def request(self, method, path, body=None, timeout=120):
        headers = {"Authorization": "Bearer " + self.token, "User-Agent": UA}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return 0, str(e).encode()

    def json(self, method, path, body=None):
        status, payload = self.request(method, path, body)
        try:
            return status, json.loads(payload)
        except ValueError:
            return status, None

    def download(self, storage_path):
        status, payload = self.request("GET", "/api/v1/file/" + urllib.parse.quote(storage_path, safe=""))
        return payload if status == 200 else None


def api_from_env(plan):
    token = os.environ.get("JETTY_API_TOKEN", "").strip()
    if not token:
        sys.exit("ABORT: JETTY_API_TOKEN is not set")
    return Api(plan.get("api_base") or "https://flows-api.jetty.io", token)


# ----------------------------------------------------------------------------- configurations and the plan a run uses


def parse_config(text):
    """`agent:model[@provider]` -> a configuration. Raises ValueError when it is not written that way."""
    text = text.strip()
    if ":" not in text:
        raise ValueError("A configuration is written agent:model (optionally agent:model@provider); got %r" % text)
    agent, rest = text.split(":", 1)
    model, _, provider = rest.partition("@")
    agent, model = agent.strip(), model.strip()
    if not agent or not model:
        raise ValueError("A configuration is written agent:model (optionally agent:model@provider); got %r" % text)
    if not provider:
        provider = DEFAULT_PROVIDER.get(agent) or ("openrouter" if "/" in model else "anthropic")
    short = model.split("/")[-1].replace("claude-", "") if agent == "claude-code" else model.split("/")[-1]
    return {"config_id": "%s_%s" % (agent, slug(short)), "agent": agent, "model": model, "model_provider": provider.strip(), "snapshot": "python312-uv"}


def split_configs(text):
    """Every comma separates two configurations, so an entry that is not one is refused rather than
    read as part of its neighbour's provider."""
    return [parse_config(p) for p in text.split(",") if p.strip()]


def config_text(cfg):
    """A configuration the way it is typed: agent:model@provider."""
    return "%s:%s@%s" % (cfg["agent"], cfg["model"], cfg["model_provider"])


# Through Cloudflare AI Gateway (`@cloudflare`) an agent reaches only the vendors whose wire it speaks, and Jetty
# routes Anthropic and OpenAI models only. gemini-cli and antigravity do not go through the gateway at all.
# (mise: each runner's `cloudflare_vendors`.)
CLOUDFLARE_VENDORS = {"claude-code": {"anthropic"}, "codex": {"openai"}, "opencode": {"anthropic", "openai"}, "pi": {"anthropic", "openai"}}


def model_vendor(model):
    """`anthropic`, `openai`, `google` or None, read from the model id the way Jetty reads it: by its last part."""
    tail = (model or "").strip().lower().rsplit("/", 1)[-1]
    if "claude" in tail:
        return "anthropic"
    if tail.startswith(("gpt", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    if tail.startswith("gemini"):
        return "google"
    return None


def why_unsupported(sut, cfg):
    """Why this pair cannot run this system under test, in words, or None when it can.
    *sut* is the plan's: its type, and a `token_env` when an MCP server needs a bearer token."""
    agent = cfg["agent"]
    if (cfg.get("model_provider") or "").strip().lower() == "cloudflare":
        vendors = CLOUDFLARE_VENDORS.get(agent)
        if not vendors:
            return "%s does not route through Cloudflare AI Gateway (%s do)" % (agent, ", ".join(sorted(CLOUDFLARE_VENDORS)))
        vendor = model_vendor(cfg.get("model"))
        if vendor not in vendors:
            able = sorted(a for a, v in CLOUDFLARE_VENDORS.items() if vendor in v)
            names = {"anthropic": "Anthropic", "openai": "OpenAI", "google": "Google"}
            return ("through Cloudflare AI Gateway %s runs %s models only, and %s is %s"
                    % (agent, " and ".join(names[v] for v in sorted(vendors)), cfg.get("model"),
                       ("from %s (%s can run it there)" % (names[vendor], ", ".join(able)) if able else "not a model the gateway routes")))
    if sut.get("type") != "mcp":
        return None
    if agent not in MCP_AGENTS:
        return "%s has no MCP client" % agent
    if sut.get("token_env") and agent not in MCP_TOKEN_AGENTS:
        return "%s cannot be given the MCP server's token" % agent
    return None


def support(sut, cfg):
    """None when the pair can run this system under test, else the skip reason."""
    return "unsupported_config" if why_unsupported(sut, cfg) else None


def plan_sha(plan):
    """A fingerprint of a plan's content, whatever its whitespace or key order."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _given(value):
    """An override as given: None when it is empty or a template variable nothing filled in."""
    value = (value or "").strip()
    return None if not value or value.startswith("{{") else value


def _count(name, value, least):
    try:
        number = int(value)
    except ValueError:
        raise ValueError("%s must be a whole number; got %r" % (name, value)) from None
    if number < least:
        raise ValueError("%s must be %d or more; got %d" % (name, least, number))
    return number


def effective_plan(base, configs=None, attempts=None, max_runs=None):
    """The plan one run uses: the compiled plan *base* with that run's overrides.

    Returns (plan, changes), where changes says in words what differs from the
    compiled plan. A pair the compiled plan already has is taken as compiled
    (its snapshot included); a new pair is checked the way compiling checks
    it, so one that cannot run the system under test is planned as skipped
    rather than started. Raises ValueError for an override that cannot be read,
    an agent Jetty does not run, the same pair twice, or more than
    MAX_CELL_RUNS cell runs.
    """
    plan = json.loads(json.dumps(base))
    changes = []
    configs, attempts, max_runs = _given(configs), _given(attempts), _given(max_runs)
    if configs is not None:
        compiled = {c["config_id"]: c for c in base["configs"]}
        chosen = []
        for cfg in split_configs(configs):
            if cfg["agent"] not in AGENT_VERSION_CMD:
                raise ValueError("%r is not an agent Jetty runs (%s)" % (cfg["agent"], ", ".join(sorted(AGENT_VERSION_CMD))))
            known = compiled.get(cfg["config_id"])
            if known and all(known.get(k) == cfg[k] for k in ("agent", "model", "model_provider")):
                cfg = dict(known)
            else:
                cfg["skip_reason"] = support(base.get("sut") or {}, cfg)
            if cfg["config_id"] in [c["config_id"] for c in chosen]:
                raise ValueError("the configuration %s is named twice" % config_text(cfg))
            chosen.append(cfg)
        if not chosen:
            raise ValueError("configs names no configuration")
        if [config_text(c) for c in chosen] != [config_text(c) for c in base["configs"]]:
            changes.append("configurations: %s (compiled: %s)" % (", ".join(config_text(c) for c in chosen),
                                                                 ", ".join(config_text(c) for c in base["configs"])))
        plan["configs"] = chosen
    if attempts is not None:
        number = _count("attempts", attempts, 1)
        if number != int(base.get("attempts") or 1):
            changes.append("attempts: %d (compiled: %d)" % (number, int(base.get("attempts") or 1)))
        plan["attempts"] = number
    if max_runs is not None:
        number = _count("max_runs", max_runs, 0)
        if number != int(base.get("max_runs") or 0):
            changes.append("run cap: %d (compiled: %d)" % (number, int(base.get("max_runs") or 0)))
        plan["max_runs"] = number
    grid = len(plan["configs"]) * int(plan.get("attempts") or 1)
    if grid > MAX_GRID_CELLS:
        raise ValueError("%d configurations x %d attempts is %d cells; one sweep plans at most %d. Lower attempts or name fewer configurations"
                         % (len(plan["configs"]), int(plan.get("attempts") or 1), grid, MAX_GRID_CELLS))
    starting = len([c for c in build_cells(plan) if c["state"] == "planned"])
    if starting > MAX_CELL_RUNS:
        raise ValueError("this would start %d cell runs; one sweep starts at most %d. Lower attempts or max_runs, or name fewer configurations"
                         % (starting, MAX_CELL_RUNS))
    plan["overrides"] = changes
    return plan, changes


def cmd_plan():
    """Write the plan this run uses to SWEEP_PLAN and to the results, from the compiled plan and the run's overrides."""
    out = os.environ.get("SWEEP_PLAN") or "plan.json"
    if read_json(rpath(STATE_FILE)):
        # The cells were built from the plan saved with the results: that plan stays the plan, whatever is asked now.
        kept = read_json(rpath(PLAN_FILE))
        if not isinstance(kept, dict) or not kept.get("configs"):
            print("ABORT: this sweep has already started, but the plan it started with (%s) cannot be read. Its plan is not replaced." % rpath(PLAN_FILE))
            return 2
        if read_json(out) != kept:
            write_json(out, kept)
        print("PLAN KEPT: this sweep has already started, so its plan is not changed.")
        return 0
    base = read_json(os.environ.get("SWEEP_PLAN_BASE") or "plan.base.json")
    if not isinstance(base, dict) or not base.get("configs"):
        print("ABORT: the compiled plan could not be read. Write it again exactly as the runbook gives it.")
        return 2
    want = (os.environ.get("SWEEP_PLAN_SHA") or "").strip()
    if want and plan_sha(base) != want:
        print("ABORT: the compiled plan is not the one in the runbook (fingerprint %s, expected %s). Write it again exactly as given."
              % (plan_sha(base), want))
        return 2
    try:
        plan, changes = effective_plan(base, os.environ.get("SWEEP_CONFIGS"), os.environ.get("SWEEP_ATTEMPTS"), os.environ.get("SWEEP_MAX_RUNS"))
    except ValueError as e:
        print("ABORT: %s" % e)
        return 2
    write_json(out, plan)
    write_json(rpath(PLAN_FILE), plan)
    cells = build_cells(plan)
    print("PLAN OK: %d cases, %d configurations, %d attempt(s), run cap %s: %d cell runs start, %d skipped."
          % (len(plan["cases"]), len(plan["configs"]), int(plan.get("attempts") or 1), plan.get("max_runs") or "none",
             len([c for c in cells if c["state"] == "planned"]), len([c for c in cells if c["state"] == "skipped"])))
    for cfg in plan["configs"]:
        why = why_unsupported(plan.get("sut") or {}, cfg) if cfg.get("skip_reason") else None
        print("  %s%s" % (config_text(cfg), "  (skipped: %s%s)" % (cfg["skip_reason"], ": " + why if why else "") if cfg.get("skip_reason") else ""))
    for change in changes:
        print("  OVERRIDE %s" % change)
    return 0


# ----------------------------------------------------------------------------- cells


def build_cells(plan):
    """Planned cells in launch order: attempts outermost, so a run cap covers every
    configuration once before any gets a second attempt."""
    cells, started = [], 0
    cap = int(plan.get("max_runs") or 0)
    for attempt in range(1, int(plan.get("attempts") or 1) + 1):
        for cfg in plan["configs"]:
            cell = {"config_id": cfg["config_id"], "attempt": attempt, "state": "planned",
                    "skip_reason": None, "launches": [], "error_class": None}
            if cfg.get("skip_reason"):
                cell.update(state="skipped", skip_reason=cfg["skip_reason"])
            elif cap and started >= cap:
                cell.update(state="skipped", skip_reason="budget")
            else:
                started += 1
            cells.append(cell)
    return cells


def cell_key(cell):
    return "%s#%s" % (cell["config_id"], cell["attempt"])


def load_state(plan):
    state = read_json(rpath(STATE_FILE))
    if state:
        return state
    sweep_id = (os.environ.get("SWEEP_ID") or "").strip() or "swp_%s_%s" % (time.strftime("%Y%m%d%H%M%S", time.gmtime()), uuid.uuid4().hex[:4])
    state = {"sweep_id": sweep_id, "created": now(), "cells": build_cells(plan), "started_at": time.time()}
    write_json(rpath(STATE_FILE), state)
    return state


def save_state(state):
    write_json(rpath(STATE_FILE), state)


def child_vars(plan, state, cell):
    """The whole vars dict: the run endpoint merges init_params shallowly, so a
    partial vars would blank every other template variable."""
    v = dict(plan.get("cell_vars") or {})
    v.update({"sweep_id": state["sweep_id"], "config_id": cell["config_id"], "attempt": str(cell["attempt"]),
              "parent_run_id": os.environ.get("PARENT_RUN_ID", "") or v.get("parent_run_id", "")})
    return v


def config_of(plan, config_id):
    for cfg in plan["configs"]:
        if cfg["config_id"] == config_id:
            return cfg
    raise KeyError(config_id)


def existing_runs(api, plan, sweep_id):
    """Runs of the cell task that already carry this sweep_id, keyed by cell.
    A retried start would otherwise launch a second run for the same cell."""
    path = "/api/v1/db/trajectories/%s/%s/query?limit=500" % (plan["collection"], plan["cell_task"])
    status, body = api.json("POST", path, {"param_key": "sweep_id", "param_value": sweep_id})
    found = {}
    if status != 200 or not isinstance(body, dict):
        # Without the list, a cell whose start was accepted but not saved would be started a second time.
        raise SystemExit("ABORT: could not list this sweep's earlier runs (http %s), so no cell is started. Run `launch` again." % status)
    for t in body.get("trajectories") or []:
        v = ((t.get("init_params") or {}).get("vars") or {})
        key = "%s#%s" % (v.get("config_id"), v.get("attempt"))
        found.setdefault(key, []).append(t.get("trajectory_id"))
    return found


def start_cell(api, plan, state, cell):
    cfg = config_of(plan, cell["config_id"])
    v = child_vars(plan, state, cell)
    v["agent"] = cfg["agent"]
    init = {"agent": cfg["agent"], "model": cfg["model"], "snapshot": cfg.get("snapshot") or "python312-uv",
            # Identity as top-level init params too: the run list can filter and project on them without opening a file.
            "sweep_id": state["sweep_id"], "config_id": cell["config_id"], "attempt": cell["attempt"], "vars": v}
    if cfg.get("model_provider"):
        init["model_provider"] = cfg["model_provider"]
    status, body = api.json("POST", "/api/v1/run/%s/%s" % (plan["collection"], plan["cell_task"]), {"init_params": init})
    wf = (body or {}).get("workflow_id") if isinstance(body, dict) else None
    launch = {"at": now(), "http": status, "workflow_id": wf, "trajectory_id": wf.split("--")[-1] if wf else None,
              "status": "pending" if wf else "not_started", "vars_applied": None}
    if not wf:
        launch["error"] = (json.dumps(body)[:300] if body is not None else "no body")
    cell["launches"].append(launch)
    cell["state"] = "running" if wf else "error"
    if not wf:
        cell["error_class"] = "start_failed"
    return launch


def cmd_launch():
    plan = load_plan()
    api = api_from_env(plan)
    state = load_state(plan)
    earlier = existing_runs(api, plan, state["sweep_id"])
    for cell in state["cells"]:
        if cell["state"] != "planned":
            continue
        known = earlier.get(cell_key(cell))
        if known:
            tid = known[0]
            cell["launches"].append({"at": now(), "http": 0, "trajectory_id": tid, "adopted": True, "status": "pending",
                                     "workflow_id": "%s-%s--%s" % (plan["collection"], plan["cell_task"], tid), "vars_applied": True})
            cell["state"] = "running"
            print("ADOPT   %s -> %s (already started for this sweep)" % (cell_key(cell), tid))
        else:
            launch = start_cell(api, plan, state, cell)
            print("START   %s -> %s (http %s)" % (cell_key(cell), launch.get("trajectory_id") or "FAILED", launch["http"]))
        save_state(state)
    planned = [c for c in state["cells"] if c["launches"]]
    skipped = [c for c in state["cells"] if c["state"] == "skipped"]
    print("sweep_id %s: %d cell runs started, %d skipped (%s)" % (
        state["sweep_id"], len(planned), len(skipped),
        ", ".join("%s=%s" % (cell_key(c), c["skip_reason"]) for c in skipped) or "none"))


def child_detail(api, plan, tid):
    return api.json("GET", "/api/v1/trajectory/%s/%s/%s" % (plan["collection"], plan["cell_task"], tid))


def classify(detail):
    """(ended, error_class). error_class None means the run ended and produced a verdict-bearing report."""
    status = (detail or {}).get("status")
    if status not in TERMINAL:
        return False, None
    if status in ("failed", "cancelled", "archived"):
        return True, "run_" + status
    out = (((detail.get("steps") or {}).get("run") or {}).get("outputs") or {})
    # A run that fails inside the runbook step can still be stored as completed.
    if out.get("success") is not True:
        return True, "run_unsuccessful"
    return True, None


def cmd_wait():
    plan = load_plan()
    api = api_from_env(plan)
    state = load_state(plan)
    block = float(os.environ.get("WAIT_BLOCK_SEC") or plan.get("wait_block_sec") or 300)
    interval = float(plan.get("poll_interval_sec") or 30)
    max_wait = float(plan.get("max_wait_min") or 100) * 60
    retries = int(plan.get("retry_errors", 1))
    began = time.time()
    if any(c["state"] == "planned" for c in state["cells"]):
        print("LAUNCH_INCOMPLETE: %d cell(s) were never started. Run `launch` again, then `wait`."
              % len([c for c in state["cells"] if c["state"] == "planned"]))
        return LAUNCH_INCOMPLETE
    while True:
        open_cells = 0
        for cell in state["cells"]:
            if cell["state"] != "running":
                continue
            if time.time() - began > block:
                # One slow answer per cell must not carry this call past the caller's own timeout.
                save_state(state)
                print("STILL_RUNNING (the wait block ended during a pass)")
                return STILL_RUNNING
            launch = cell["launches"][-1]
            status, detail = child_detail(api, plan, launch["trajectory_id"])
            if status != 200 or not isinstance(detail, dict):
                open_cells += 1  # the record can lag the start by a few seconds
                continue
            if launch.get("vars_applied") is None:
                v = ((detail.get("init_params") or {}).get("vars") or {})
                launch["vars_applied"] = (v.get("config_id") == cell["config_id"] and v.get("sweep_id") == state["sweep_id"]
                                          and str(v.get("attempt")) == str(cell["attempt"]))
                if not launch["vars_applied"]:
                    api.request("POST", "/api/v1/cancel/" + launch["workflow_id"])
                    launch["status"] = "cancelled"
                    cell.update(state="error", error_class="vars_not_applied")
                    print("VARS_NOT_APPLIED %s (%s): cancelled" % (cell_key(cell), launch["trajectory_id"]))
                    continue
            ended, err = classify(detail)
            launch["status"] = detail.get("status")
            if not ended:
                open_cells += 1
                continue
            if err is None:
                cell.update(state="ended", error_class=None)
                print("ENDED   %s (%s)" % (cell_key(cell), launch["trajectory_id"]))
            elif len(cell["launches"]) <= retries and sum(len(c["launches"]) for c in state["cells"]) < MAX_CELL_RUNS:
                launch["error_class"] = err
                print("RETRY   %s: %s on %s; starting once more" % (cell_key(cell), err, launch["trajectory_id"]))
                start_cell(api, plan, state, cell)
                if cell["state"] == "running":
                    open_cells += 1
            else:
                launch["error_class"] = err
                cell.update(state="error", error_class=err)
                print("ERROR   %s: %s (%s), no verdict" % (cell_key(cell), err, launch["trajectory_id"]))
        save_state(state)
        if not open_cells:
            print("ALL_DONE")
            return 0
        if time.time() - state.get("started_at", began) > max_wait:
            for cell in state["cells"]:
                if cell["state"] == "running":
                    api.request("POST", "/api/v1/cancel/" + cell["launches"][-1]["workflow_id"])
                    cell.update(state="error", error_class="timeout")
                    print("TIMEOUT %s: cancelled" % cell_key(cell))
            save_state(state)
            print("ALL_DONE")
            return 0
        if time.time() - began + interval > block:
            print("STILL_RUNNING (%d open)" % open_cells)
            return STILL_RUNNING
        time.sleep(interval)


# ----------------------------------------------------------------------------- aggregation (pure)


CELL_CHECKS = [{"id": "outputs-exist", "name": "Every required output file exists and is non-empty"},
               {"id": "manifest-complete", "name": "The cell manifest parses and names every planned case"}]
SCORED = ("pass", "fail", "error")


def list_test_cases(plan):
    """Every code check of the cell runbook, as one test case: first the checks
    about the cell as a whole, then each case's checks in suite order."""
    out = []
    for chk in plan.get("cell_checks") or CELL_CHECKS:
        out.append({"test_case_id": chk["id"], "check_id": chk["id"], "name": chk.get("name") or chk["id"],
                    "group": "cell", "case_id": None, "case_name": "The cell as a whole", "case_revision": None,
                    "case_kind": None, "gating": False, "applies_to": None})
    for case in plan["cases"]:
        for chk in case.get("checks") or []:
            out.append({"test_case_id": "%s.%s" % (case["case_id"], chk["id"]), "check_id": chk["id"],
                        "name": chk.get("name") or chk["id"], "group": "case", "case_id": case["case_id"],
                        "case_name": case.get("name") or case["case_id"], "case_revision": case.get("revision", 1),
                        "case_kind": case.get("kind"), "gating": bool(chk.get("gating", True)),
                        "applies_to": chk.get("applies_to")})
    return out


def build_runs(plan, sweep_id, cells, cell_data):
    """One run row per test case, configuration, setup and attempt: the PRD's
    run, with a test case being one code check. First rule that applies:

      1. no cell run was started (run cap, unsupported configuration) -> skipped
      2. the cell run ended without a verdict (an outage)               -> error
      3. the check applies to other agents only                         -> not_scored
      4. the cell manifest marks the check's case skipped               -> skipped
      5. otherwise finished, with the status Jetty gave the check

    ``state`` says whether there is a result; ``status`` is the result. They
    stay separate so that an outage is never read as a failed check.

    *cell_data* maps cell key -> {"checks", "manifest", "trajectory_id", ...}
    for the cells whose run ended."""
    tests = list_test_cases(plan)
    rows = []
    for cell in cells:
        cfg = config_of(plan, cell["config_id"])
        data = cell_data.get(cell_key(cell)) or {}
        manifest = data.get("manifest") or {}
        manifest_cases = {c.get("case_id"): c for c in (manifest.get("cases") or []) if isinstance(c, dict)}
        entries = {e.get("id"): e for e in data.get("checks") or [] if isinstance(e, dict) and e.get("kind") == "code_check"}
        trajectory_id = data.get("trajectory_id") or (cell["launches"][-1].get("trajectory_id") if cell["launches"] else None)
        for t in tests:
            noted = manifest_cases.get(t["case_id"]) or {}
            row = {
                "sweep_id": sweep_id, "test_case_id": t["test_case_id"], "case_id": t["case_id"],
                "case_revision": noted.get("revision", t["case_revision"]),
                "config_id": cell["config_id"], "setup_id": plan.get("setup_id", "default"), "attempt": cell["attempt"],
                "state": None, "status": None, "message": None, "skip_reason": None, "error_class": None,
                "gating": t["gating"], "sut_version": manifest.get("sut_version"), "agent_version": manifest.get("agent_version"),
                "trajectory_id": trajectory_id,
            }
            if cell["state"] == "skipped":
                row.update(state="skipped", skip_reason=cell["skip_reason"])
            elif cell["state"] != "ended":
                row.update(state="error", error_class=cell.get("error_class") or "not_ended")
            elif t["applies_to"] and cfg["agent"] not in t["applies_to"]:
                row.update(state="not_scored", message="applies to %s only" % ", ".join(t["applies_to"]))
            elif noted.get("state") == "skipped":
                row.update(state="skipped", skip_reason=noted.get("skip_reason") or "unspecified")
            else:
                entry = entries.get(t["test_case_id"])
                if entry is None:  # declared, never reported: it must not vanish
                    row.update(state="finished", status="error", message="no entry in the cell's report")
                elif entry.get("status") == "skipped":
                    row.update(state="skipped", skip_reason="check_not_run",
                               message=(str(entry["message"])[:300] if entry.get("message") else None))
                else:
                    status = entry.get("status")
                    row.update(state="finished", status=status if status in SCORED else "error",
                               message=(str(entry["message"])[:300] if entry.get("message") else None))
            rows.append(row)
    return rows


def gate_of(runs):
    """Every gating test case passes in every planned run. A cell run with no
    verdict fails the gate too: an untested cell is not a passing one. What
    was skipped by plan (run cap, unsupported configuration) is reported, not failed."""
    gating = [r for r in runs if r["gating"]]
    finished = [r for r in gating if r["state"] == "finished"]
    failing = [r for r in finished if r["status"] in ("fail", "error")]
    cells = lambda state: len({(r["config_id"], r["attempt"]) for r in runs if r["state"] == state})  # noqa: E731
    skipped_cells = len({(r["config_id"], r["attempt"]) for r in runs if r["state"] == "skipped"
                         and r["skip_reason"] in ("budget", "unsupported_config")})
    if failing or cells("error"):
        verdict = "fail"
    elif any(r["status"] == "pass" for r in finished):
        verdict = "pass"
    else:
        verdict = "unknown"
    return {"rule": "every gating test case passes in every planned run", "verdict": verdict,
            "failing_test_cases": len(failing), "passing_test_cases": len(finished) - len(failing),
            "runs_with_no_verdict": cells("error"), "skipped_cell_runs": skipped_cells,
            "finished_runs": sum(1 for r in runs if r["state"] == "finished"),
            "error_runs": sum(1 for r in runs if r["state"] == "error"),
            "skipped_runs": sum(1 for r in runs if r["state"] == "skipped"),
            "not_scored_runs": sum(1 for r in runs if r["state"] == "not_scored")}


def mark_of(run):
    """A run row as one word for a table cell: the check's status when it
    finished; otherwise why there is none."""
    if run["state"] == "finished":
        return run["status"]
    return {"error": "no_verdict"}.get(run["state"], run["state"])


def grid_result(marks):
    """How a test case did in one configuration, over its attempts."""
    scored = [m for m in marks if m in SCORED]
    if scored:
        passed = sum(1 for m in scored if m == "pass")
        return "all_runs" if passed == len(scored) else ("no_runs" if passed == 0 else "some_runs")
    for mark in ("no_verdict", "skipped"):
        if mark in marks:
            return mark
    return "not_scored"


def build_grid(plan, runs):
    """The run rows as a table: one row per test case, one cell value per
    configuration, one entry per attempt. Derived; it adds nothing the run rows do not hold."""
    index = {}
    for r in runs:
        index.setdefault((r["test_case_id"], r["config_id"]), []).append(r)
    rows = []
    for t in list_test_cases(plan):
        row = {"test_case_id": t["test_case_id"], "case_id": t["case_id"], "name": t["name"], "gating": t["gating"], "cells": {}}
        for cfg in plan["configs"]:
            entries = [{"attempt": r["attempt"], "status": mark_of(r), "message": r["message"], "skip_reason": r["skip_reason"],
                        "error_class": r["error_class"], "trajectory_id": r["trajectory_id"]}
                       for r in sorted(index.get((t["test_case_id"], cfg["config_id"]), []), key=lambda r: r["attempt"])]
            marks = [e["status"] for e in entries]
            row["cells"][cfg["config_id"]] = {"result": grid_result(marks), "passed": marks.count("pass"),
                                              "scored": sum(1 for m in marks if m in SCORED), "runs": entries}
        rows.append(row)
    return rows


def gate_line(gate, total_cost):
    def count(n, one, many=None):
        return "%d %s" % (n, one if n == 1 else (many or one + "s"))
    parts = []
    if gate["failing_test_cases"]:
        parts.append(count(gate["failing_test_cases"], "failing test case"))
    if gate["runs_with_no_verdict"]:
        parts.append("%s with no verdict" % count(gate["runs_with_no_verdict"], "cell run"))
    if gate["skipped_cell_runs"]:
        parts.append("%s skipped" % count(gate["skipped_cell_runs"], "cell run"))
    line = "Gate: %s" % gate["verdict"]
    if parts:
        line += " (%s)" % ", ".join(parts)
    line += ". Total cost: %s." % ("$%.2f" % total_cost if total_cost is not None else "not reported")
    return line


def cell_mark(value):
    """A grid cell as text: one mark per attempt."""
    marks = []
    for r in value["runs"]:
        if r["status"] == "skipped":
            marks.append("skipped: %s" % r["skip_reason"])
        elif r["status"] == "no_verdict":
            marks.append("no verdict: %s" % r["error_class"])
        elif r["status"] == "not_scored":
            marks.append("not scored")
        else:
            marks.append(r["status"])
    return "; ".join(marks) if marks else "-"


def column_title(cfg):
    return "%s / %s" % (cfg["agent"], cfg["model"].split("/")[-1])


def render_grid(report):
    sweep, configs = report["sweep"], report["configurations"]
    head = ["Test case", "Check"] + [column_title(c) for c in configs]
    lines = ["# Sweep %s: %s" % (sweep["sweep_id"], sweep["system_under_test"]["name"]), "",
             gate_line(sweep["gate"], sweep.get("total_cost_usd")), "",
             "One row per test case: every code check Jetty ran on a cell. One mark per attempt.", "",
             "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    names = {t["test_case_id"]: t for t in report["test_cases"]}
    for row in report["grid"]["rows"]:
        t = names[row["test_case_id"]]
        lines.append("| " + " | ".join(["`%s`%s" % (row["test_case_id"], "" if t["gating"] or t["group"] == "cell" else " (not gating)"),
                                        row["name"]] + [cell_mark(row["cells"][c["config_id"]]) for c in configs]) + " |")
    lines += ["", "## Cell runs", "",
              "| Configuration | Attempt | Run | State | Agent version | SUT version | Cost | Duration |", "|---|---|---|---|---|---|---|---|"]
    for c in report["cells"]:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            c["config_id"], c["attempt"], c.get("trajectory_id") or "-",
            c["state"] + ((": " + str(c.get("skip_reason") or c.get("error_class"))) if c["state"] in ("skipped", "error") else ""),
            c.get("agent_version") or "-", c.get("sut_version") or "-",
            ("$%.2f" % c["cost_usd"]) if c.get("cost_usd") is not None else "-",
            ("%ds" % c["duration_seconds"]) if c.get("duration_seconds") is not None else "-"))
    lines.append("")
    return "\n".join(lines)


def assemble_report(plan, sweep_id, cells, cell_data):
    runs = build_runs(plan, sweep_id, cells, cell_data)
    cell_rows = []
    for cell in cells:
        data = cell_data.get(cell_key(cell)) or {}
        manifest = data.get("manifest") or {}
        cell_rows.append({
            "config_id": cell["config_id"], "attempt": cell["attempt"], "state": cell["state"],
            "skip_reason": cell.get("skip_reason"), "error_class": cell.get("error_class"),
            "trajectory_id": data.get("trajectory_id") or (cell["launches"][-1].get("trajectory_id") if cell["launches"] else None),
            "runs_started": len([l for l in cell["launches"] if l.get("trajectory_id")]),
            "run_verdict": data.get("run_verdict"),
            "agent_version": manifest.get("agent_version"), "sut_version": manifest.get("sut_version"),
            "cost_usd": data.get("cost_usd"), "duration_seconds": data.get("duration_seconds"),
        })
    costs = [c["cost_usd"] for c in cell_rows if c["cost_usd"] is not None]
    return {
        "schema": SCHEMA_ID,
        "sweep": {"sweep_id": sweep_id, "generated": now(), "system_under_test": plan["sut"],
                  "collection": plan.get("collection"), "cell_task": plan.get("cell_task"), "parent_task": plan.get("parent_task"),
                  "attempts": int(plan.get("attempts") or 1), "max_runs": plan.get("max_runs"), "gate": gate_of(runs),
                  "total_cost_usd": round(sum(costs), 4) if costs else None},
        "configurations": [{"config_id": c["config_id"], "agent": c["agent"], "model": c["model"],
                            "model_provider": c.get("model_provider"), "snapshot": c.get("snapshot"),
                            "skip_reason": c.get("skip_reason")} for c in plan["configs"]],
        "setups": [{"setup_id": plan.get("setup_id", "default")}],
        "cases": [{"case_id": c["case_id"], "revision": c.get("revision", 1), "name": c.get("name"), "kind": c.get("kind")} for c in plan["cases"]],
        "test_cases": list_test_cases(plan),
        "runs": runs,
        "grid": {"columns": [c["config_id"] for c in plan["configs"]], "rows": build_grid(plan, runs)},
        "cells": cell_rows,
    }


# ----------------------------------------------------------------------------- aggregate (I/O)


def find_file(outputs, name):
    suffix = "app--results--" + name.replace("/", "--")
    for f in (outputs.get("results_files") or []) + (outputs.get("files") or []):
        if str(f.get("path", "")).endswith(suffix):
            return f["path"]
    return None


def collect_cell(api, plan, cell):
    launch = cell["launches"][-1]
    tid = launch["trajectory_id"]
    for pause in (0, 2, 5):
        time.sleep(pause)
        status, detail = child_detail(api, plan, tid)
        if status == 200 and isinstance(detail, dict):
            break
    else:
        return {"trajectory_id": tid, "collect_error": "the run record could not be read (http %s)" % status}
    out = (((detail.get("steps") or {}).get("run") or {}).get("outputs") or {})
    ev = out.get("evaluation") or {}
    checks = ev.get("checks")
    if not checks:
        path = find_file(out, "validation_report.json")
        raw = api.download(path) if path else None
        try:
            checks = (json.loads(raw) or {}).get("checks") if raw else None
        except ValueError:
            checks = None
    manifest = None
    path = find_file(out, "cell_manifest.json")
    raw = api.download(path) if path else None
    if raw:
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = None
    usage = out.get("usage") or {}
    attrs = detail.get("attributes") or {}
    return {"trajectory_id": tid, "checks": checks or [], "manifest": manifest if isinstance(manifest, dict) else None,
            "run_verdict": attrs.get("verdict") or ev.get("verdict"),
            "cost_usd": usage.get("cost_usd"), "duration_seconds": usage.get("duration_seconds")}


def cmd_aggregate():
    plan = load_plan()
    api = api_from_env(plan)
    state = load_state(plan)
    if any(c["state"] in ("planned", "running") for c in state["cells"]):
        print("cells are still open; run `wait` first")
        return STILL_RUNNING
    cell_data = {}
    for cell in state["cells"]:
        if cell["state"] == "ended":
            cell_data[cell_key(cell)] = collect_cell(api, plan, cell)
    unread = {key: data["collect_error"] for key, data in cell_data.items() if data.get("collect_error")}
    if unread:
        # A finished cell whose results could not be fetched is not a cell without results: write nothing and say so.
        for key, why in unread.items():
            print("COLLECT_FAILED %s: %s" % (key, why))
        print("No report was written. Run `aggregate` again.")
        return COLLECT_FAILED
    write_outputs(assemble_report(plan, state["sweep_id"], state["cells"], cell_data))
    return 0


def write_outputs(report):
    write_json(rpath(REPORT_FILE), report)
    write_json(rpath(SCHEMA_FILE), REPORT_SCHEMA)
    for name, text in ((GRID_FILE, render_grid(report)), (HTML_FILE, render_html(report))):
        with open(rpath(name), "w", encoding="utf-8") as f:
            f.write(text)
    gate = report["sweep"]["gate"]
    write_json(rpath("aggregate.json"), {"at": now(), "test_cases": len(report["test_cases"]), "runs": len(report["runs"]), "gate": gate})
    print("wrote %s (%d test cases x %d configurations = %d run rows), %s, %s and %s" % (
        REPORT_FILE, len(report["test_cases"]), len(report["configurations"]), len(report["runs"]), SCHEMA_FILE, GRID_FILE, HTML_FILE))
    print(gate_line(gate, report["sweep"].get("total_cost_usd")))


def grid_counts(report):
    counts = {}
    for row in report["grid"]["rows"]:
        for value in row["cells"].values():
            for r in value["runs"]:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


def cmd_digest():
    report = read_json(rpath(REPORT_FILE)) or sys.exit("no %s; run aggregate first" % REPORT_FILE)
    sweep = report["sweep"]
    g = sweep["gate"]
    counts = grid_counts(report)
    print("sweep_id: %s" % sweep["sweep_id"])
    print("system under test: %s (%s)" % (sweep["system_under_test"]["name"], sweep["system_under_test"]["type"]))
    print("test cases (code checks): %d across %d cases; configurations: %d; attempts: %s" % (
        len(report["test_cases"]), len(report["cases"]), len(report["configurations"]), sweep["attempts"]))
    print("grid cell values: " + ", ".join("%d %s" % (counts[k], k) for k in ("pass", "fail", "error", "no_verdict", "skipped", "not_scored") if counts.get(k)))
    print("run rows: %d finished, %d with no verdict, %d skipped, %d not scored" % (
        g["finished_runs"], g["error_runs"], g["skipped_runs"], g["not_scored_runs"]))
    print(gate_line(g, sweep.get("total_cost_usd")))
    for row in report["grid"]["rows"]:
        for config_id, value in row["cells"].items():
            for r in value["runs"]:
                if r["status"] in ("fail", "error"):
                    print("  %s x %s #%s: %s%s" % (row["test_case_id"], config_id, r["attempt"], r["status"], (" - " + r["message"]) if r.get("message") else ""))
    for c in report["cells"]:
        print("  cell %s #%s: %s%s run=%s agent=%s sut=%s" % (
            c["config_id"], c["attempt"], c["state"], (" (%s)" % (c.get("skip_reason") or c.get("error_class"))) if c["state"] in ("skipped", "error") else "",
            c.get("trajectory_id"), c.get("agent_version"), c.get("sut_version")))
    return 0


# ----------------------------------------------------------------------------- the report's JSON Schema


def _obj(properties, required=None, **extra):
    out = {"type": "object", "properties": properties, "required": required if required is not None else sorted(properties)}
    out.update(extra)
    return out


_STR, _NSTR, _INT, _NNUM, _BOOL = {"type": "string"}, {"type": ["string", "null"]}, {"type": "integer"}, {"type": ["number", "null"]}, {"type": "boolean"}

REPORT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://jetty.io/schemas/sweep/0.2/sweep_report_schema.json",
    "title": "Jetty sweep report",
    "description": "One sweep of a system under test across agent and model configurations. A test case is one code check that Jetty "
                   "ran on a cell after the agent exited. `runs` holds one row per test case, configuration, setup and attempt; the gate "
                   "and the grid are derived from it. state and status stay separate: an outage is state `error` with no status, never a failed check.",
    "type": "object",
    "required": ["schema", "sweep", "configurations", "setups", "cases", "test_cases", "grid", "cells", "runs"],
    "properties": {
        "schema": {"const": SCHEMA_ID},
        "sweep": {"$ref": "#/$defs/sweep"},
        "configurations": {"type": "array", "items": {"$ref": "#/$defs/configuration"}, "description": "One per column of the grid."},
        "setups": {"type": "array", "items": _obj({"setup_id": _STR}), "description": "The environment a case starts in. One setup, `default`, in this version."},
        "cases": {"type": "array", "items": {"$ref": "#/$defs/case"}, "description": "The stored cases of the suite. Each groups one or more test cases."},
        "test_cases": {"type": "array", "items": {"$ref": "#/$defs/test_case"}, "description": "One per code check of the cell runbook, in suite order."},
        "grid": _obj({"columns": {"type": "array", "items": _STR, "description": "config_id of each column, in order. The grid is the run rows as a table."},
                      "rows": {"type": "array", "items": {"$ref": "#/$defs/grid_row"}}}),
        "cells": {"type": "array", "items": {"$ref": "#/$defs/cell_run"}, "description": "One per configuration and attempt: the Jetty run that carried the whole suite."},
        "runs": {"type": "array", "items": {"$ref": "#/$defs/run"}, "description": "One per test case, configuration, setup and attempt. Everything else in the report is derived from these rows."},
    },
    "$defs": {
        "sweep": _obj({
            "sweep_id": _STR, "generated": {"type": "string", "format": "date-time"},
            "system_under_test": _obj({"type": {"enum": ["mcp", "repo", "cli"]}, "name": _STR}, additionalProperties=True),
            "collection": _NSTR, "cell_task": _NSTR, "parent_task": _NSTR, "attempts": _INT,
            "max_runs": {"type": ["integer", "null"], "description": "Cap on cell runs."},
            "gate": {"$ref": "#/$defs/gate"}, "total_cost_usd": _NNUM}),
        "gate": _obj({
            "rule": _STR, "verdict": {"enum": ["pass", "fail", "unknown"]},
            "failing_test_cases": _INT, "passing_test_cases": _INT, "runs_with_no_verdict": _INT, "skipped_cell_runs": _INT,
            "finished_runs": _INT, "error_runs": _INT, "skipped_runs": _INT, "not_scored_runs": _INT}),
        "configuration": _obj({
            "config_id": _STR, "agent": _STR, "model": _STR, "model_provider": _NSTR, "snapshot": _NSTR,
            "skip_reason": {"enum": [None, "unsupported_config"], "description": "Set when this pair cannot run the system under test."}}),
        "case": _obj({"case_id": _STR, "revision": _INT, "name": _NSTR, "kind": {"enum": ["tool_call", "scenario", "conformance", None]}}),
        "test_case": _obj({
            "test_case_id": {"type": "string", "description": "`<case_id>.<check_id>`, or the bare check id for a check about the cell as a whole."},
            "check_id": _STR, "name": _STR, "group": {"enum": ["case", "cell"]},
            "case_id": _NSTR, "case_name": _NSTR, "case_revision": {"type": ["integer", "null"]},
            "case_kind": {"enum": ["tool_call", "scenario", "conformance", None]},
            "gating": {"type": "boolean", "description": "Counts toward the sweep's gate."},
            "applies_to": {"type": ["array", "null"], "items": _STR, "description": "Agents this check is scored on; null means all."}}),
        "grid_row": _obj({
            "test_case_id": _STR, "case_id": _NSTR, "name": _STR, "gating": _BOOL,
            "cells": {"type": "object", "description": "Keyed by config_id.", "additionalProperties": {"$ref": "#/$defs/cell_value"}}}),
        "cell_value": _obj({
            "result": {"enum": ["all_runs", "some_runs", "no_runs", "no_verdict", "skipped", "not_scored"],
                       "description": "Over the scored attempts: passed in all, some or none of them; or why nothing was scored."},
            "passed": _INT, "scored": _INT,
            "runs": {"type": "array", "items": {"$ref": "#/$defs/check_run"}, "description": "One per attempt."}}),
        "check_run": _obj({
            "attempt": _INT,
            "status": {"enum": ["pass", "fail", "error", "no_verdict", "skipped", "not_scored"],
                       "description": "pass, fail and error are the check's own outcome. no_verdict: the cell run ended without one "
                                      "(an outage). skipped: not run. not_scored: the check does not apply to this agent."},
            "message": _NSTR, "skip_reason": _NSTR, "error_class": _NSTR, "trajectory_id": _NSTR}),
        "cell_run": _obj({
            "config_id": _STR, "attempt": _INT, "state": {"enum": ["ended", "error", "skipped"]},
            "skip_reason": _NSTR, "error_class": _NSTR, "trajectory_id": _NSTR, "runs_started": _INT,
            "run_verdict": _NSTR, "agent_version": _NSTR, "sut_version": _NSTR, "cost_usd": _NNUM, "duration_seconds": _NNUM}),
        "run": _obj({
            "sweep_id": _STR,
            "test_case_id": {"type": "string", "description": "`<case_id>.<check_id>`, or the bare check id for a check about the cell as a whole."},
            "case_id": _NSTR, "case_revision": {"type": ["integer", "null"]},
            "config_id": _STR, "setup_id": _STR, "attempt": _INT,
            "state": {"enum": ["finished", "error", "skipped", "not_scored"],
                      "description": "Whether there is a result. error: the cell run ended with no verdict (an outage). "
                                     "skipped: not run. not_scored: the check applies to other agents only."},
            "status": {"enum": ["pass", "fail", "error", None],
                       "description": "The check's own outcome when state is finished; null otherwise."},
            "message": _NSTR, "skip_reason": _NSTR, "error_class": _NSTR, "gating": _BOOL,
            "sut_version": _NSTR, "agent_version": _NSTR, "trajectory_id": _NSTR}),
    },
}


# ----------------------------------------------------------------------------- the HTML report


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


STATUS_LABEL = {"pass": "pass", "fail": "fail", "error": "error", "no_verdict": "no verdict", "skipped": "skipped", "not_scored": "not scored"}
STATUS_GLYPH = {"pass": "&#10003;", "fail": "&#10005;", "error": "!", "no_verdict": "?", "skipped": "&ndash;", "not_scored": "&middot;"}

# The report follows the Jetty design system (tokens.css and its
# "Verdicts, checklists & judges" section): Harbor navy and bone surfaces, Outfit / Nunito Sans /
# Geist Mono, 10px card radius, and the ej-verdict pill. Pass is the system's teal, not green,
# so pass and fail stay apart for a colour-blind reader. Token values are copied, not invented:
# change them there first, then here.
HTML_FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
              '<link href="https://fonts.googleapis.com/css2?family=Nunito+Sans:wght@400;600;700&family=Outfit:wght@500;600&'
              'family=Geist+Mono:wght@400;500;600&display=swap" rel="stylesheet">')
HTML_CSS = """
:root{color-scheme:light dark;
--bg:#fbfaf6;--surface:#fff;--surface-muted:#f7f5ee;--border:#e7e2d0;--fg:#0a1230;--fg-muted:#3d4f82;--text-subtle:#6b655f;
--accent:#f0a91f;--pass:#0d7065;--pass-soft:#dcf0eb;--fail:#b03a2e;--fail-soft:#f7e1dc;--warn:#8a530b;--warn-soft:#fcecc4;
--font-display:"Outfit","Inter","Segoe UI",system-ui,-apple-system,sans-serif;
--font-sans:"Nunito Sans","Inter","Segoe UI",system-ui,-apple-system,sans-serif;
--font-mono:"Geist Mono","JetBrains Mono","SF Mono",Monaco,ui-monospace,monospace;
--radius-sm:4px;--radius-lg:10px;--radius-full:999px}
@media (prefers-color-scheme:dark){:root{
--bg:#050a1f;--surface:#0a1230;--surface-muted:#111c3f;--border:#1a2750;--fg:#f3efe4;--fg-muted:#c8cfdf;--text-subtle:#a8a29e;
--accent:#f5c14a;--pass:#3fc2b0;--pass-soft:#0c2b2a;--fail:#f07a6a;--fail-soft:#3a1512;--warn:#f5c14a;--warn-soft:#1a2750}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 var(--font-sans)}
main{max-width:1140px;margin:0 auto;padding:48px 24px 64px}
h1{font:600 32px/1.18 var(--font-display);letter-spacing:-.025em;margin:0 0 8px}
h2{font:600 20px/1.18 var(--font-display);letter-spacing:-.012em;margin:40px 0 12px}
.eyebrow{font:500 11px/16px var(--font-mono);letter-spacing:.14em;text-transform:uppercase;color:var(--fg-muted);margin-bottom:12px}
.sub{color:var(--fg-muted);margin:0}
code,.mono{font-family:var(--font-mono);font-size:13px;letter-spacing:.01em}
a{color:inherit;text-decoration-color:var(--accent);text-underline-offset:3px}
a:focus-visible{outline:0;box-shadow:0 0 0 3px rgba(240,169,31,.35);border-radius:var(--radius-sm)}
.gate{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:24px 0 0;padding:16px 20px;border:1px solid var(--border);border-radius:var(--radius-lg);background:var(--surface)}
.gate .s{font-size:15px;line-height:20px;padding:6px 16px 6px 12px;margin:0}
.gate span:last-child{font:12px/18px var(--font-mono);color:var(--text-subtle)}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:12px 0 0}
@media (max-width:700px){.tiles{grid-template-columns:repeat(2,1fr)}}
.tile{border:1px solid var(--border);border-radius:var(--radius-lg);background:var(--surface);padding:12px 16px}
.tile b{display:block;font:600 24px/1.18 var(--font-display);font-variant-numeric:tabular-nums}
.tile span{color:var(--text-subtle);font-size:13px}
.wrap{overflow-x:auto;border:1px solid var(--border);border-radius:var(--radius-lg);background:var(--surface)}
table{border-collapse:collapse;width:100%;font-size:15px}
th,td{padding:12px 16px;text-align:left;vertical-align:top;border-bottom:1px solid var(--border)}
thead th{background:var(--surface-muted);font:500 11px/16px var(--font-mono);letter-spacing:.08em;text-transform:uppercase;color:var(--fg-muted);white-space:nowrap}
thead th small{display:block;font:400 12px/18px var(--font-mono);letter-spacing:.01em;text-transform:none;color:var(--text-subtle)}
tbody tr:last-child td{border-bottom:0}
tr.group td{background:var(--surface-muted);font-weight:600;padding-top:8px;padding-bottom:8px}
tr.group td span{font-weight:400;color:var(--text-subtle)}
td.id{white-space:nowrap;color:var(--text-subtle)}td.name{min-width:220px}
.tag{font:500 10px/16px var(--font-mono);letter-spacing:.08em;text-transform:uppercase;color:var(--text-subtle);border:1px solid var(--border);border-radius:var(--radius-full);padding:1px 8px;margin-left:8px}
.s{display:inline-flex;align-items:center;gap:4px;font:600 11px/16px var(--font-mono);letter-spacing:.08em;text-transform:uppercase;
padding:3px 10px 3px 7px;border-radius:var(--radius-full);background:var(--surface-muted);color:var(--text-subtle);white-space:nowrap;margin:0 4px 2px 0;text-decoration:none}
.s i{font-style:normal}
.pass{background:var(--pass-soft);color:var(--pass)}.fail{background:var(--fail-soft);color:var(--fail)}
.error,.no_verdict{background:var(--warn-soft);color:var(--warn)}
.msg{display:block;font:12px/18px var(--font-mono);color:var(--text-subtle);max-width:360px;margin-top:4px}
.legend{color:var(--text-subtle);font-size:13px;margin:12px 0 0}
footer{font:12px/18px var(--font-mono);color:var(--text-subtle);margin-top:40px}
"""


def gate_detail(gate, total_cost):
    """The gate line without its verdict word, which the report shows as a badge."""
    text = gate_line(gate, total_cost).split(": ", 1)[1]
    text = text[len(gate["verdict"]):].lstrip()
    if text.startswith("("):
        inner, _, rest = text[1:].partition(")")
        text = inner[:1].upper() + inner[1:] + rest
    return text.lstrip(". ")


def run_url(report, tid):
    sweep = report["sweep"]
    if not (tid and sweep.get("collection") and sweep.get("cell_task")):
        return None
    return "https://flows.jetty.io/%s/%s/%s" % (sweep["collection"], sweep["cell_task"], tid)


def html_pill(report, r, many):
    status = r["status"]
    detail = r.get("skip_reason") or r.get("error_class")
    label = STATUS_LABEL[status] + ((": " + str(detail).replace("_", " ")) if detail else "")
    if many:
        label = "#%s %s" % (r["attempt"], label)
    url = run_url(report, r.get("trajectory_id")) if status in ("fail", "error", "no_verdict") else None
    title = esc(r.get("message") or label)
    inner = '<i aria-hidden="true">%s</i>%s' % (STATUS_GLYPH[status], esc(label))
    pill = ('<a class="s %s" href="%s" title="%s">%s</a>' % (status, esc(url), title, inner)) if url else ('<span class="s %s" title="%s">%s</span>' % (status, title, inner))
    if status in ("fail", "error") and r.get("message"):
        pill += '<span class="msg">%s</span>' % esc(r["message"])
    return pill


def render_html(report):
    sweep, configs = report["sweep"], report["configurations"]
    gate, sut = sweep["gate"], sweep["system_under_test"]
    counts = grid_counts(report)
    many = int(sweep.get("attempts") or 1) > 1
    tests = {t["test_case_id"]: t for t in report["test_cases"]}
    cells_by_config = {}
    for c in report["cells"]:
        cells_by_config.setdefault(c["config_id"], []).append(c)
    out = ['<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           "<title>Sweep %s: %s</title>%s<style>%s</style></head><body><main>" % (esc(sweep["sweep_id"]), esc(sut["name"]), HTML_FONTS, HTML_CSS),
           '<div class="eyebrow">Jetty sweep &middot; %s</div>' % esc(sut.get("type")),
           "<h1>%s across %d configuration%s</h1>" % (esc(sut["name"]), len(configs), "" if len(configs) == 1 else "s"),
           '<p class="sub"><span class="mono">%s</span> &middot; %s &middot; version %s &middot; %s</p>' % (
               esc(sweep["sweep_id"]), esc(sut.get("source") or ""), esc(sut.get("version") or "unknown"), esc(sweep["generated"]))]
    gate_class = {"pass": "pass", "fail": "fail"}.get(gate["verdict"], "skipped")
    out.append('<div class="gate"><span class="s %s"><i aria-hidden="true">%s</i>Gate: %s</span><span>%s</span></div>' % (
        gate_class, STATUS_GLYPH.get(gate["verdict"], "&middot;"), esc(gate["verdict"]), esc(gate_detail(gate, sweep.get("total_cost_usd")))))
    cost = sweep.get("total_cost_usd")
    tiles = [(len(report["test_cases"]), "test cases (code checks)"), (len(report["cases"]), "cases"), (len(configs), "configurations"),
             (counts.get("pass", 0), "passed"), (counts.get("fail", 0) + counts.get("error", 0), "failed"),
             (counts.get("no_verdict", 0), "no verdict"), (counts.get("skipped", 0) + counts.get("not_scored", 0), "not run"),
             ("$%.2f" % cost if cost is not None else "n/a", "cost of the cell runs")]
    out.append('<div class="tiles">%s</div>' % "".join('<div class="tile"><b>%s</b><span>%s</span></div>' % (esc(v), esc(k)) for v, k in tiles))

    out.append("<h2>Test cases by configuration</h2>")
    out.append('<div class="wrap"><table><thead><tr><th>Test case</th><th>What it checks</th>')
    for cfg in configs:
        runs = cells_by_config.get(cfg["config_id"]) or []
        version = next((c["agent_version"] for c in runs if c.get("agent_version")), None)
        out.append("<th>%s<small>%s%s</small></th>" % (
            esc(cfg["agent"]), esc(cfg["model"].split("/")[-1]), (" &middot; " + esc(version)) if version else ""))
    out.append("</tr></thead><tbody>")
    last_group = object()
    for row in report["grid"]["rows"]:
        t = tests[row["test_case_id"]]
        group = t["case_id"]
        if group != last_group:
            last_group = group
            title = ("<code>%s</code> <span>&middot; %s%s</span>" % (esc(group), esc(t["case_name"]), (" &middot; revision %s" % t["case_revision"]) if t.get("case_revision") else "")
                     if group else "The cell as a whole <span>&middot; not part of the gate</span>")
            out.append('<tr class="group"><td colspan="%d">%s</td></tr>' % (len(configs) + 2, title))
        tag = "" if (t["gating"] or t["group"] == "cell") else '<span class="tag">not gating</span>'
        out.append('<tr><td class="id"><code>%s</code>%s</td><td class="name">%s</td>' % (esc(t["check_id"]), tag, esc(row["name"])))
        for cfg in configs:
            value = row["cells"][cfg["config_id"]]
            out.append("<td>%s</td>" % "".join(html_pill(report, r, many) for r in value["runs"]))
        out.append("</tr>")
    out.append("</tbody></table></div>")
    out.append('<p class="legend">%s One mark per attempt. A failed check is a result about the extension in that configuration. '
               "&ldquo;No verdict&rdquo; means the cell run ended without one, which says nothing about the extension.</p>" % "".join(
                   '<span class="s %s"><i aria-hidden="true">%s</i>%s</span>' % (k, STATUS_GLYPH[k], STATUS_LABEL[k]) for k in ("pass", "fail", "error", "no_verdict", "skipped", "not_scored")))

    out.append("<h2>Cell runs</h2>")
    out.append('<div class="wrap"><table><thead><tr><th>Configuration</th><th>Attempt</th><th>Run</th><th>State</th><th>Agent version</th>'
               "<th>SUT version</th><th>Cost</th><th>Duration</th></tr></thead><tbody>")
    for c in report["cells"]:
        url = run_url(report, c.get("trajectory_id"))
        state = c["state"] + ((": " + str(c.get("skip_reason") or c.get("error_class")).replace("_", " ")) if c["state"] in ("skipped", "error") else "")
        out.append("<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            esc(c["config_id"]), c["attempt"],
            ('<a class="mono" href="%s">%s</a>' % (esc(url), esc(c["trajectory_id"]))) if url else "&ndash;", esc(state),
            esc(c.get("agent_version") or "–"), esc(c.get("sut_version") or "–"),
            ("$%.2f" % c["cost_usd"]) if c.get("cost_usd") is not None else "&ndash;",
            ("%ds" % c["duration_seconds"]) if c.get("duration_seconds") is not None else "&ndash;"))
    out.append("</tbody></table></div>")
    out.append('<footer>Generated %s &middot; data: <code>%s</code> &middot; schema: <code>%s</code> (<code>%s</code>)</footer>' % (
        esc(sweep["generated"]), REPORT_FILE, SCHEMA_FILE, esc(report["schema"])))
    out.append("</main></body></html>\n")
    return "\n".join(out)


# ----------------------------------------------------------------------------- report and checks


def slug(text):
    out, prev = [], "-"
    for ch in text.lower():
        if ch.isalnum():
            out.append(ch)
            prev = ch
        elif prev != "-":
            out.append("-")
            prev = "-"
    return "".join(out).strip("-")


def cmd_report():
    plan = load_plan()
    state = read_json(rpath(STATE_FILE)) or {}
    report = read_json(rpath(REPORT_FILE))
    gate_info = ((report or {}).get("sweep") or {}).get("gate") or {}
    cells = state.get("cells") or []
    started = [c for c in cells if c.get("launches")]
    steps = [
        {"kind": "step", "id": "launch", "name": "Start the cells", "status": "pass" if started or cells else "fail",
         "message": "%d cells started, %d skipped by plan" % (len(started), len([c for c in cells if c["state"] == "skipped"]))},
        {"kind": "step", "id": "wait", "name": "Wait for the cells",
         "status": "pass" if cells and not any(c["state"] in ("planned", "running") for c in cells) else "fail",
         "message": ", ".join("%s=%s" % (cell_key(c), c["state"]) for c in cells)[:300]},
        {"kind": "step", "id": "aggregate", "name": "Aggregate", "status": "pass" if report else "fail",
         "message": gate_line(gate_info, report["sweep"].get("total_cost_usd")) if report else "no sweep_report.json"},
        {"kind": "step", "id": "summary", "name": "Write summary.md",
         "status": "pass" if os.path.isfile(rpath("summary.md")) and os.path.getsize(rpath("summary.md")) else "fail"},
    ]
    checklist = read_json(rpath("checklist.json"), {}) or {}
    entries = []
    for item in plan.get("parent_checklist") or []:
        got = checklist.get(slug(item)) or {}
        if got.get("status") in ("pass", "fail"):
            entry = {"kind": "checklist", "id": slug(item), "name": item, "status": got["status"]}
            if got.get("message"):
                entry["message"] = str(got["message"])[:300]
            entries.append(entry)
        else:
            print("WARNING: checklist.json has no pass/fail for %r (id %s)" % (item, slug(item)))
    gate = gate_info.get("verdict", "unknown")
    out = {
        "version": 2, "run_date": now(), "parameters": {"sweep_id": state.get("sweep_id")},
        "verdict": gate, "overall_passed": gate == "pass", "iterations": 1,
        "checks": steps + entries,
        "output_files": [rpath(f) for f in (HTML_FILE, REPORT_FILE, SCHEMA_FILE, GRID_FILE, "summary.md", "validation_report.json")],
        "stages": [{"name": s["id"], "passed": s["status"] == "pass", "message": s.get("message", "")} for s in steps],
        "results": {"finished": gate_info.get("finished_runs", 0), "error": gate_info.get("error_runs", 0), "skipped": gate_info.get("skipped_runs", 0)},
    }
    write_json(rpath("validation_report.json"), out)
    print("wrote validation_report.json (v2): %d steps, %d checklist entries, verdict hint %s" % (len(steps), len(entries), gate))
    return 0


def expected_run_keys(plan):
    keys = set()
    for attempt in range(1, int(plan.get("attempts") or 1) + 1):
        for cfg in plan["configs"]:
            for test in list_test_cases(plan):
                keys.add((test["test_case_id"], cfg["config_id"], attempt))
    return keys


def shape_problems(value, schema, root, path="$"):
    """The parts of JSON Schema this report's schema uses: type, enum, const,
    required, properties, additionalProperties, items, oneOf and $ref."""
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].split("/")[-1]]
    if "oneOf" in schema:
        return [] if any(not shape_problems(value, s, root, path) for s in schema["oneOf"]) else ["%s matches no allowed shape" % path]
    if "const" in schema:
        return [] if value == schema["const"] else ["%s is not %r" % (path, schema["const"])]
    if "enum" in schema:
        return [] if value in schema["enum"] else ["%s=%r is not one of %s" % (path, value, schema["enum"])]
    kinds = schema.get("type")
    if kinds:
        names = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
        ok = False
        for kind in kinds if isinstance(kinds, list) else [kinds]:
            if kind == "integer":
                ok = ok or (isinstance(value, int) and not isinstance(value, bool))
            elif kind == "number":
                ok = ok or (isinstance(value, (int, float)) and not isinstance(value, bool))
            else:
                ok = ok or isinstance(value, names[kind])
        if not ok:
            return ["%s is not %s" % (path, kinds)]
    problems = []
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                problems.append("%s lacks %s" % (path, key))
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                problems += shape_problems(value[key], sub, root, "%s.%s" % (path, key))
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for key, item in value.items():
                if key not in (schema.get("properties") or {}):
                    problems += shape_problems(item, extra, root, "%s.%s" % (path, key))
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            problems += shape_problems(item, schema["items"], root, "%s[%d]" % (path, i))
    return problems


def cmd_check(name):
    plan = load_plan()
    report = read_json(rpath(REPORT_FILE))
    if name == "report-valid":
        if not isinstance(report, dict):
            print("sweep_report.json does not parse")
            return 1
        problems = shape_problems(report, REPORT_SCHEMA, REPORT_SCHEMA)
        for r in report.get("runs") or []:
            if isinstance(r, dict) and ((r.get("state") == "finished") != (r.get("status") is not None)
                                        or (r.get("state") == "skipped" and not r.get("skip_reason"))
                                        or (r.get("state") == "error" and not r.get("error_class"))):
                problems.append("run %s x %s mixes state and status" % (r.get("test_case_id"), r.get("config_id")))
        if isinstance(report.get("runs"), list) and report.get("grid", {}).get("rows") != build_grid(plan, report["runs"]):
            problems.append("the grid is not the run rows as a table")
        if read_json(rpath(SCHEMA_FILE)) != REPORT_SCHEMA:
            problems.append("%s is missing or was edited" % SCHEMA_FILE)
        if problems:
            print("%d problems, first: %s" % (len(problems), "; ".join(problems[:3])))
            return 1
        print("sweep_report.json matches %s: %d test cases, %d run rows" % (SCHEMA_FILE, len(report["test_cases"]), len(report["runs"])))
        return 0
    if name == "rows-complete":
        report = report or {}
        got = [(r.get("test_case_id"), r.get("config_id"), r.get("attempt")) for r in report.get("runs") or []]
        want = expected_run_keys(plan)
        problems = []
        if want - set(got) or set(got) - want or len(got) != len(set(got)):
            problems.append("run rows: %d missing, %d unexpected, %d duplicated" % (len(want - set(got)), len(set(got) - want), len(got) - len(set(got))))
        want_tests = [t["test_case_id"] for t in list_test_cases(plan)]
        if [r.get("test_case_id") for r in (report.get("grid") or {}).get("rows") or []] != want_tests:
            problems.append("grid rows do not match the %d code checks of the cell runbook" % len(want_tests))
        if problems:
            print("; ".join(problems[:4]))
            return 1
        print("one run row for each of %d test cases x %d configurations x %d attempt(s)" % (
            len(want_tests), len(plan["configs"]), int(plan.get("attempts") or 1)))
        return 0
    if name == "html-report":
        try:
            with open(rpath(HTML_FILE), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            print("no %s" % HTML_FILE)
            return 1
        missing = [t["test_case_id"] for t in list_test_cases(plan) if ("<code>%s</code>" % html.escape(t["check_id"])) not in text]
        if missing or "</html>" not in text:
            print("report.html is incomplete: %d test cases missing" % len(missing))
            return 1
        print("report.html lists all %d test cases" % len(list_test_cases(plan)))
        return 0
    if name == "gate":
        runs = (report or {}).get("runs") or []
        gate = gate_of(runs) if runs else {"verdict": "unknown"}
        print(gate_line(gate, ((report or {}).get("sweep") or {}).get("total_cost_usd")) if runs else "no run rows")
        return 0 if gate["verdict"] == "pass" else 1
    if name == "no-secret-leak":
        token = os.environ.get("JETTY_API_TOKEN", "")
        if len(token) < 12:
            print("no token in the environment to scan for")
            return 0
        hits = []
        for root, _dirs, files in os.walk(results_dir()):
            for fn in files:
                try:
                    with open(os.path.join(root, fn), "rb") as f:
                        if token.encode() in f.read():
                            hits.append(fn)
                except OSError:
                    pass
        print("token found in: %s" % hits if hits else "the token appears in no output file")
        return 1 if hits else 0
    print("unknown check %r" % name)
    return 2


def cmd_rebuild():
    """Rebuild the report files from sweep_state.json and the cells' stored runs. Starts nothing."""
    plan = load_plan()
    api = api_from_env(plan)
    state = read_json(rpath(STATE_FILE)) or sys.exit("no %s in %s" % (STATE_FILE, results_dir()))
    cell_data = {cell_key(c): collect_cell(api, plan, c) for c in state["cells"] if c["state"] == "ended"}
    write_outputs(assemble_report(plan, state["sweep_id"], state["cells"], cell_data))
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "plan":
        return cmd_plan()
    if cmd == "launch":
        return cmd_launch() or 0
    if cmd == "wait":
        return cmd_wait()
    if cmd == "aggregate":
        return cmd_aggregate()
    if cmd == "rebuild":
        return cmd_rebuild()
    if cmd == "digest":
        return cmd_digest()
    if cmd == "report":
        return cmd_report()
    if cmd == "check" and len(argv) > 2:
        return cmd_check(argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
