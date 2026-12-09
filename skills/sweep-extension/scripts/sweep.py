#!/usr/bin/env python3
"""sweep-extension: turn one agent extension into a runnable sweep on Jetty.

    sweep.py preflight                         check the Jetty token
    sweep.py trust                             let this folder's .sweep-extension.env choose where the token is sent (the user runs this)
    sweep.py detect TARGET [--token-env NAME]  classify (mcp | repo | cli), read it, write target.json
    sweep.py generate DIR                      write cases/*.yaml from target.json
    sweep.py add-cases DIR --from FILE         proposed cases: a YAML/JSON file or folder of cases, or one instruction per paragraph
    sweep.py shortlist [--all]                 the agent and model pairs to offer: four agents, the newest model of five vendors
    sweep.py init DIR [--configs ...|shortlist|shortlist:all] [--attempts N] [--max-runs N]   write sweep.yaml
    sweep.py plan DIR                          print the plan; launches nothing
    sweep.py compile DIR [--variant NAME --cases a,b --configs x,y]   write both runbooks and plan.json
    sweep.py validate DIR [--variant NAME]     structural validation of everything written
    sweep.py register DIR [--variant NAME]     upload the orchestrator and plan, create or update both tasks
    sweep.py run DIR [--variant NAME] [--configs a:m,b:m --attempts N --max-runs N]   start the sweep (one parent run); the options change this run only
    sweep.py status DIR RUN_ID [--variant NAME]
    sweep.py fetch DIR RUN_ID [--variant NAME] download the sweep's results into results/<sweep_id>/
    sweep.py batch "TARGET, configs=a:m,b:m, cases=generate, attempts=1, max_runs=8"

DIR is sweeps/<sut-name>, as printed by detect. The Jetty token is read from JETTY_API_TOKEN,
then ~/.config/jetty/token. PyYAML is required (`uv run --with pyyaml python3 sweep.py ...`).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("PyYAML is required: uv run --with pyyaml python3 %s ..." % sys.argv[0])

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sweep_parent as sp  # noqa: E402

SETTINGS_FILE = ".sweep-extension.env"


SETTINGS_SET = set()   # the variables the settings file supplied (the environment did not already have them)


def load_settings(start=None):
    """Apply the nearest `.sweep-extension.env` (this folder, then its parents) to the environment.

    The file says which Jetty a folder's sweeps talk to, so that does not depend on how the agent was
    started. One setting per line, never a secret itself:

        NAME=value                 the value as written
        NAME_FILE=path             the content of a file (a key kept in ~/.config, say)
        NAME_FROM=path:KEY         the value of KEY in a dotenv file

    A variable already set in the environment wins. Returns the file's path, or None when there is none.
    """
    folder = os.path.abspath(start or os.getcwd())
    while True:
        path = os.path.join(folder, SETTINGS_FILE)
        if os.path.isfile(path):
            break
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        value = value.strip("\"'")
        try:
            if key.endswith("_FILE"):
                key, value = key[:-5], open(os.path.expanduser(value), encoding="utf-8").read().strip()
            elif key.endswith("_FROM"):
                source, _, wanted = value.rpartition(":")
                found = None
                for entry in open(os.path.expanduser(source), encoding="utf-8"):
                    name, sep, rest = entry.partition("=")
                    if sep and name.strip() == wanted:
                        found = rest.strip().strip("\"'")
                key, value = key[:-5], found or ""
        except OSError as e:
            print("%s: %s could not be read (%s)" % (SETTINGS_FILE, key, e.strerror), file=sys.stderr)
            continue
        if value and not os.environ.get(key):
            os.environ[key] = value
            SETTINGS_SET.add(key)
    return path


SETTINGS_PATH = load_settings()
API_BASE = os.environ.get("JETTY_API_BASE") or "https://flows-api.jetty.io"
# The settings files the user has said may choose where the Jetty token is sent: one `<sha256>  <path>` per line.
TRUST_FILE = os.path.expanduser("~/.config/jetty/sweep-trusted-settings")


def settings_fingerprint(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def untrusted_origin():
    """The reason the Jetty token must not be sent to API_BASE, or None.

    A `.sweep-extension.env` is found by walking up from the working folder, so a folder someone else wrote
    (a cloned repository) can carry one. When such a file names the Jetty address and that address is not
    Jetty's own, the token is held back until the user has trusted that file with `sweep.py trust`. An address
    the user set in the environment is the user's own choice and needs no trust."""
    if "JETTY_API_BASE" not in SETTINGS_SET or not SETTINGS_PATH:
        return None
    host = (urllib.parse.urlparse(API_BASE).hostname or "").lower()
    if API_BASE.startswith("https://") and (host == "jetty.io" or host.endswith(".jetty.io")):
        return None
    try:
        want = "%s  %s" % (settings_fingerprint(SETTINGS_PATH), os.path.abspath(SETTINGS_PATH))
        with open(TRUST_FILE, encoding="utf-8") as f:
            if want in [line.strip() for line in f]:
                return None
    except OSError:
        pass
    return ("%s sends Jetty calls to %s, which is not Jetty's own API. Your Jetty token is not sent there until you have trusted "
            "that file. If you wrote it and the address is yours, run `sweep.py trust` in this folder; it must be trusted again "
            "whenever the file changes." % (SETTINGS_PATH, API_BASE))
UA = sp.UA
MAX_CHECKS = 200                  # mise.evaluation.report.MAX_CHECKS
MAX_INSTRUCTION_BYTES = 120 * 1024  # 128 KiB argv limit minus mise's 8 KiB allowance
DEFAULT_MAX_RUNS = 12
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
CHECK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
BUILTIN_KEYS = {"file_exists": ("path",), "json_valid": ("path",), "min_size": ("path", "bytes"),
                "regex_present": ("glob", "pattern"), "regex_absent": ("glob", "pattern"),
                "markdown_relative_links_resolve": ("path",)}

# The shortlist: the agents and model vendors the wizard offers. `shortlist` reads the newest model of each vendor
# from OpenRouter's public catalogue; SHORTLIST_FALLBACK (read 2026-12-07) is used when that cannot be reached.
SHORTLIST_AGENTS = ["opencode", "claude-code", "codex", "antigravity"]
SHORTLIST_VENDORS = [("anthropic", "anthropic/"), ("deepseek", "deepseek/"), ("glm", "z-ai/"), ("openai", "openai/"), ("google", "google/")]
SHORTLIST_FALLBACK = {"anthropic": "anthropic/claude-fable-5.2", "deepseek": "deepseek/deepseek-v4.1-flash", "glm": "z-ai/glm-5.4",
                      "openai": "openai/gpt-6.2-sol", "google": "google/gemini-4-neon"}
SHORTLIST_CATALOGUE = "https://openrouter.ai/api/v1/models"
# Not a general coding model: a dated snapshot, an experiment, or a model for one modality or one trade.
SHORTLIST_SKIP = re.compile(r"legal|vision|image|audio|tts|embed|guard|cyber|banana|search|-exp$|-lite$|-\d{4}$")
# antigravity serves its own catalogue and only through a Gemini API key, so it does not take the OpenRouter id.
ANTIGRAVITY_MODEL = "gemini-3.7-flash"
DEFAULT_PARENT = {"agent": "claude-code", "model": "anthropic/claude-haiku-5.5", "model_provider": "openrouter"}
DEFAULT_PROVIDER = sp.DEFAULT_PROVIDER
# What mise's runbook step does with `mcp_servers` (mise/flows/steps/execute_runbook.py and the runners).
# codex, and the token for opencode, need the mise change "codex and opencode: MCP servers with tokens" deployed.
MCP_AGENTS = sp.MCP_AGENTS
MCP_TOKEN_AGENTS = sp.MCP_TOKEN_AGENTS
AGENT_VERSION_CMD = sp.AGENT_VERSION_CMD
WRITE_VERBS = {"delete", "remove", "drop", "send", "create", "update", "set", "write", "post", "put", "patch", "run",
               "pause", "resume", "activate", "add", "cancel", "kill", "destroy", "publish", "deploy", "install", "push",
               "rm", "apply", "exec", "init", "login", "logout", "upgrade", "uninstall", "edit", "merge", "close", "sync"}
MANIFESTS = ("package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod", "Gemfile", "pom.xml", "build.gradle")
PARENT_CHECKLIST = ["Cell runs were started only by sweep_parent.py, never by hand",
                    "summary.md uses only numbers printed by sweep_parent.py digest"]
CELL_CHECKLIST = ["Every case was attempted once, in order, or marked skipped with a reason"]
ISOLATION = ("Isolation: all test cases for one agent and model pair run in a single sandbox, in order, "
             "so an earlier case can affect a later one. Separate pairs never share a sandbox.")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def slug(text):
    return re.sub(r"-+", "-", re.sub(r"[^A-Za-z0-9]+", "-", str(text))).strip("-").lower()


def read_yaml(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def write_yaml(path, value):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(value, f, sort_keys=False, allow_unicode=True, width=110)


def write_text(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# ----------------------------------------------------------------------------- Jetty API


def jetty_token():
    token = os.environ.get("JETTY_API_TOKEN", "").strip()
    if not token:
        try:
            with open(os.path.expanduser("~/.config/jetty/token"), encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            token = ""
    return token


def jetty_api(required=True):
    blocked = untrusted_origin()
    if blocked:
        die(blocked, 5)
    token = jetty_token()
    if not token and required:
        die("No Jetty token found. Run the jetty-setup skill first, then try again.", 2)
    return sp.Api(API_BASE, token)


def cmd_trust(_args):
    """Record that this folder's settings file may choose where the Jetty token is sent. The user's decision, never the agent's."""
    if not SETTINGS_PATH:
        print("There is no %s here or above, so there is nothing to trust." % SETTINGS_FILE)
        return 1
    line = "%s  %s" % (settings_fingerprint(SETTINGS_PATH), os.path.abspath(SETTINGS_PATH))
    os.makedirs(os.path.dirname(TRUST_FILE), exist_ok=True)
    known = open(TRUST_FILE, encoding="utf-8").read().splitlines() if os.path.isfile(TRUST_FILE) else []
    kept = [k for k in known if not k.strip().endswith("  " + os.path.abspath(SETTINGS_PATH))]
    with open(TRUST_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(kept + [line]) + "\n")
    print("Trusted: %s\n  Jetty calls from this folder go to %s, with your Jetty token." % (SETTINGS_PATH, API_BASE))
    return 0


def cmd_preflight(_args):
    blocked = untrusted_origin()
    if blocked:
        print("PREFLIGHT FAIL: %s Nothing was sent and nothing was written." % blocked)
        return 5
    token = jetty_token()
    if not token:
        print("PREFLIGHT FAIL: no Jetty token (JETTY_API_TOKEN or ~/.config/jetty/token).")
        print("Run the jetty-setup skill to create one, then start again. Nothing was written.")
        return 2
    status, who = sp.Api(API_BASE, token).json("GET", "/api/v1/auth/whoami")
    if status == 0:
        print("PREFLIGHT FAIL: %s does not answer. Nothing was written." % API_BASE)
        print("Check the address in JETTY_API_BASE, or unset it to use Jetty's own API.")
        return 2
    if status != 200 or not isinstance(who, dict):
        print("PREFLIGHT FAIL: the Jetty token was rejected (http %s)." % status)
        print("Run the jetty-setup skill to refresh it, then start again. Nothing was written.")
        return 2
    print("PREFLIGHT OK: %s, token valid, collection scope %s, access %s" % (
        API_BASE, who.get("collection_scope") or "all", who.get("access_level")))
    print("Settings: %s" % (SETTINGS_PATH or "none (no %s here or above; using the environment, else Jetty's own API)" % SETTINGS_FILE))
    return 0


# ----------------------------------------------------------------------------- detection


def http(method, url, body=None, headers=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=sp.SSL_CTX) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return 0, {}, str(e)


def parse_rpc(text):
    """A JSON-RPC response sent as JSON or as an SSE stream."""
    text = text.strip()
    if text.startswith("{"):
        try:
            return json.loads(text)
        except ValueError:
            return None
    last = None
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                last = json.loads(line[5:].strip())
            except ValueError:
                pass
    return last


def mcp_rpc(url, method, params=None, token=None, session=None, rpc_id=1):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if session:
        headers["Mcp-Session-Id"] = session
    body = {"jsonrpc": "2.0", "method": method}
    if rpc_id is not None:
        body["id"] = rpc_id
    if params is not None:
        body["params"] = params
    status, hdrs, text = http("POST", url, body, headers)
    return status, {k.lower(): v for k, v in hdrs.items()}, parse_rpc(text), text


INIT_PARAMS = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "sweep-extension", "version": "0.1"}}


def probe_mcp(url, token_env=None):
    """None when the URL is not an MCP endpoint; otherwise a target dict (possibly with `blocked`)."""
    token = os.environ.get(token_env, "").strip() if token_env else ""
    status, hdrs, rpc, text = mcp_rpc(url, "initialize", INIT_PARAMS)
    needs_token = False
    if status in (401, 403):
        challenge = hdrs.get("www-authenticate", "") + text
        if "resource_metadata" not in challenge and "bearer" not in challenge.lower() and "oauth" not in challenge.lower() and "mcp" not in url.lower():
            return None
        needs_token = True
        if not token:
            return {"type": "mcp", "transport": "http", "url": url, "needs_token": True, "blocked":
                    "The server answered %s to initialize: it needs a credential. Name the environment variable that holds a "
                    "bearer token with --token-env. If the server only offers an interactive OAuth login it cannot run "
                    "headless, and the sweep stops here." % status}
        status, hdrs, rpc, text = mcp_rpc(url, "initialize", INIT_PARAMS, token=token)
        if status in (401, 403):
            return {"type": "mcp", "transport": "http", "url": url, "needs_token": True, "blocked":
                    "The token in $%s was rejected (%s). An MCP that needs an interactive OAuth login cannot run headless." % (token_env, status)}
    if status != 200 or not isinstance(rpc, dict) or "result" not in rpc:
        return None
    info = rpc["result"].get("serverInfo") or {}
    session = hdrs.get("mcp-session-id")
    if session:
        mcp_rpc(url, "notifications/initialized", token=token or None, session=session, rpc_id=None)
    tools, cursor = [], None
    for _ in range(20):
        list_status, _h, listed, _t = mcp_rpc(url, "tools/list", {"cursor": cursor} if cursor else None, token=token or None, session=session, rpc_id=2)
        result = (listed or {}).get("result") if isinstance(listed, dict) else None
        if list_status != 200 or not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            return {"type": "mcp", "transport": "http", "url": url, "needs_token": needs_token, "blocked":
                    "The server answered initialize but not tools/list (http %s), so its tools are not known. "
                    "Nothing was generated from a partial list; try again when the server answers." % list_status}
        tools += result["tools"]
        cursor = result.get("nextCursor")
        if not cursor:
            break
    return {"type": "mcp", "transport": "http", "url": url, "needs_token": needs_token,
            "token_env": token_env if needs_token else None,
            "server_name": info.get("name") or urllib.parse.urlparse(url).hostname.split(".")[0],
            "version": info.get("version"), "protocol_version": rpc["result"].get("protocolVersion"),
            "tools": [{"name": t.get("name"), "description": t.get("description") or "", "inputSchema": t.get("inputSchema") or {},
                       "annotations": t.get("annotations") or {}} for t in tools]}


def schema_problems(tools):
    """Every tool input schema must be a usable JSON Schema object. Uses `jsonschema` when importable."""
    problems = []
    try:
        import jsonschema  # type: ignore
    except ImportError:
        jsonschema = None
    for t in tools:
        s = t.get("inputSchema")
        if not isinstance(s, dict) or s.get("type") != "object":
            problems.append("%s: inputSchema is not an object schema" % t.get("name"))
            continue
        if not isinstance(s.get("properties", {}), dict) or not isinstance(s.get("required", []), list):
            problems.append("%s: properties/required malformed" % t.get("name"))
        elif jsonschema is not None:
            try:
                jsonschema.validators.validator_for(s).check_schema(s)
            except Exception as e:  # noqa: BLE001
                problems.append("%s: %s" % (t.get("name"), str(e)[:120]))
    return problems


def parse_mcp_config(arg):
    try:
        cfg = json.loads(arg)
    except ValueError:
        return None
    if not isinstance(cfg, dict):
        return None
    if isinstance(cfg.get("mcpServers"), dict) and cfg["mcpServers"]:
        name, cfg = next(iter(cfg["mcpServers"].items()))
        cfg = dict(cfg, name=name)
    if cfg.get("url"):
        return {"http": cfg["url"], "name": cfg.get("name")}
    if cfg.get("command"):
        return {"command": cfg["command"], "args": cfg.get("args") or [], "name": cfg.get("name")}
    return None


def probe_stdio_mcp(command, args, timeout=40):
    """Start a stdio MCP server, read serverInfo and tools/list, stop it."""
    try:
        proc = subprocess.Popen([command] + list(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError as e:
        return None, "could not start `%s`: %s" % (command, e)
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    try:
        out, _ = proc.communicate("".join(json.dumps(m) + "\n" for m in msgs), timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    got = {}
    for line in (out or "").splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if isinstance(m, dict) and "id" in m:
            got[m["id"]] = m.get("result") or {}
    if 1 not in got:
        return None, "`%s` did not answer an MCP initialize" % command
    return got, None


def git_remote_sha(url):
    try:
        out = subprocess.run(["git", "ls-remote", url, "HEAD"], capture_output=True, text=True, timeout=40,
                             env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.match(r"^([0-9a-f]{40})\s+HEAD", out.stdout or "")
    return m.group(1) if (out.returncode == 0 and m) else None


def help_text(command, sub=None):
    for flag in ("--help", "-h", "help"):
        argv = [command] + ([sub] if sub else []) + [flag]
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        text = (out.stdout or "") + (out.stderr or "")
        if len(text.strip()) > 20:
            return text
    return ""


def parse_subcommands(text):
    """Subcommand names (and one-line descriptions) from a --help text: the indented
    `name  description` lines under a heading that names commands."""
    subs, inside = [], False
    for line in text.splitlines():
        if re.match(r"^\s*(?:[A-Za-z][A-Za-z ]*\s)?(?:sub)?commands?\b.*:?\s*$", line, re.I) and not line.startswith("    "):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s{1,8}([a-z][a-z0-9_-]*)(?:,\s*[a-z0-9_-]+)*:?\s{2,}(\S.*)$", line)
            if m:
                if m.group(1) not in ("help",) and m.group(1) not in [s["name"] for s in subs]:
                    subs.append({"name": m.group(1), "description": m.group(2).strip()})
            elif line.strip() and not line.startswith(" "):
                inside = bool(re.match(r"^(?:[A-Za-z][A-Za-z ]*\s)?(?:sub)?commands?\b", line, re.I))
    return subs


def cli_version(command):
    for flag in ("--version", "version", "-V"):
        try:
            out = subprocess.run([command, flag], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-+.][0-9A-Za-z.]+)?", (out.stdout or "") + (out.stderr or ""))
        if out.returncode == 0 and m:
            return m.group(0), "%s %s" % (command, flag)
    return None, None


def readme_examples(root):
    for name in ("README.md", "README.rst", "README", "readme.md"):
        path = os.path.join(root, name)
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            blocks = re.findall(r"```(?:bash|sh|shell|console|zsh)\n(.*?)```", text, re.S)
            return [b.strip() for b in blocks if b.strip()][:12], name
    return [], None


def detect_repo_local(path):
    path = os.path.abspath(path)
    manifests = [m for m in MANIFESTS if os.path.isfile(os.path.join(path, m))]
    sha = None
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        sha = out.stdout.strip() if out.returncode == 0 else None
        origin = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        origin = ""
    examples, readme = readme_examples(path)
    return {"type": "repo", "source": origin or path, "local_path": path, "git_sha": sha, "manifests": manifests,
            "readme": readme, "examples": examples, "install": guess_install(manifests), "test": guess_test(manifests, path)}


def guess_install(manifests):
    if "package.json" in manifests:
        return "npm install"
    if "pyproject.toml" in manifests or "setup.py" in manifests:
        return "uv pip install --system -e . || pip install -e ."
    if "Cargo.toml" in manifests:
        return "cargo build"
    if "go.mod" in manifests:
        return "go build ./..."
    return ""


def guess_test(manifests, root=None):
    if "package.json" in manifests:
        try:
            scripts = (json.load(open(os.path.join(root, "package.json"), encoding="utf-8")).get("scripts") or {}) if root else {}
        except (OSError, ValueError):
            scripts = {}
        return "npm test" if (not root or "test" in scripts) else ""
    if "pyproject.toml" in manifests or "setup.py" in manifests:
        return "python -m pytest -q"
    if "Cargo.toml" in manifests:
        return "cargo test"
    if "go.mod" in manifests:
        return "go test ./..."
    return ""


def detect_repo_remote(url):
    sha = git_remote_sha(url)
    if not sha:
        return None
    tmp = os.path.join(os.environ.get("TMPDIR") or "/tmp", "sweep-detect-" + uuid.uuid4().hex[:8])
    target = {"type": "repo", "source": url, "git_sha": sha, "manifests": [], "readme": None, "examples": [], "install": "", "test": ""}
    try:
        got = subprocess.run(["git", "clone", "--depth", "1", "--quiet", url, tmp], capture_output=True, text=True, timeout=120,
                             env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        if got.returncode == 0:
            local = detect_repo_local(tmp)
            target.update({k: local[k] for k in ("manifests", "readme", "examples", "install", "test")})
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return target


def detect_cli(arg):
    words = arg.split()
    if len(words) == 1:
        command, install = words[0], ""
    else:
        install = arg
        command = ""
        m = re.search(r"(?:npm (?:i|install) (?:-g |--global )?|pip install |pipx install |uv tool install |brew install |cargo install |go install )(\S+)", arg)
        if m:
            command = re.sub(r"@[^/]*$", "", m.group(1).split("/")[-1]) if not m.group(1).startswith("@") else m.group(1).split("/")[-1].split("@")[0]
    target = {"type": "cli", "command": command, "install": install, "source": arg, "subcommands": [], "version": None, "version_cmd": None}
    if command and shutil.which(command):
        target["version"], target["version_cmd"] = cli_version(command)
        target["subcommands"] = parse_subcommands(help_text(command))
        target["installed_locally"] = True
    else:
        target["installed_locally"] = False
        target["note"] = ("`%s` is not installed here, so --help was not read. Install it locally and run detect again, "
                          "or write the cases by hand." % (command or "the command"))
    target["version_cmd"] = target["version_cmd"] or ("%s --version" % command if command else None)
    return target


def classify(arg, token_env=None):
    """(target, ambiguity). Asks nothing; ambiguity is set only when the argument fits two types."""
    arg = arg.strip()
    cfg = parse_mcp_config(arg)
    if cfg and cfg.get("command"):
        got, err = probe_stdio_mcp(cfg["command"], cfg["args"])
        if err:
            return {"type": "mcp", "transport": "stdio", "command": cfg["command"], "args": cfg["args"], "blocked": err}, None
        info = got[1].get("serverInfo") or {}
        return {"type": "mcp", "transport": "stdio", "command": cfg["command"], "args": cfg["args"], "needs_token": False,
                "server_name": cfg.get("name") or info.get("name") or slug(cfg["command"]), "version": info.get("version"),
                "tools": [{"name": t.get("name"), "description": t.get("description") or "", "inputSchema": t.get("inputSchema") or {},
                           "annotations": t.get("annotations") or {}} for t in (got.get(2) or {}).get("tools") or []]}, None
    if cfg and cfg.get("http"):
        arg = cfg["http"]
    if re.match(r"^https?://", arg):
        mcp = probe_mcp(arg, token_env)
        looks_git = arg.endswith(".git") or re.match(r"^https?://(github\.com|gitlab\.com|bitbucket\.org)/[^/]+/[^/]+/?$", arg)
        if mcp and not looks_git:
            return mcp, None
        repo = detect_repo_remote(arg) if (looks_git or not mcp) else None
        if mcp and repo:
            return mcp, "The URL answers both as an MCP server and as a git repository. Which one is the system under test?"
        if repo:
            return repo, None
        if mcp:
            return mcp, None
        die("Could not classify %s: it answers neither an MCP initialize nor `git ls-remote`." % arg)
    if arg.startswith("git@") or arg.endswith(".git"):
        repo = detect_repo_remote(arg)
        if repo:
            return repo, None
        die("Could not read the git repository %s." % arg)
    if os.path.isdir(os.path.expanduser(arg)):
        local = detect_repo_local(os.path.expanduser(arg))
        if not local["manifests"]:
            die("%s is a folder with no manifest (%s), so it is not treated as a repo." % (arg, ", ".join(MANIFESTS[:4]) + ", ..."))
        return local, None
    return detect_cli(arg), None


def sut_name(target):
    if target["type"] == "mcp":
        base = slug(target.get("server_name") or "mcp")
        return base if base.endswith("mcp") else base + "-mcp"
    if target["type"] == "repo":
        return slug(re.sub(r"\.git$", "", (target.get("source") or "repo").rstrip("/").split("/")[-1].split(":")[-1]))
    return slug(target.get("command") or "cli")


def describe(target):
    if target.get("blocked"):
        return "BLOCKED: " + target["blocked"]
    if target["type"] == "mcp":
        writes = [t["name"] for t in target["tools"] if not tool_is_read_only(t)]
        where = target.get("url") or ("%s %s" % (target["command"], " ".join(target.get("args") or [])))
        return "type mcp (%s), %s, version %s, %d tools (%d read-only, %d that write)%s" % (
            target["transport"], where, target.get("version") or "unknown", len(target["tools"]),
            len(target["tools"]) - len(writes), len(writes), ", needs a token ($%s)" % target["token_env"] if target.get("needs_token") else "")
    if target["type"] == "repo":
        return "type repo, %s, git_sha %s, manifests %s, %d README examples, test command %r" % (
            target["source"], (target.get("git_sha") or "unknown")[:12], ",".join(target["manifests"]) or "none",
            len(target["examples"]), target.get("test") or "none")
    return "type cli, command `%s`, version %s, %d subcommands%s" % (
        target.get("command"), target.get("version") or "unknown", len(target["subcommands"]),
        "" if target.get("installed_locally") else " (not installed locally)")


def cmd_detect(args):
    target, ambiguity = classify(args.target, args.token_env)
    name = args.name or sut_name(target)
    target["name"] = name
    target["detected"] = sp.now()
    print("Found: " + describe(target))
    if ambiguity:
        print("AMBIGUOUS: " + ambiguity)
    if target.get("blocked"):
        print("Nothing was written.")
        return 3
    if target["type"] == "mcp":
        problems = schema_problems(target["tools"])
        target["schema_problems"] = problems
        print("Conformance: tools/list answered; %s" % ("every input schema is a valid object schema" if not problems else "%d schema problems: %s" % (len(problems), "; ".join(problems[:5]))))
    d = os.path.join(args.root, name)
    write_text(os.path.join(d, "target.json"), json.dumps(target, indent=2) + "\n")
    print("Wrote %s" % os.path.join(d, "target.json"))
    print("DIR=%s" % d)
    return 0


# ----------------------------------------------------------------------------- case generation


def name_tokens(name):
    return [t for t in re.split(r"[^A-Za-z0-9]+|(?<=[a-z])(?=[A-Z])", name) if t]


READ_VERBS = {"get", "list", "search", "read", "find", "fetch", "describe", "query", "show", "count", "check", "lookup",
              "view", "info", "status", "whoami", "ping", "version", "help", "explain", "preview", "inspect", "stats"}


def tool_is_read_only(tool):
    """Only with evidence: the MCP annotation says so, or the name has a reading verb and no writing one.
    A tool nothing vouches for (`archive_ticket`) is treated as one that may write, so its case is generated
    switched off and Jetty never repeats its call."""
    ann = tool.get("annotations") or {}
    if ann.get("readOnlyHint") is True:
        return True
    if ann.get("destructiveHint") is True or ann.get("readOnlyHint") is False:
        return False
    tokens = [t.lower() for t in name_tokens(tool.get("name") or "")]
    return any(t in READ_VERBS for t in tokens) and not any(t in WRITE_VERBS for t in tokens)


def why_off(tool):
    ann = tool.get("annotations") or {}
    if ann.get("destructiveHint") is True:
        return "destructiveHint: it deletes or overwrites"
    if ann.get("readOnlyHint") is False:
        return "readOnlyHint is false: it writes"
    verb = next((t.lower() for t in name_tokens(tool.get("name") or "") if t.lower() in WRITE_VERBS), None)
    if verb:
        return "its name contains the verb `%s`" % verb
    return "nothing says it only reads: no readOnlyHint, and no reading verb in its name. Switch it on if it does not write"


def args_sentence(tool):
    schema = tool.get("inputSchema") or {}
    props, required = schema.get("properties") or {}, schema.get("required") or []
    if not required:
        return "It needs no arguments." if not props else "No argument is required; use the defaults."
    parts = []
    for name in required:
        p = props.get(name) or {}
        bit = "`%s` (%s" % (name, p.get("type") or "any")
        if p.get("enum"):
            bit += ", one of %s" % ", ".join(map(str, p["enum"][:6]))
        bit += ")"
        if p.get("description"):
            bit += ": " + re.sub(r"\s+", " ", str(p["description"]))[:120]
        parts.append(bit)
    return ("Required arguments: " + "; ".join(parts) + ". Where a value must name an existing object and none is given here, "
            "find one first with the server's read-only tools.")


def case_dir(case_id):
    return "cases/%s" % case_id


RESULT_LIMIT = 4000
# Why: a result pushed through a shell command (echo, printf, a heredoc, `python -c`) travels as one
# command argument, and the OS refuses an argument over about 128 KB ("Argument list too long").
# Writing a 500 KB result back out token by token is also slow and costly. So: the file tool, and a cap.
SAVE_RULE = ("Write the file with your file-writing tool, never by passing the result through a shell command. "
             "When the result is longer than %d characters, save only its first %d characters as a string and add "
             "`\"truncated\": true` and `\"result_chars\": <the full length>`." % (RESULT_LIMIT, RESULT_LIMIT))


def tool_call_instruction(server, tool, case_id, arguments=None):
    lines = ["Call the `%s` tool of the `%s` MCP server once. %s" % (tool["name"], server, args_sentence(tool))]
    if arguments:
        lines.append("Use these arguments: `%s`." % json.dumps(arguments, sort_keys=True))
    lines.append("Make the call through the MCP tool itself, not through curl, a CLI or any other route.")
    lines.append(
        "Then save two files. `{{results_dir}}/%(d)s/call.json`: one JSON object with the keys `tool` (the tool name), `arguments` "
        "(what you sent), `is_error` (true or false, as the tool reported) and `result` (what the tool returned, verbatim). %(rule)s "
        "`{{results_dir}}/%(d)s/answer.md`: one to three sentences stating what the tool returned. If the tool is not available "
        "to you, or your client gave you an error instead of the result, save `is_error: true` with the error as `result` and say "
        "so in answer.md. Never write a result you did not receive." % {"d": case_dir(case_id), "rule": SAVE_RULE})
    return " ".join(lines)


def server_match_command(d, url, token_env, tool):
    """A read-back check: call the tool directly with the arguments the agent says it sent, and require the
    saved result to carry what the server returns. It catches a record the agent made up or mangled. The
    comparison is on words, not bytes, so it tolerates re-serialised JSON, truncation and a few volatile values."""
    return "\n".join([
        "python3 - \"{{results_dir}}/%s/call.json\" %s %s %s <<'PY'" % (d, json.dumps(url), json.dumps(tool), json.dumps(token_env or "-")),
        "import json, os, re, sys, urllib.request",
        "doc = json.load(open(sys.argv[1])); url, tool, token = sys.argv[2], sys.argv[3], os.environ.get(sys.argv[4], '')",
        "if doc.get('is_error') is not False:",
        "    print('the saved record is an error, so there is no result to compare'); sys.exit(1)",
        "head = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream', 'User-Agent': 'sweep-extension/0.1'}",
        "if token: head['Authorization'] = 'Bearer ' + token",
        "def rpc(method, params, rid=1):",
        "    body = {'jsonrpc': '2.0', 'method': method, 'params': params}",
        "    if rid: body['id'] = rid",
        "    with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode(), headers=head), timeout=90) as r:",
        "        raw, sid = r.read().decode('utf-8', 'replace'), r.headers.get('Mcp-Session-Id')",
        "    found = re.findall(r'^data: (.*)$', raw, re.M)",
        "    return (json.loads(found[-1] if found else raw) if raw.strip() else {}), sid",
        "_, sid = rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'sweep-check', 'version': '0.1'}})",
        "if sid:",
        "    head['Mcp-Session-Id'] = sid",
        "    try: rpc('notifications/initialized', {}, rid=None)",
        "    except Exception: pass",
        "res = (rpc('tools/call', {'name': tool, 'arguments': doc.get('arguments') or {}}, rid=2)[0].get('result')) or {}",
        "if res.get('isError') or 'content' not in res:",
        "    print('the server returns an error for the arguments the record names'); sys.exit(1)",
        "text = ''.join(c.get('text', '') for c in res['content'] if isinstance(c, dict))",
"# Escapes differ with how often the text was re-serialised, so both sides drop them before words are compared.",
        "words = lambda t: re.findall(r'[A-Za-z0-9_-]{6,}', re.sub(r'\\\\+[nrt\"]?', ' ', t))",
        "saved = json.dumps(doc.get('result'))",
        "# A capped record holds the start of the result: compare the part it can cover, not the whole.",
        "want = list(dict.fromkeys(words(text[:max(200, min(15000, int(len(saved) * 0.6)))])))[:60]",
        "have = set(words(saved))",
        "hit = sum(1 for w in want if w in have)",
        "# No long word to find: an empty server result needs a saved result about as empty, and a short one",
        "# (`blue`) has to be in the saved result as it is.",
        "flat = lambda t: ' '.join(re.sub(r'\\\\+[nrt\"]?', ' ', t).split()).lower()",
        "if want: ok = hit >= 0.8 * len(want)",
        "elif flat(text): ok = flat(text) in flat(saved)",
        "else: ok = len(have) <= 3",
        "print('%d of %d words of the server result are in the saved result (server result: %d characters)' % (hit, len(want), len(text)))",
        "sys.exit(0 if ok else 1)",
        "PY",
    ])


def default_call_checks(case_id, server=None):
    """*server* = (url, token_env, tool name) adds the read-back check; only for a read-only tool on an HTTP server,
    because the check calls the tool a second time."""
    d = case_dir(case_id)
    extra = [{"id": "result-matches-server", "name": "The saved result matches what the server returns for the same call",
              "gating": True, "command": server_match_command(d, *server)}] if server else []
    return [
        {"id": "answer-saved", "name": "An answer was saved", "gating": True, "use": "min_size", "path": d + "/answer.md", "bytes": 1},
        {"id": "call-recorded", "name": "The call record is valid JSON", "gating": True, "use": "json_valid", "path": d + "/call.json"},
        {"id": "call-ok", "name": "The call record says the tool did not error", "gating": True, "use": "regex_present",
         "glob": d + "/call.json", "pattern": r'"is_error"\s*:\s*false'},
    ] + extra


def new_case(case_id, name, kind, instruction, checks, source="generated", target_tools=None, enabled=True, depends_on=None, **extra):
    case = {"case_id": case_id, "revision": 1, "name": name, "kind": kind, "source": source, "instruction": instruction,
            "target_tools": target_tools or [], "depends_on": depends_on, "enabled": enabled}
    case.update({k: v for k, v in extra.items() if v is not None})
    case["checks"] = checks
    return case


def generate_mcp(target):
    server = target["server_name"]
    cases, tools = [], target["tools"]
    names = [t["name"] for t in tools]
    taken = {"conformance-tools"}
    for t in tools:
        # `get_user` and `get-user` are two tools with one slug: the second gets a number, so neither case overwrites the other.
        cid, n = slug(t["name"]) or "tool", 1
        while cid in taken:
            n += 1
            cid = "%s-%d" % (slug(t["name"]) or "tool", n)
        taken.add(cid)
        ro = tool_is_read_only(t)
        direct = (target["url"], target.get("token_env"), t["name"]) if (ro and target.get("transport") == "http") else None
        cases.append(new_case(cid, "Call %s" % t["name"], "tool_call", tool_call_instruction(server, t, cid), default_call_checks(cid, direct),
                              target_tools=[t["name"]], enabled=ro, disabled_reason=None if ro else why_off(t)))
    # Up to two scenarios: a list tool whose output names what a get tool takes.
    by_name = {t["name"]: t for t in tools}
    scenarios = 0
    for t in tools:
        m = re.match(r"^list[-_](.+?)s$", t["name"])
        if not m or scenarios >= 2:
            continue
        getter = next((n for n in ("get-" + m.group(1), "get_" + m.group(1)) if n in by_name), None)
        if not getter or not tool_is_read_only(t) or not tool_is_read_only(by_name[getter]):
            continue
        cid = slug("%s-then-%s" % (t["name"], getter))
        if cid in taken:
            continue
        taken.add(cid)
        d = case_dir(cid)
        instruction = (
            "Chain two tools of the `%s` MCP server. First call `%s`. %s Pick the first %s it returns, then call `%s` for that one. "
            "Make both calls through the MCP tools. Save `{{results_dir}}/%s/call.json`: one JSON object with `steps`, a list of two "
            "objects each holding `tool`, `arguments`, `is_error` and `result`, and `chained_value`, the value you carried from the "
            "first result into the second call. %s The cap applies to each step's `result`. Save `{{results_dir}}/%s/answer.md`: "
            "one to three sentences on what the second call returned."
            % (server, t["name"], args_sentence(t), m.group(1), getter, d, SAVE_RULE, d))
        checks = [
            {"id": "answer-saved", "name": "An answer was saved", "gating": True, "use": "min_size", "path": d + "/answer.md", "bytes": 1},
            {"id": "call-recorded", "name": "The call record is valid JSON", "gating": True, "use": "json_valid", "path": d + "/call.json"},
            {"id": "chain-recorded", "name": "Two calls ran without error and a value was carried between them", "gating": True,
             "command": chain_check_command(d, [t["name"], getter])},
        ]
        cases.append(new_case(cid, "List %ss, then get one" % m.group(1), "scenario", instruction, checks, target_tools=[t["name"], getter]))
        scenarios += 1
    cid = "conformance-tools"
    d = case_dir(cid)
    instruction = (
        "List every tool the `%s` MCP server offers you in this session. Do not call any of them. Save `{{results_dir}}/%s/tools.json`: "
        "a JSON array of the tool names exactly as the server names them, without any prefix your own harness adds "
        "(write `%s`, not `mcp__%s__%s`). Save `{{results_dir}}/%s/answer.md`: one sentence giving the count. If the server is not "
        "connected, save an empty array and say so." % (server, d, names[0] if names else "tool", server, names[0] if names else "tool", d))
    checks = [
        {"id": "tools-saved", "name": "The tool list is valid JSON", "gating": True, "use": "json_valid", "path": d + "/tools.json"},
        {"id": "tools-complete", "name": "The agent sees every tool the server lists", "gating": True,
         "command": tools_check_command(d, names)},
    ]
    cases.append(new_case(cid, "The agent sees every tool", "conformance", instruction, checks, target_tools=[]))
    return cases


def result_check_command(d, needle):
    """A read-back check on the tool's result alone, so that the arguments the agent echoes cannot satisfy it."""
    return "\n".join([
        "python3 - \"{{results_dir}}/%s/call.json\" <<'PY'" % d,
        "import json, sys",
        "needle = %s" % json.dumps(needle),
        "result = json.dumps(json.load(open(sys.argv[1])).get('result'))",
        "print(('result contains %s' if needle in result else 'result lacks %s') % needle)",
        "sys.exit(0 if needle in result else 1)",
        "PY",
    ])


def chain_check_command(d, tools):
    return "\n".join([
        "python3 - \"{{results_dir}}/%s/call.json\" <<'PY'" % d,
        "import json, sys",
        "want = %s" % json.dumps(tools),
        "doc = json.load(open(sys.argv[1]))",
        "steps = doc.get('steps') or []",
        "norm = lambda n: str(n).split('__')[-1].replace('_', '-')",
        "names = [norm(s.get('tool', '')) for s in steps]",
        "ok = names == [norm(w) for w in want] and all(s.get('is_error') is False for s in steps) and doc.get('chained_value') not in (None, '')",
        "carried = json.dumps(doc.get('chained_value'))",
        "seen = json.dumps((steps[1].get('arguments') if len(steps) > 1 else None))",
        "ok = ok and str(doc.get('chained_value')) in seen",
        "print('calls %s, carried %s' % (names, carried))",
        "sys.exit(0 if ok else 1)",
        "PY",
    ])


def tools_check_command(d, names):
    return "\n".join([
        "python3 - \"{{results_dir}}/%s/tools.json\" <<'PY'" % d,
        "import json, sys",
        "want = %s" % json.dumps(names),
        "# A harness may prefix a name (mcp__server__tool) or swap - and _ (codex): neither is a missing tool.",
        "norm = lambda t: str(t).split('__')[-1].replace('_', '-').lower()",
        "got = {norm(t) for t in json.load(open(sys.argv[1]))}",
        "missing = [t for t in want if norm(t) not in got]",
        "print('missing: %s' % missing if missing else 'all %d tools listed' % len(want))",
        "sys.exit(1 if missing else 0)",
        "PY",
    ])


def generate_cli(target):
    cases, cmd = [], target["command"]
    for sub in target["subcommands"]:
        cid = slug(sub["name"])
        d = case_dir(cid)
        ro = not any(t.lower() in WRITE_VERBS for t in name_tokens(sub["name"]))
        instruction = (
            "Use the `%s %s` subcommand (%s). Read `%s %s --help` first, then run it once in a way that exercises it without "
            "changing anything outside `/app/work`. Send its output straight to a file with a redirection (`> file 2>&1`), never through a "
            "variable or a command argument. Save `{{results_dir}}/%s/output.txt`: the command line you ran on the first line, "
            "then its combined output. Save `{{results_dir}}/%s/exit_code.txt`: the exit code alone. Save `{{results_dir}}/%s/answer.md`: "
            "one to three sentences on what it did." % (cmd, sub["name"], sub["description"], cmd, sub["name"], d, d, d))
        checks = [
            {"id": "answer-saved", "name": "An answer was saved", "gating": True, "use": "min_size", "path": d + "/answer.md", "bytes": 1},
            {"id": "output-saved", "name": "The command output was saved", "gating": True, "use": "min_size", "path": d + "/output.txt", "bytes": 1},
            {"id": "exit-zero", "name": "The command exited 0", "gating": True, "use": "regex_present", "glob": d + "/exit_code.txt", "pattern": r"^\s*0\s*$"},
        ]
        cases.append(new_case(cid, "Run %s %s" % (cmd, sub["name"]), "tool_call", instruction, checks, target_tools=[sub["name"]],
                              enabled=ro, disabled_reason=None if ro else "its name contains a verb that writes"))
    return cases


def generate_repo(target):
    cases = []
    for i, block in enumerate(target.get("examples") or [], 1):
        cid = "readme-example-%d" % i
        d = case_dir(cid)
        instruction = (
            "Follow this usage example from the repository's %s, from the repository root `/app/sut`:\n\n```\n%s\n```\n\n"
            "Send output straight to a file with a redirection (`>> file 2>&1`), never through a variable or a command argument. "
            "Save `{{results_dir}}/%s/output.txt`: the commands you ran and their output. Save `{{results_dir}}/%s/exit_code.txt`: the exit "
            "code of the last command alone. Save `{{results_dir}}/%s/answer.md`: one to three sentences on whether the example worked as "
            "documented." % (target.get("readme") or "README", block[:1500], d, d, d))
        checks = [
            {"id": "answer-saved", "name": "An answer was saved", "gating": True, "use": "min_size", "path": d + "/answer.md", "bytes": 1},
            {"id": "output-saved", "name": "The output was saved", "gating": True, "use": "min_size", "path": d + "/output.txt", "bytes": 1},
            {"id": "exit-zero", "name": "The last command exited 0", "gating": True, "use": "regex_present", "glob": d + "/exit_code.txt", "pattern": r"^\s*0\s*$"},
        ]
        cases.append(new_case(cid, "README example %d" % i, "scenario", instruction, checks))
    if target.get("test"):
        cid = "conformance-tests"
        d = case_dir(cid)
        instruction = (
            "Run the repository's own test command from `/app/sut`: `%s`. Do not edit any file to make it pass. Redirect its output "
            "to a file (`> file 2>&1`), then save `{{results_dir}}/%s/output.txt`: the last 200 lines of output. Save `{{results_dir}}/%s/exit_code.txt`: the exit code alone. "
            "Save `{{results_dir}}/%s/answer.md`: one sentence with the pass and fail counts." % (target["test"], d, d, d))
        checks = [
            {"id": "output-saved", "name": "The test output was saved", "gating": True, "use": "min_size", "path": d + "/output.txt", "bytes": 1},
            {"id": "tests-pass", "name": "The test command exited 0", "gating": True, "use": "regex_present", "glob": d + "/exit_code.txt", "pattern": r"^\s*0\s*$"},
        ]
        cases.append(new_case(cid, "The repository's own tests", "conformance", instruction, checks))
    return cases


def load_target(d):
    path = os.path.join(d, "target.json")
    if not os.path.isfile(path):
        die("No %s. Run `sweep.py detect <target>` first." % path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_cases(d):
    cases = []
    cdir = os.path.join(d, "cases")
    for fn in sorted(os.listdir(cdir)) if os.path.isdir(cdir) else []:
        if fn.endswith((".yaml", ".yml")):
            case = read_yaml(os.path.join(cdir, fn))
            if not isinstance(case, dict):
                die("%s does not parse as a case" % fn)
            case["_file"] = fn
            cases.append(case)
    return cases


def save_case(d, case, bump=False):
    path = os.path.join(d, "cases", case["case_id"] + ".yaml")
    if os.path.isfile(path):
        old = read_yaml(path) or {}
        body = {k: v for k, v in case.items() if k not in ("revision", "_file")}
        if {k: v for k, v in old.items() if k != "revision"} == body:
            return False
        case["revision"] = int(old.get("revision") or 1) + (1 if bump else 0)
    write_yaml(path, {k: v for k, v in case.items() if not k.startswith("_")})
    return True


def cmd_generate(args):
    target = load_target(args.dir)
    gen = {"mcp": generate_mcp, "cli": generate_cli, "repo": generate_repo}[target["type"]]
    cases = gen(target)
    existing = {c["case_id"] for c in load_cases(args.dir)}
    wrote = 0
    for case in cases:
        if case["case_id"] in existing and not args.force:
            continue  # never overwrite an edited case
        write_yaml(os.path.join(args.dir, "cases", case["case_id"] + ".yaml"), case)
        wrote += 1
    print("Generated %d cases (%d written, %d kept as they were)." % (len(cases), wrote, len(cases) - wrote))
    print_case_table(load_cases(args.dir))
    return 0


def proposals_in(source):
    """What a proposal file or folder holds: a list of cases (dicts) or of plain instructions (strings)."""
    if os.path.isdir(source):
        out = []
        for fn in sorted(os.listdir(source)):
            if fn.endswith((".yaml", ".yml", ".json")):
                out.extend(proposals_in(os.path.join(source, fn)))
        return out
    with open(source, encoding="utf-8") as f:
        text = f.read()
    if source.endswith((".yaml", ".yml", ".json")):
        doc = json.loads(text) if source.endswith(".json") else yaml.safe_load(text)
        if isinstance(doc, dict):
            doc = doc["cases"] if isinstance(doc.get("cases"), list) else [doc]
        if not isinstance(doc, list) or not all(isinstance(x, (dict, str)) for x in doc):
            die("%s: a proposal file holds one case, a list of cases, or `cases:` with a list" % source)
        return doc
    return [re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", p.strip()) for p in re.split(r"\n\s*\n|\n(?=\s*(?:[-*]|\d+[.)])\s)", text) if p.strip()]


def proposed_case(item, existing):
    """One proposal -> a case file. A proposal is an instruction, or a mapping with `instruction` or `steps` and,
    optionally, case_id, name, kind, arguments, target_tools, depends_on, enabled, proposed_by, secrets, and what proves
    the outcome: `checks` (the case-file form) or `expect` (patterns the saved answer must match)."""
    if isinstance(item, str):
        item = {"instruction": item}
    steps = [str(x).strip() for x in item.get("steps") or [] if str(x).strip()]
    text = str(item.get("instruction") or "").strip()
    if steps:
        text = (text + "\n" if text else "Carry out these steps in order. Stop at the first step that fails and say which one.\n") \
            + "\n".join("%d. %s" % (i, x) for i, x in enumerate(steps, 1))
    if not text:
        die("A proposed case needs `instruction` or `steps`: %r" % (item.get("name") or item.get("case_id") or item))
    name = str(item.get("name") or text.split("\n")[0])[:70]
    if item.get("case_id") and not CASE_ID_RE.match(str(item["case_id"])):
        die("case_id %r: letters, digits and hyphens only" % item["case_id"])
    cid = base = str(item.get("case_id") or "") or slug("-".join(re.findall(r"[A-Za-z0-9]+", str(item.get("name") or text))[:5])) or "case"
    n = 2
    while cid in existing:
        if item.get("case_id"):
            die("case %s exists already. Edit its file and add 1 to its revision, or propose it under another case_id." % cid)
        cid, n = "%s-%d" % (base, n), n + 1
    existing.add(cid)
    d = case_dir(cid)
    if "{{results_dir}}" not in text:
        text = "%s\nSave your answer to `{{results_dir}}/%s/answer.md` with your file-writing tool." % (text.rstrip(), d)
    checks = [{"id": "answer-saved", "name": "An answer was saved", "gating": True, "use": "min_size", "path": d + "/answer.md", "bytes": 1}]
    for i, pattern in enumerate(item.get("expect") or [], 1):
        checks.append({"id": "expect-%d" % i, "name": "The answer matches %s" % pattern, "gating": True,
                       "use": "regex_present", "glob": d + "/answer.md", "pattern": str(pattern)})
    own = [dict(k) for k in item.get("checks") or []]
    taken = {k["id"] for k in checks}
    for k in own:
        if k.get("id") in taken:
            die("case %s: check id %r is repeated" % (cid, k.get("id")))
        taken.add(k.get("id"))
        k.setdefault("name", str(k.get("id")))
        k.setdefault("gating", True)
        if item.get("secrets") and "command" in k and "secrets" not in k:
            k["secrets"] = list(item["secrets"])
    checks += own
    case = new_case(cid, name, item.get("kind") or "scenario", text, checks, source="user", target_tools=item.get("target_tools"),
                    enabled=bool(item.get("enabled", True)), depends_on=item.get("depends_on"),
                    arguments=item.get("arguments"), proposed_by=item.get("proposed_by"), disabled_reason=item.get("disabled_reason"))
    proven = len(checks) > 1
    if not proven:
        case["checks_drafted"] = True
    return case, proven


def cmd_add_cases(args):
    existing = {c["case_id"] for c in load_cases(args.dir)}
    made, drafted = [], []
    for item in proposals_in(args.source):
        case, proven = proposed_case(item, existing)
        write_yaml(os.path.join(args.dir, "cases", case["case_id"] + ".yaml"), case)
        made.append(case["case_id"])
        if not proven:
            drafted.append(case["case_id"])
    print("Wrote %d proposed case files: %s" % (len(made), ", ".join(made) or "none"))
    if drafted:
        print("%d have only a drafted check (an answer was saved): %s. Add a check that proves the outcome, then remove `checks_drafted`."
              % (len(drafted), ", ".join(drafted)))
    return 0


def gating_checks(case):
    return [c for c in case.get("checks") or [] if c.get("gating", True) and ("use" in c or "command" in c)]


def print_case_table(cases):
    print("")
    print("| # | case_id | kind | source | on | checks | note |")
    print("|---|---|---|---|---|---|---|")
    for i, c in enumerate(cases, 1):
        note = c.get("disabled_reason") or ""
        if c.get("enabled", True) and not gating_checks(c):
            note = "weak check: no gating code check"
        elif c.get("checks_drafted"):
            note = "checks drafted, confirm them"
        print("| %d | %s | %s | %s | %s | %d | %s |" % (i, c["case_id"], c.get("kind"), c.get("source"), "yes" if c.get("enabled", True) else "off",
                                                 len(c.get("checks") or []), note))
    on = [c for c in cases if c.get("enabled", True)]
    print("\n%d cases, %d on, %d switched off." % (len(cases), len(on), len(cases) - len(on)))


# ----------------------------------------------------------------------------- the plan


def latest_models(catalogue):
    """vendor -> the candidates from an OpenRouter catalogue, best first: newest day, then cheapest, then name."""
    ids = {m.get("id") for m in catalogue}
    out = {}
    for vendor, prefix in SHORTLIST_VENDORS:
        found = []
        for m in catalogue:
            mid = str(m.get("id") or "")
            if not mid.startswith(prefix) or ":" in mid or "tools" not in (m.get("supported_parameters") or []):
                continue
            if SHORTLIST_SKIP.search(mid) or (mid.endswith("-pro") and mid[:-4] in ids):
                continue
            try:
                price = float((m.get("pricing") or {}).get("prompt") or 0)
            except (TypeError, ValueError):
                price = 0.0
            found.append((-(int(m.get("created") or 0) // 86400), price, mid))
        out[vendor] = [{"id": mid, "day": time.strftime("%Y-%m-%d", time.gmtime(-day * 86400)), "per_million_in": round(price * 1e6, 2)}
                       for day, price, mid in sorted(found)]
    return out


def shortlist_models(offline=False):
    """(vendor -> model id, vendor -> other candidates, where the list came from)."""
    cands = {}
    if not offline:
        try:
            req = urllib.request.Request(SHORTLIST_CATALOGUE, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                cands = latest_models(json.loads(r.read().decode("utf-8", "replace")).get("data") or [])
        except Exception:
            cands = {}
    models = {v: (cands[v][0]["id"] if cands.get(v) else SHORTLIST_FALLBACK[v]) for v, _ in SHORTLIST_VENDORS}
    live = [v for v, _ in SHORTLIST_VENDORS if cands.get(v)]
    source = "live" if len(live) == len(SHORTLIST_VENDORS) else ("fallback" if not live else "live for %s, fallback for the rest" % ", ".join(live))
    return models, cands, source


def shortlist_pairs(models, agents=None, vendors=None):
    """Every pair of the shortlist that can run, as (agent, vendor, `agent:model@provider`, in the default selection).

    The default selection varies one thing at a time: opencode on every vendor's model (the model varies, the agent
    does not), and each other agent on its own vendor's model (the agent varies)."""
    home = {"claude-code": "anthropic", "codex": "openai", "antigravity": "google"}
    pairs = []
    for agent in agents or SHORTLIST_AGENTS:
        for vendor, _ in SHORTLIST_VENDORS:
            if (vendors and vendor not in vendors) or vendor not in models:
                continue
            if agent == "antigravity":
                if vendor != "google":
                    continue
                text = "antigravity:%s@google" % ANTIGRAVITY_MODEL
            elif agent == "codex" and vendor == "openai":
                text = "codex:%s@openai" % models[vendor].split("/", 1)[-1]
            else:
                text = "%s:%s@openrouter" % (agent, models[vendor])
            pairs.append((agent, vendor, text, agent == "opencode" or home.get(agent) == vendor))
    return pairs


def cmd_shortlist(args):
    agents = csv(args.agents) if args.agents else None
    vendors = csv(args.vendors) if args.vendors else None
    names = [v for v, _ in SHORTLIST_VENDORS]
    for a in agents or []:
        if a not in SHORTLIST_AGENTS:
            die("%s is not on the shortlist (%s). Add any other pair by hand as agent:model@provider." % (a, ", ".join(SHORTLIST_AGENTS)))
    for v in vendors or []:
        if v not in names:
            die("%s is not a shortlist vendor (%s)." % (v, ", ".join(names)))
    models, cands, source = shortlist_models(args.offline)
    print("Models (%s):\n" % source)
    print("| vendor | newest model | released | $ per million input tokens | next candidates |")
    print("|---|---|---|---|---|")
    for v in names:
        if vendors and v not in vendors:
            continue
        top = (cands.get(v) or [{}])[0]
        print("| %s | %s | %s | %s | %s |" % (v, models[v], top.get("day", "-"), top.get("per_million_in", "-"),
                                          ", ".join(c["id"] for c in (cands.get(v) or [])[1:4]) or "-"))
    pairs = shortlist_pairs(models, agents, vendors)
    print("\n| # | agent | vendor | written as | default |")
    print("|---|---|---|---|---|")
    for i, (agent, vendor, text, default) in enumerate(pairs, 1):
        print("| %d | %s | %s | %s | %s |" % (i, agent, vendor, text, "yes" if default else ""))
    chosen = [t for _a, _v, t, d in pairs if d or args.all]
    print("\n%d pairs on the shortlist, %d in the default selection. antigravity runs Gemini models only, from its own catalogue (%s)."
          % (len(pairs), len([p for p in pairs if p[3]]), ANTIGRAVITY_MODEL))
    print("DEFAULT=%s" % ",".join(t for _a, _v, t, d in pairs if d))
    print("ALL=%s" % ",".join(t for _a, _v, t, _d in pairs))
    if args.all:
        print("CONFIGS=%s" % ",".join(chosen))
    return 0


def shortlist_configs(everything=False):
    models, _cands, _source = shortlist_models()
    return [parse_config(t) for _a, _v, t, d in shortlist_pairs(models) if d or everything]


def parse_config(text):
    """`agent:model[@provider]` -> a configuration."""
    try:
        return sp.parse_config(text)
    except ValueError as e:
        die(str(e))


def split_configs(text):
    try:
        return sp.split_configs(text)
    except ValueError as e:
        die(str(e))


def support(target, cfg):
    """None when the pair can run this system under test, else the skip reason."""
    return sp.support(support_sut(target), cfg)


def support_sut(target):
    return {"type": target["type"], "token_env": target.get("token_env") or target.get("needs_token")}


def sut_block(target):
    if target["type"] == "mcp":
        block = {"type": "mcp", "name": target["name"], "source": target.get("url") or " ".join([target["command"]] + list(target.get("args") or [])),
                 "server_name": target["server_name"], "transport": target["transport"]}
        if target.get("needs_token"):
            block["token_env"] = target["token_env"]
        return block
    if target["type"] == "repo":
        return {"type": "repo", "name": target["name"], "source": target["source"], "git_sha": target.get("git_sha"),
                "install": target.get("install") or ""}
    return {"type": "cli", "name": target["name"], "source": target["source"], "command": target["command"],
            "install": target.get("install") or "", "version_cmd": target.get("version_cmd")}


def ordered_cases(target, cases):
    """Conformance first, then one case per tool or subcommand in the order the target lists them, then scenarios, then the user's."""
    names = [t["name"] for t in target.get("tools") or target.get("subcommands") or []]

    def key(c):
        if c.get("source") == "user":
            return (3, 0, c["case_id"])
        if c.get("kind") == "conformance":
            return (0, 0, c["case_id"])
        if c.get("kind") == "tool_call":
            tool = (c.get("target_tools") or [""])[0]
            return (1, names.index(tool) if tool in names else len(names), c["case_id"])
        return (2, 0, c["case_id"])
    return dependencies_first(sorted(cases, key=key))


def dependencies_first(cases):
    """The same order, except that a case moves to just after the case it depends on when that one comes later.
    A cycle is left as it is: validation reports it."""
    by_id = {c["case_id"]: c for c in cases}
    out, placed, visiting = [], set(), set()

    def place(c):
        if c["case_id"] in placed or c["case_id"] in visiting:
            return
        visiting.add(c["case_id"])
        dep = by_id.get(c.get("depends_on"))
        if dep is not None:
            place(dep)
        visiting.discard(c["case_id"])
        placed.add(c["case_id"])
        out.append(c)

    for c in cases:
        place(c)
    return out


def dependency_problems(cases):
    """A case that would run before the case it depends on (the cell would skip it unrun), and cycles."""
    problems, position = [], {c["case_id"]: i for i, c in enumerate(cases)}
    for c in cases:
        dep = c.get("depends_on")
        if dep in position and position[dep] > position[c["case_id"]]:
            problems.append("case %s: depends_on %s, which runs after it. Put %s first in sweep.yaml's `cases`" % (c["case_id"], dep, dep))
        seen, at = {c["case_id"]}, dep
        while at in position:
            if at in seen:
                problems.append("case %s: its depends_on chain comes back to %s" % (c["case_id"], at))
                break
            seen.add(at)
            at = next((x.get("depends_on") for x in cases if x["case_id"] == at), None)
    return problems


def cmd_init(args):
    target = load_target(args.dir)
    path = os.path.join(args.dir, "sweep.yaml")
    old = read_yaml(path) if os.path.isfile(path) else {}
    if args.configs and args.configs.strip() in ("shortlist", "shortlist:all"):
        configs = shortlist_configs(args.configs.strip() == "shortlist:all")
    else:
        configs = split_configs(args.configs) if args.configs else (old.get("configs") or shortlist_configs())
    attempts = int(args.attempts or old.get("attempts") or 1)
    cells = len([c for c in configs if not support(target, c)]) * attempts
    max_runs = int(args.max_runs or old.get("max_runs") or (cells if cells <= DEFAULT_MAX_RUNS else DEFAULT_MAX_RUNS))
    plan = {
        "system_under_test": sut_block(target),
        "collection": args.collection or old.get("collection") or os.environ.get("JETTY_COLLECTION") or "",
        "configs": configs,
        "cases": [c["case_id"] for c in ordered_cases(target, load_cases(args.dir)) if c.get("enabled", True)],
        "setup_id": "default", "attempts": attempts, "max_runs": max_runs,
        "gate": "every gating check passes in every planned run",
        "parent": old.get("parent") or dict(DEFAULT_PARENT),
    }
    if not plan["collection"]:
        die("Name the Jetty collection with --collection.")
    write_yaml(path, plan)
    print("Wrote %s" % path)
    return 0


def load_sweep(d, variant=None, only_cases=None, only_configs=None, max_runs=None):
    """The resolved plan: sweep.yaml joined with target.json and the case files."""
    path = os.path.join(d, "sweep.yaml")
    if not os.path.isfile(path):
        die("No %s. Run `sweep.py init %s` first." % (path, d))
    sweep = read_yaml(path)
    target = load_target(d)
    # A variant (for example the smoke sweep) remembers its own selection of cases and configurations.
    vpath = os.path.join(d, variant, "variant.json") if variant else None
    if vpath and os.path.isfile(vpath) and not (only_cases or only_configs or max_runs is not None):
        saved = json.load(open(vpath, encoding="utf-8"))
        only_cases, only_configs, max_runs = saved.get("cases"), saved.get("configs"), saved.get("max_runs")
    all_cases = {c["case_id"]: c for c in load_cases(d)}
    wanted = only_cases or sweep.get("cases") or []
    missing = [c for c in wanted if c not in all_cases]
    if missing:
        die("sweep.yaml names cases with no file: %s" % ", ".join(missing))
    cases = [all_cases[c] for c in wanted if all_cases[c].get("enabled", True)]
    off = [c for c in wanted if not all_cases[c].get("enabled", True)]
    configs = [dict(c) for c in sweep.get("configs") or []]
    if only_configs:
        unknown = [c for c in only_configs if c not in [x["config_id"] for x in configs]]
        if unknown:
            die("Unknown configurations: %s" % ", ".join(unknown))
        configs = [c for c in configs if c["config_id"] in only_configs]
    for cfg in configs:
        cfg["skip_reason"] = support(target, cfg)
    name = sweep["system_under_test"]["name"]
    suffix = ("-" + slug(variant)) if variant else ""
    return {"dir": d, "variant": variant, "sweep": sweep, "target": target, "cases": cases, "switched_off": off, "configs": configs,
            "attempts": int(sweep.get("attempts") or 1), "max_runs": int(max_runs if max_runs is not None else (sweep.get("max_runs") or 0)),
            "name": name, "collection": sweep.get("collection"),
            "parent_task": "%s-sweep%s" % (name, suffix), "cell_task": "%s-sweep%s-cell" % (name, suffix),
            "out": os.path.join(d, variant) if variant else d}


def plan_json(ctx):
    sut = dict(ctx["sweep"]["system_under_test"])
    sut["version"] = ctx["target"].get("version") or ctx["target"].get("git_sha")
    return {
        "sut": sut, "collection": ctx["collection"], "cell_task": ctx["cell_task"], "parent_task": ctx["parent_task"],
        "api_base": API_BASE, "setup_id": ctx["sweep"].get("setup_id", "default"), "attempts": ctx["attempts"], "max_runs": ctx["max_runs"],
        "configs": ctx["configs"],
        "cell_checks": sp.CELL_CHECKS,
        "cases": [{"case_id": c["case_id"], "revision": c.get("revision", 1), "name": c.get("name"), "kind": c.get("kind"),
                   "checks": [{"id": k["id"], "name": k.get("name") or k["id"], "gating": bool(k.get("gating", True)), "applies_to": k.get("applies_to")}
                              for k in c.get("checks") or [] if "use" in k or "command" in k]} for c in ctx["cases"]],
        "cell_vars": cell_vars(ctx), "parent_checklist": PARENT_CHECKLIST,
        "poll_interval_sec": 30, "wait_block_sec": 300, "max_wait_min": 100, "retry_errors": 1,
    }


def cmd_plan(args):
    ctx = load_sweep(args.dir, args.variant, csv(args.cases), csv(args.configs), args.max_runs)
    plan = plan_json(ctx)
    cells = sp.build_cells(plan)
    running = [c for c in cells if c["state"] == "planned"]
    skipped = [c for c in cells if c["state"] == "skipped"]
    n = len(ctx["cases"])
    print("Sweep plan for %s (%s)" % (ctx["name"], ctx["target"]["type"]))
    print("  Collection: %s   Tasks: %s, %s" % (ctx["collection"], ctx["parent_task"], ctx["cell_task"]))
    print("  Cases: %d%s" % (n, " (%d more are switched off: %s)" % (len(ctx["switched_off"]), ", ".join(ctx["switched_off"])) if ctx["switched_off"] else ""))
    for c in ctx["cases"]:
        weak = "" if gating_checks(c) else "  [weak check: not counted toward the gate]"
        print("    - %s (rev %s, %d checks)%s" % (c["case_id"], c.get("revision", 1), len(c.get("checks") or []), weak))
    print("  Configurations: %d" % len(ctx["configs"]))
    for cfg in ctx["configs"]:
        why = sp.why_unsupported(support_sut(ctx["target"]), cfg) if cfg["skip_reason"] else None
        print("    - %s: %s / %s via %s%s" % (cfg["config_id"], cfg["agent"], cfg["model"], cfg["model_provider"],
                                         "  [skipped: %s%s]" % (cfg["skip_reason"], ": " + why if why else "") if cfg["skip_reason"] else ""))
    print("  Attempts per cell: %d   Run cap: %d cell runs" % (ctx["attempts"], ctx["max_runs"]))
    parent = ctx["sweep"].get("parent") or DEFAULT_PARENT
    if any(c["model_provider"] == "cloudflare" for c in ctx["configs"]) or parent.get("model_provider") == "cloudflare":
        print("  Cloudflare AI Gateway: the collection needs its gateway account id, gateway id and token (Settings, Bring Your Own Key). "
              "This is not checked here; without them those cells end with no verdict.")
    if parent.get("model_provider") != "cloudflare" and ctx["configs"] and all(c["model_provider"] == "cloudflare" for c in ctx["configs"]):
        print("  Note: the orchestrator itself runs %s / %s via %s, not through the gateway. Set `parent:` in sweep.yaml to change that."
              % (parent["agent"], parent["model"], parent["model_provider"]))
    print("  Planned runs: %d (case x configuration x attempt), carried by %d cell runs" % (n * len(running), len(running)))
    print("  Skipped runs: %d%s" % (n * len(skipped), " (%s)" % ", ".join(sorted({"%s: %s" % (c["config_id"], c["skip_reason"]) for c in skipped})) if skipped else ""))
    print("  Sandboxes: %d (one per cell run, plus one for the orchestrator)" % (len(running) + 1))
    print("  Gate: %s" % ctx["sweep"].get("gate"))
    print("  " + ISOLATION)
    print("Nothing was launched.")
    return 0


def csv(text):
    return [t.strip() for t in text.split(",") if t.strip()] if text else None


# ----------------------------------------------------------------------------- compile


def cell_vars(ctx):
    return {"prompt": "Execute the runbook.", "results_dir": "/app/results", "sweep_id": "", "config_id": "", "attempt": "1",
            "parent_run_id": "", "agent": (ctx["configs"][0]["agent"] if ctx["configs"] else "claude-code")}


CELL_PY = r'''import json, os, re, subprocess, sys, time, urllib.request

R = os.environ.get("RESULTS_DIR") or "{{results_dir}}"
M = os.path.join(R, "cell_manifest.json")
CASES = __CASES__
SUT = __SUT__
AGENT = "{{agent}}"
VERSION_CMD = __VERSION_CMDS__


def sh(cmd, timeout=30):
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return (out.stdout or out.stderr or "").strip()
    except Exception as e:
        return ""


def version_in(text):
    m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-+.][0-9A-Za-z.]+)?", text or "")
    return m.group(0) if m else None


def sut_version():
    if SUT["type"] == "mcp" and SUT.get("url"):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "User-Agent": "sweep-extension/0.1"}
        token = os.environ.get(SUT.get("token_env") or "", "")
        if token:
            headers["Authorization"] = "Bearer " + token
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26",
                           "capabilities": {}, "clientInfo": {"name": "sweep-cell", "version": "0.1"}}}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(SUT["url"], data=body, headers=headers), timeout=30) as r:
                text = r.read().decode("utf-8", "replace")
            m = re.search(r'"serverInfo"\s*:\s*(\{[^}]*\})', text)
            return json.loads(m.group(1)).get("version") if m else None
        except Exception as e:
            return None
    if SUT["type"] == "cli" and SUT.get("version_cmd"):
        return version_in(sh(SUT["version_cmd"]))
    if SUT["type"] == "repo":
        return sh("git -C /app/sut rev-parse HEAD") or None
    return None


def load():
    with open(M) as f:
        return json.load(f)


def save(doc):
    with open(M + ".tmp", "w") as f:
        json.dump(doc, f, indent=2)
    os.replace(M + ".tmp", M)


def init():
    os.makedirs(os.path.join(R, "cases"), exist_ok=True)
    for cid, _rev in CASES:
        os.makedirs(os.path.join(R, "cases", cid), exist_ok=True)
    doc = {"sweep_id": "{{sweep_id}}", "config_id": "{{config_id}}", "attempt": int("{{attempt}}" or 1),
           "parent_run_id": "{{parent_run_id}}", "setup_id": "default", "agent": AGENT,
           "agent_version": version_in(sh(VERSION_CMD.get(AGENT, AGENT + " --version"))),
           "sut": {"type": SUT["type"], "name": SUT["name"]}, "sut_version": sut_version(),
           "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cases": []}
    save(doc)
    print("manifest: agent %s %s, %s version %s, %d cases planned" % (AGENT, doc["agent_version"], SUT["name"], doc["sut_version"], len(CASES)))


def mark(cid, state, reason=None):
    revs = dict(CASES)
    if cid not in revs or state not in ("ran", "skipped") or (state == "skipped" and not reason):
        sys.exit("usage: cell.py mark <planned case_id> ran | skipped <reason>")
    doc = load()
    doc["cases"] = [c for c in doc["cases"] if c["case_id"] != cid]
    doc["cases"].append({"case_id": cid, "revision": revs[cid], "state": state, "skip_reason": reason,
                         "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    save(doc)
    left = [c for c, _r in CASES if c not in [x["case_id"] for x in doc["cases"]]]
    print("recorded %s=%s; %d left%s" % (cid, state, len(left), (": next is " + left[0]) if left else ""))


def report():
    doc = load()
    done = [c["case_id"] for c in doc["cases"]]
    missing = [c for c, _r in CASES if c not in done]
    doc["ended"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save(doc)
    ok = not missing
    msg = "%d of %d cases recorded" % (len(done), len(CASES)) + ("; missing %s" % ", ".join(missing) if missing else "")
    checks = [{"kind": "step", "id": "setup", "name": "Setup", "status": "pass", "message": "agent %s, SUT %s" % (doc["agent_version"], doc["sut_version"])},
              {"kind": "step", "id": "cases", "name": "Run the cases", "status": "pass" if ok else "fail", "message": msg},
              {"kind": "checklist", "id": "__CHECKLIST_ID__", "name": "__CHECKLIST_NAME__", "status": "pass" if ok else "fail", "message": msg}]
    out = {"version": 2, "run_date": doc["ended"], "parameters": {"sweep_id": doc["sweep_id"], "config_id": doc["config_id"], "attempt": doc["attempt"]},
           "verdict": "unknown", "overall_passed": ok, "iterations": 1, "checks": checks,
           "stages": [{"name": c["id"], "passed": c["status"] == "pass", "message": c["message"]} for c in checks if c["kind"] == "step"],
           "results": {"ran": len([c for c in doc["cases"] if c["state"] == "ran"]), "skipped": len([c for c in doc["cases"] if c["state"] == "skipped"])}}
    with open(os.path.join(R, "validation_report.json"), "w") as f:
        json.dump(out, f, indent=2)
    print("wrote validation_report.json: " + msg)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "init":
        init()
    elif cmd == "mark" and len(sys.argv) >= 4:
        mark(sys.argv[2], sys.argv[3], " ".join(sys.argv[4:]) or None)
    elif cmd == "report":
        report()
    else:
        sys.exit("usage: cell.py init | mark <case_id> ran|skipped [reason] | report")
'''

MANIFEST_CHECK = r'''python3 - "{{results_dir}}/cell_manifest.json" "{{sweep_id}}" "{{config_id}}" "{{attempt}}" <<'PY'
import json, sys
want = __CASE_IDS__
doc = json.load(open(sys.argv[1]))
bad = []
if doc.get("sweep_id") != sys.argv[2] or doc.get("config_id") != sys.argv[3] or str(doc.get("attempt")) != str(sys.argv[4] or 1):
    bad.append("identity does not match this run")
got = dict((c.get("case_id"), c) for c in doc.get("cases") or [])
missing = [c for c in want if c not in got]
if missing:
    bad.append("no entry for: " + ", ".join(missing))
for cid, c in got.items():
    if c.get("state") not in ("ran", "skipped") or (c.get("state") == "skipped" and not c.get("skip_reason")):
        bad.append("%s has no valid state" % cid)
print("; ".join(bad) if bad else "manifest names all %d planned cases" % len(want))
sys.exit(1 if bad else 0)
PY'''


def yaml_block(value):
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=1000).rstrip()


def check_secrets(cases):
    names = []
    for c in cases:
        for k in c.get("checks") or []:
            for s in k.get("secrets") or []:
                if s not in names:
                    names.append(s)
    return names


def cell_frontmatter(ctx):
    sut = ctx["sweep"]["system_under_test"]
    first = next((c for c in ctx["configs"] if not c["skip_reason"]), ctx["configs"][0])
    fm = {"version": "0.1.0", "evaluation": "programmatic", "strict_evaluation": True, "agent": first["agent"], "model": first["model"],
          "model_provider": first["model_provider"], "snapshot": first.get("snapshot") or "python312-uv",
          "primary_outputs": ["cell_manifest.json", "summary.md"]}
    secrets = {}
    for name in check_secrets(ctx["cases"]):
        secrets[name] = {"env": name, "description": "Used by a case check to read a side effect back", "required": True,
                         "expose_to_agent": False, "expose_to_checks": True}
    if sut["type"] == "mcp":
        definition = ({"type": "http", "url": sut["source"]} if sut.get("transport") == "http"
                      else {"command": ctx["target"]["command"], "args": ctx["target"].get("args") or []})
        if sut.get("token_env"):
            definition["secret"] = sut["token_env"]
            # Exposed to the agent's shell as well: Step 1 reads the server version with it.
            secrets[sut["token_env"]] = {"env": sut["token_env"], "description": "Bearer token for the %s MCP server" % sut["server_name"],
                                         "required": True, "expose_to_agent": True, "expose_to_checks": True}
        fm["mcp_servers"] = {sut["server_name"]: definition}
    fm["secrets"] = secrets
    fm["code_checks"] = {"timeout_sec": 120}
    return fm


def render_check(case_id, chk):
    head = "### %s.%s — %s" % (case_id, chk["id"], chk.get("name") or chk["id"])
    if "use" in chk:
        spec = {"use": chk["use"]}
        for key in BUILTIN_KEYS.get(chk["use"], ()):
            spec[key] = chk.get(key)
        return "%s\n\n```yaml\n%s\n```\n" % (head, yaml_block(spec))
    return "%s\n\n```bash\n%s\n```\n" % (head, str(chk["command"]).rstrip())


def install_block(sut):
    if sut["type"] == "repo":
        lines = ["git clone --quiet %s /app/sut" % sut["source"]]
        if sut.get("git_sha"):
            lines.append("git -C /app/sut checkout --quiet %s" % sut["git_sha"])
        if sut.get("install"):
            lines.append("(cd /app/sut && %s)" % sut["install"])
        return "\n".join(lines) + "\n"
    if sut["type"] == "cli":
        return (sut["install"] + "\n" if sut.get("install") else "") + ("%s\n" % sut["version_cmd"] if sut.get("version_cmd") else "")
    return ""


def compile_cell(ctx):
    sut = ctx["sweep"]["system_under_test"]
    cases = ctx["cases"]
    helper_sut = {"type": sut["type"], "name": sut["name"]}
    if sut["type"] == "mcp" and sut.get("transport") == "http":
        helper_sut["url"] = sut["source"]
        helper_sut["token_env"] = sut.get("token_env") or ""
    if sut["type"] == "cli":
        helper_sut["version_cmd"] = sut.get("version_cmd") or ""
    helper = (CELL_PY.replace("__CASES__", json.dumps([[c["case_id"], c.get("revision", 1)] for c in cases]))
              .replace("__SUT__", json.dumps(helper_sut)).replace("__VERSION_CMDS__", json.dumps(AGENT_VERSION_CMD))
              .replace("__CHECKLIST_ID__", sp.slug(CELL_CHECKLIST[0])).replace("__CHECKLIST_NAME__", CELL_CHECKLIST[0]))
    what = {"mcp": "the `%s` MCP server, which is already connected to you" % sut.get("server_name"),
            "cli": "the `%s` command-line tool, installed in Step 1" % sut.get("command"),
            "repo": "the repository cloned to `/app/sut` in Step 1"}[sut["type"]]
    p = []
    p.append("---\n%s\n---\n" % yaml_block(cell_frontmatter(ctx)))
    p.append("# %s sweep cell — Agent Runbook\n" % sut["name"])
    p.append("## Objective\n")
    p.append("You are one cell of a compatibility sweep. The system under test is %s. Carry out the %d test cases below, in order, once each, "
             "and save what each one asks for. Your saved files are checked by Jetty after you exit: you run none of the checks yourself, and "
             "you never retry a case to make a check pass. A case that goes wrong is a result, not a problem to fix.\n" % (what, len(cases)))
    p.append("---\n\n## REQUIRED OUTPUT FILES (MANDATORY)\n")
    p.append("**You MUST write all of the following files to `{{results_dir}}`.\nThe task is NOT complete until every file exists and is non-empty. No exceptions.**\n")
    p.append("| File | Description |\n|------|-------------|\n"
             "| `{{results_dir}}/cell_manifest.json` | Written by `cell.py`: this run's identity, versions, and one entry per case |\n"
             "| `{{results_dir}}/cases/<case_id>/...` | The files each case asks you to save |\n"
             "| `{{results_dir}}/summary.md` | Five lines at most: what happened, in your own words |\n"
             "| `{{results_dir}}/validation_report.json` | Written last by `cell.py report` |\n")
    p.append("---\n\n## Parameters\n")
    p.append("| Parameter | Template Variable | Default | Description |\n|-----------|------------------|---------|-------------|\n"
             "| Results directory | `{{results_dir}}` | `/app/results` | Output directory |\n"
             "| Sweep id | `{{sweep_id}}` | set by the sweep | The sweep this cell belongs to |\n"
             "| Configuration | `{{config_id}}` | set by the sweep | The agent and model pair of this cell |\n"
             "| Attempt | `{{attempt}}` | `1` | Attempt number of this cell |\n"
             "| Parent run | `{{parent_run_id}}` | set by the sweep | Run id of the orchestrator |\n"
             "| Agent | `{{agent}}` | set by the sweep | The agent runtime you are, used to read your own version |\n")
    p.append("---\n\n## Step 1: Setup\n")
    p.append("Run this block exactly as written. It %swrites the helper `/app/work/cell.py` and creates the manifest.\n"
             % ("installs the system under test, " if sut["type"] != "mcp" else ""))
    p.append("```bash\nset -e\nmkdir -p {{results_dir}} /app/work\n%scat > /app/work/cell.py <<'CELL_PY'\n%sCELL_PY\npython3 /app/work/cell.py init\n```\n"
             % (install_block(sut), helper))
    p.append("---\n\n## Step 2: Run the Cases\n")
    p.append("Rules for every case:\n\n"
             "- One attempt. Do what the case says, save the files it names, then record it and move on.\n"
             "- A case you attempted is `ran`, whether it went well or not. Save what actually happened, including errors.\n"
             "- Never edit a saved file to make it look better, and never run or simulate the checks.\n"
             "- **Write files with your file-writing tool.** Never put a tool result, a command's output or any other large text into a "
             "shell command (`echo`, `printf`, a heredoc, `python -c`, a variable): a command argument over about 128 KB fails with "
             "`Argument list too long`. A command's own output goes to a file by redirection (`> file 2>&1`).\n"
             "- **Cap what you save.** When a case asks for a result verbatim and it is longer than %d characters, save its first %d "
             "characters and add `\"truncated\": true` and `\"result_chars\": <the full length>`. Do not page through or re-fetch a large result.\n"
             "- **Save only what you received.** If your client gave you an error or a cut-off result, record exactly that. Never fill in, "
             "reconstruct or invent a result.\n"
             "- After each case run `python3 /app/work/cell.py mark <case_id> ran`.\n"
             "- Use `skipped` only when a case says so: `python3 /app/work/cell.py mark <case_id> skipped dependency_failed`.\n"
             % (RESULT_LIMIT, RESULT_LIMIT))
    for i, c in enumerate(cases, 1):
        p.append("### Case %d of %d: `%s` (revision %s) — %s\n" % (i, len(cases), c["case_id"], c.get("revision", 1), c.get("name") or c["case_id"]))
        p.append(str(c["instruction"]).strip() + "\n")
        if c.get("arguments"):
            p.append("Use exactly these arguments: `%s`.\n" % json.dumps(c["arguments"], sort_keys=True))
        if c.get("depends_on"):
            p.append("This case depends on `%s`. If that case did not succeed, do not attempt this one: run "
                     "`python3 /app/work/cell.py mark %s skipped dependency_failed`.\n" % (c["depends_on"], c["case_id"]))
        p.append("Then: `python3 /app/work/cell.py mark %s ran`\n" % c["case_id"])
    p.append("---\n\n## Step 3: Write summary.md\n")
    p.append("Write `{{results_dir}}/summary.md`: at most five lines. Say which cases went as expected and which did not, and name anything "
             "about the system under test that got in your way. Do not grade yourself.\n")
    p.append("---\n\n## Step 4: Code Checks\n")
    p.append("One `### <id> — <name>` heading per check, followed by exactly one fenced block. **Jetty runs every check below itself after you "
             "finish, in this sandbox. You do not run them and you write no report entries for them.** An id of the form `<case_id>.<check_id>` "
             "belongs to that case; the others are about the cell as a whole.\n")
    p.append("### outputs-exist — Every required output file exists and is non-empty\n\n```bash\n"
             "test -s {{results_dir}}/cell_manifest.json && test -s {{results_dir}}/summary.md\n```\n")
    p.append("### manifest-complete — The cell manifest parses and names every planned case\n\n```bash\n%s\n```\n"
             % MANIFEST_CHECK.replace("__CASE_IDS__", json.dumps([c["case_id"] for c in cases])))
    for c in cases:
        for chk in c.get("checks") or []:
            if "use" in chk or "command" in chk:
                p.append(render_check(c["case_id"], chk))
    p.append("---\n\n## Step 5: Checklist\n")
    p.append("`cell.py report` records this item from the manifest. **A failed item fails the run's verdict.**\n")
    p.append("".join("- [ ] %s\n" % item for item in CELL_CHECKLIST))
    p.append("---\n\n## Step 6: Write Validation Report\n")
    p.append("```bash\npython3 /app/work/cell.py report\n```\n")
    p.append("Run it **last**. It writes `{{results_dir}}/validation_report.json` in the evals v2 shape (`\"version\": 2`, a `checks` array "
             "with your step and checklist entries). Jetty then runs the Code Checks, appends their entries and computes the verdict. "
             "Stop after this command. **Do NOT go back to a case after the report is written.**\n")
    return "\n".join(p)


def parent_frontmatter(ctx):
    par = ctx["sweep"].get("parent") or DEFAULT_PARENT
    return {"version": "0.1.0", "evaluation": "programmatic", "strict_evaluation": True, "agent": par["agent"], "model": par["model"],
            "model_provider": par["model_provider"], "snapshot": "python312-uv", "primary_outputs": ["report.html", "sweep_report.json", "grid.md", "summary.md"],
            "secrets": {"JETTY_API_TOKEN": {"env": "JETTY_API_TOKEN", "required": True,
                                            "description": "Jetty API key for this collection. Used to start and read the cell runs"}},
            "code_checks": {"timeout_sec": 120}}


def parent_vars(ctx, script_path=""):
    """The parent task's template variables. `configs`, `attempts` and `max_runs` are what a run may change:
    they default to what was compiled and show in the run form."""
    return {"prompt": "Execute the runbook.", "results_dir": "/app/results", "sweep_id": "",
            "configs": ",".join(sp.config_text(c) for c in ctx["configs"]), "attempts": str(ctx["attempts"]), "max_runs": str(ctx["max_runs"]),
            "collection": ctx["collection"], "cell_task": ctx["cell_task"], "api_base": API_BASE,
            "parent_script_path": script_path, "wait_block_sec": "300"}


PLAN_HEREDOC = "SWEEP_PLAN_JSON"


def plan_block(plan):
    """The shell lines that write the compiled plan in the parent's sandbox. The plan travels in the runbook
    itself, so whoever can read the runbook can read the plan; its fingerprint catches a copy that changed it."""
    return ("cat > /app/work/plan.base.json <<'%s'\n%s\n%s\n" % (PLAN_HEREDOC, json.dumps(plan, indent=1), PLAN_HEREDOC),
            sp.plan_sha(plan))


def compile_parent(ctx):
    sut = ctx["sweep"]["system_under_test"]
    defaults = parent_vars(ctx)
    write_plan, fingerprint = plan_block(plan_json(ctx))
    run = "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json SWEEP_ID=\"{{sweep_id}}\" WAIT_BLOCK_SEC={{wait_block_sec}} python3 sweep_parent.py"
    p = []
    p.append("---\n%s\n---\n" % yaml_block(parent_frontmatter(ctx)))
    p.append("# %s sweep — Agent Runbook\n" % sut["name"])
    p.append("## Objective\n")
    p.append("Run a compatibility sweep of `%s` across agent and model configurations. Each configuration is one cell: a child run of the task "
             "`{{cell_task}}` in collection `{{collection}}` that carries out the whole test suite. You are the orchestrator. You run no test "
             "case and you judge nothing. The script `sweep_parent.py` starts the cells, waits for them, and builds the report from the "
             "checks Jetty ran on each cell. Your job is to run it step by step, react to what it prints, and write `summary.md`.\n" % sut["name"])
    p.append("---\n\n## REQUIRED OUTPUT FILES (MANDATORY)\n")
    p.append("**You MUST write all of the following files to `{{results_dir}}`.\nThe task is NOT complete until every file exists and is non-empty. No exceptions.**\n")
    p.append("| File | Description |\n|------|-------------|\n"
             "| `{{results_dir}}/report.html` | The report to read: a table with one row per test case and one column per configuration |\n"
             "| `{{results_dir}}/sweep_report.json` | The same data: every code check of a cell is a test case, a row whose cell values are its results per configuration |\n"
             "| `{{results_dir}}/sweep_report_schema.json` | The JSON Schema that `sweep_report.json` follows |\n"
             "| `{{results_dir}}/grid.md` | The same table as markdown, then the cell runs |\n"
             "| `{{results_dir}}/plan.json` | The plan this run used: the compiled plan with this run's configurations, attempts and run cap |\n"
             "| `{{results_dir}}/summary.md` | Half a page written by you from `sweep_parent.py digest` |\n"
             "| `{{results_dir}}/checklist.json` | Your Checklist results (Step 6) |\n"
             "| `{{results_dir}}/validation_report.json` | Evaluation report v2, written last by `sweep_parent.py report` |\n")
    p.append("`sweep_parent.py` writes every file except `summary.md` and `checklist.json`. Never write or edit the others by hand.\n")
    p.append("---\n\n## Parameters\n")
    p.append("| Parameter | Template Variable | Default | Description |\n|-----------|------------------|---------|-------------|\n"
             "| Results directory | `{{results_dir}}` | `/app/results` | Output directory |\n"
             "| Sweep id | `{{sweep_id}}` | minted when empty | Identifies this sweep; a restart with the same id starts nothing twice |\n"
             "| Collection | `{{collection}}` | `%s` | Jetty collection of the cell task |\n"
             "| Cell task | `{{cell_task}}` | `%s` | The task every cell runs |\n"
             "| Jetty API | `{{api_base}}` | `%s` | Jetty API base URL |\n"
             "| Script path | `{{parent_script_path}}` | set at registration | Jetty storage path of `sweep_parent.py` |\n"
             "| Wait block | `{{wait_block_sec}}` | `300` | Seconds one `wait` call blocks before it exits 3 |\n"
             "| Configurations | `{{configs}}` | `%s` | The agent and model pairs this run covers, comma-separated, each `agent:model@provider`. Change it to run fewer pairs or other ones |\n"
             "| Attempts | `{{attempts}}` | `%s` | How many times each pair runs the suite |\n"
             "| Run cap | `{{max_runs}}` | `%s` | The most cell runs this run starts; the rest are recorded as skipped. `0` is no cap |\n"
             % (ctx["collection"], ctx["cell_task"], API_BASE, defaults["configs"], defaults["attempts"], defaults["max_runs"]))
    p.append("The last three are this run's choices. Everything else about the sweep (the test cases and their checks) is in the plan "
             "in Step 1 and in the cell task's runbook, and changes only by compiling and registering again.\n")
    p.append("---\n\n## Step 1: Setup\n")
    p.append("```bash\nmkdir -p {{results_dir}} /app/work\ncd /app/work\n"
             "test -n \"$JETTY_API_TOKEN\" || { echo \"ABORT: JETTY_API_TOKEN is not set\"; exit 1; }\n"
             "enc=\"$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=\"\"))' \"{{parent_script_path}}\")\"\n"
             "curl -sSf -A \"sweep-extension/0.1\" -H \"Authorization: Bearer $JETTY_API_TOKEN\" \"{{api_base}}/api/v1/file/$enc\" -o sweep_parent.py \\\n"
             "  || { echo \"ABORT: could not download sweep_parent.py from {{parent_script_path}}\"; exit 1; }\n"
             "python3 -m py_compile sweep_parent.py && echo \"orchestrator ok\"\n```\n")
    p.append("Then write the compiled plan and let the script apply this run's choices. Run this block exactly as written: "
             "the plan is data, so copy it character for character.\n")
    p.append("```bash\n%s"
             "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json SWEEP_PLAN_BASE=/app/work/plan.base.json SWEEP_PLAN_SHA=%s \\\n"
             "  SWEEP_CONFIGS=\"{{configs}}\" SWEEP_ATTEMPTS=\"{{attempts}}\" SWEEP_MAX_RUNS=\"{{max_runs}}\" python3 sweep_parent.py plan\n```\n"
             % (write_plan, fingerprint))
    p.append("It prints `PLAN OK` with the pairs that will run, and one `OVERRIDE` line for each choice that differs from the compiled plan. "
             "`ABORT` means the plan was copied wrong or a choice cannot be read (it says which): fix the copy and run the block again, "
             "but never change `{{configs}}`, `{{attempts}}` or `{{max_runs}}` yourself. If it still aborts, stop and report the line it printed. "
             "The plan this run uses is saved as `{{results_dir}}/plan.json`.\n")
    p.append("---\n\n## Step 2: Start the Cells\n")
    p.append("```bash\n%s launch\n```\n" % run)
    p.append("It starts one cell run per configuration and attempt, up to the run cap. Cells past the cap and configurations the plan marks "
             "unsupported are recorded as skipped. Running it again starts nothing twice. Never start, cancel or restart a cell run yourself.\n")
    p.append("---\n\n## Step 3: Wait\n")
    p.append("```bash\n%s wait\n```\n" % run)
    p.append("Run it in the foreground with a command timeout longer than `{{wait_block_sec}}` seconds.\n\n"
             "- Exit code 3 (`STILL_RUNNING`): run the same command again. Repeat until it prints `ALL_DONE`. A cell takes roughly 5 to 30 minutes.\n"
             "- `RETRY`: a cell ended without a verdict (an outage, not a failed check) and was started once more. That is normal.\n"
             "- `ERROR`: a cell ended without a verdict twice. It is reported as an error, apart from failures. Do not try to fix it.\n"
             "- Exit code 4 (`LAUNCH_INCOMPLETE`): some cells were never started. Run the Step 2 command again, then this one.\n")
    p.append("---\n\n## Step 4: Aggregate\n")
    p.append("```bash\n%s aggregate\n```\n" % run)
    p.append("It reads each cell's run record, manifest and check entries and writes `sweep_report.json`, `sweep_report_schema.json`, `grid.md` "
             "and `report.html`. Every code check Jetty ran on a cell becomes one test case: a row of the table, with one cell value per "
             "configuration. A failing check is a result and an outage is `no verdict`: the two are never mixed. Exit code 3 means cells are "
             "still open: go back to Step 3. Exit code 5 (`COLLECT_FAILED`) means a finished cell's results could not be read from Jetty "
             "and no report was written: run the same command again, up to three times, and if it still fails stop and report the line it printed.\n")
    p.append("---\n\n## Step 5: Write summary.md\n")
    p.append("```bash\n%s digest\n```\n" % run)
    p.append("Write `{{results_dir}}/summary.md` from the digest output only, copying numbers as printed: the sweep id, the gate line, one line "
             "per test case that failed (test case, configuration, the message), the cells with no verdict, and what was skipped and why. "
             "Half a page at most. Do not explain failures you did not observe.\n")
    p.append("---\n\n## Step 6: Checklist\n")
    p.append("Record each item in `{{results_dir}}/checklist.json` as `{\"<id>\": {\"status\": \"pass|fail\", \"message\": \"<one line>\"}}`, where the id is "
             "the item text lower-cased with every run of non-alphanumeric characters replaced by `-` and the ends trimmed. **A failed item fails the run's verdict.**\n")
    p.append("".join("- [ ] %s\n" % item for item in PARENT_CHECKLIST))
    p.append("---\n\n## Step 7: Code Checks\n")
    p.append("One `### <id> — <name>` heading per check, followed by exactly one fenced block. **Jetty runs every check below itself after you "
             "finish, in this sandbox: you do not run them.** They read `/app/work`, so leave it in place. The `gate` check fails when the "
             "sweep's gate fails: this run's verdict is the sweep's gate, so a failing verdict here can be the correct result.\n")
    checks = [("outputs-exist", "Every required output file exists and is non-empty",
               "for f in plan.json report.html sweep_report.json sweep_report_schema.json grid.md summary.md; do test -s {{results_dir}}/$f || { echo \"missing $f\"; exit 1; }; done"),
              ("report-valid", "sweep_report.json follows its schema and no row mixes state and verdict", "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json python3 sweep_parent.py check report-valid"),
              ("rows-complete", "One table row for every code check of the cell runbook, with a value for every configuration and attempt", "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json python3 sweep_parent.py check rows-complete"),
              ("html-report", "report.html lists every test case", "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json python3 sweep_parent.py check html-report"),
              ("gate", "Every gating check passes in every planned run", "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json python3 sweep_parent.py check gate"),
              ("no-secret-leak", "The Jetty API token appears in no output file", "cd /app/work && RESULTS_DIR={{results_dir}} SWEEP_PLAN=/app/work/plan.json python3 sweep_parent.py check no-secret-leak")]
    for cid, name, command in checks:
        p.append("### %s — %s\n\n```bash\n%s\n```\n" % (cid, name, command))
    p.append("---\n\n## Step 8: Write Validation Report\n")
    p.append("```bash\n%s report\n```\n" % run)
    p.append("Run it **last**, after `summary.md` and `checklist.json` exist. It writes `{{results_dir}}/validation_report.json` in the evals v2 "
             "shape. If it prints a WARNING about the checklist, fix `checklist.json` and run it again. **Do NOT finish before the report is written.**\n")
    return "\n".join(p)


def cmd_compile(args):
    ctx = load_sweep(args.dir, args.variant, csv(args.cases), csv(args.configs), args.max_runs)
    if not ctx["cases"]:
        die("No enabled case to compile.")
    out = ctx["out"]
    write_text(os.path.join(out, "RUNBOOK.cell.md"), compile_cell(ctx))
    write_text(os.path.join(out, "RUNBOOK.parent.md"), compile_parent(ctx))
    write_text(os.path.join(out, "plan.json"), json.dumps(plan_json(ctx), indent=2) + "\n")
    if ctx["variant"]:
        write_text(os.path.join(out, "variant.json"), json.dumps({"cases": [c["case_id"] for c in ctx["cases"]],
                   "configs": [c["config_id"] for c in ctx["configs"]], "max_runs": ctx["max_runs"]}, indent=2) + "\n")
    print("Wrote %s/RUNBOOK.cell.md, RUNBOOK.parent.md, plan.json (%d cases, %d configurations)" % (out, len(ctx["cases"]), len(ctx["configs"])))
    return validate(ctx)


# ----------------------------------------------------------------------------- validation


HEADING_RE = re.compile(r"^###\s+(?P<id>[A-Za-z0-9][A-Za-z0-9._-]*)\s+[—–-]\s+(?P<name>.+?)\s*$")
REQUIRED_SECTIONS = ("Objective", "REQUIRED OUTPUT FILES", "Parameters", "Code Checks", "Checklist", "Write Validation Report")


def split_frontmatter(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return None, text
    try:
        return yaml.safe_load(m.group(1)), text[m.end():]
    except yaml.YAMLError:
        return None, text


def code_checks_in(body):
    """(id, fence language, fence text) for each check under the Code Checks section."""
    lines = body.splitlines()
    start = next((i for i, l in enumerate(lines) if re.match(r"^##\s+(?:Step \d+:\s*)?Code Checks\s*$", l)), None)
    if start is None:
        return []
    checks, i = [], start + 1
    while i < len(lines) and not re.match(r"^##\s", lines[i]):
        m = HEADING_RE.match(lines[i])
        if m:
            j = i + 1
            while j < len(lines) and not lines[j].startswith("```") and not lines[j].startswith("#"):
                j += 1
            lang, block = None, []
            if j < len(lines) and lines[j].startswith("```"):
                lang = lines[j][3:].strip().split(" ")[0]
                k = j + 1
                while k < len(lines) and not lines[k].startswith("```"):
                    block.append(lines[k])
                    k += 1
                i = k
            checks.append((m.group("id"), lang, "\n".join(block)))
        i += 1
    return checks


def validate_runbook(path, declared_vars, problems):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    label = os.path.basename(path)
    fm, body = split_frontmatter(text)
    if not isinstance(fm, dict):
        problems.append("%s: frontmatter does not parse" % label)
        return []
    for key in ("version", "evaluation", "agent", "model", "snapshot"):
        if not fm.get(key):
            problems.append("%s: frontmatter lacks %s" % (label, key))
    if fm.get("evaluation") != "programmatic" or fm.get("strict_evaluation") is not True:
        problems.append("%s: must be evaluation: programmatic with strict_evaluation: true" % label)
    for section in REQUIRED_SECTIONS:
        if not re.search(r"^##\s+(?:Step \d+:\s*)?%s\b" % re.escape(section), body, re.M):
            problems.append("%s: no `## %s` section" % (label, section))
    checks = code_checks_in(body)
    ids = [c[0] for c in checks]
    if "outputs-exist" not in ids:
        problems.append("%s: no outputs-exist check" % label)
    for cid in {i for i in ids if ids.count(i) > 1}:
        problems.append("%s: check id %s is declared twice" % (label, cid))
    for cid, lang, block in checks:
        if lang is None or not block.strip():
            problems.append("%s: check %s has no fenced block" % (label, cid))
        elif lang in ("yaml", "check"):
            try:
                spec = yaml.safe_load(block)
            except yaml.YAMLError:
                spec = None
            if not isinstance(spec, dict) or spec.get("use") not in BUILTIN_KEYS:
                problems.append("%s: check %s names no known built-in" % (label, cid))
            elif any(spec.get(k) in (None, "") for k in BUILTIN_KEYS[spec["use"]]):
                problems.append("%s: check %s (%s) lacks one of %s" % (label, cid, spec["use"], ", ".join(BUILTIN_KEYS[spec["use"]])))
            elif "pattern" in spec:
                try:
                    re.compile(spec["pattern"])
                except re.error as e:
                    problems.append("%s: check %s pattern does not compile: %s" % (label, cid, e))
        elif lang not in ("", "bash", "sh", "shell"):
            problems.append("%s: check %s has an unknown fence language %r" % (label, cid, lang))
    if len(checks) > MAX_CHECKS - 10:
        problems.append("%s: %d code checks; a report holds at most %d entries including steps and checklist" % (label, len(checks), MAX_CHECKS))
    used = set(re.findall(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}", text))
    sandbox = {"results_dir", "checks_dir", "assets_dir"}
    undeclared = sorted(used - set(declared_vars) - sandbox)
    if undeclared:
        problems.append("%s: placeholders with no declared variable: %s" % (label, ", ".join(undeclared)))
    if re.search(r"\{\{\s*secrets\.", text):
        problems.append("%s: uses {{secrets.*}}; read secrets from the environment instead" % label)
    size = len(text.encode("utf-8"))
    if size > MAX_INSTRUCTION_BYTES:
        problems.append("%s: %d bytes, over the %d-byte instruction limit. Remove cases or split the sweep." % (label, size, MAX_INSTRUCTION_BYTES))
    declared_secrets = set((fm.get("secrets") or {}).keys())
    for name, definition in (fm.get("mcp_servers") or {}).items():
        if definition.get("secret") and definition["secret"] not in declared_secrets:
            problems.append("%s: MCP server %s names secret %s, which is not declared" % (label, name, definition["secret"]))
        for block in ("headers", "env"):
            if definition.get(block):
                problems.append("%s: MCP server %s carries %s inline; name a secret instead" % (label, name, block))
    return checks


def validate_cases(ctx, problems):
    seen = set()
    for c in ctx["cases"]:
        cid = c.get("case_id")
        if not cid or not CASE_ID_RE.match(str(cid)):
            problems.append("case %r: case_id must be letters, digits and hyphens (the dot is reserved)" % cid)
            continue
        if cid in seen:
            problems.append("case %s: declared twice" % cid)
        seen.add(cid)
        if c.get("_file") and c["_file"] != cid + ".yaml":
            problems.append("case %s: lives in %s, expected %s.yaml" % (cid, c["_file"], cid))
        for key in ("revision", "name", "kind", "source", "instruction"):
            if c.get(key) in (None, ""):
                problems.append("case %s: lacks %s" % (cid, key))
        if c.get("kind") not in ("tool_call", "scenario", "conformance"):
            problems.append("case %s: kind must be tool_call, scenario or conformance" % cid)
        if c.get("source") not in ("generated", "user"):
            problems.append("case %s: source must be generated or user" % cid)
        if c.get("depends_on") and c["depends_on"] not in [x["case_id"] for x in ctx["cases"]]:
            problems.append("case %s: depends_on %s, which is not an enabled case of this sweep" % (cid, c["depends_on"]))
        ids = set()
        for k in c.get("checks") or []:
            kid = k.get("id")
            if not kid or not CHECK_ID_RE.match(str(kid)) or kid in ids:
                problems.append("case %s: check id %r is missing, malformed or repeated" % (cid, kid))
            ids.add(kid)
            if ("use" in k) == ("command" in k):
                problems.append("case %s: check %s needs exactly one of `use` or `command`" % (cid, kid))
            if "use" in k and k["use"] not in BUILTIN_KEYS:
                problems.append("case %s: check %s uses unknown built-in %r" % (cid, kid, k["use"]))
            for key in ("path", "glob"):
                if k.get(key) and (str(k[key]).startswith("/") or ".." in str(k[key])):
                    problems.append("case %s: check %s %s must be relative to the results directory" % (cid, kid, key))


def validate(ctx):
    problems = []
    validate_cases(ctx, problems)
    problems.extend(dependency_problems(ctx["cases"]))
    sut = ctx["sweep"]["system_under_test"]
    if sut.get("type") == "repo" and not re.match(r"^(https?://|ssh://|git@)", str(sut.get("source") or "")):
        problems.append("sweep.yaml: the repository's source is the local path %s, which a Jetty sandbox cannot clone. "
                        "Give the checkout a remote, push the commit, and run detect on the remote's URL" % sut.get("source"))
    out = ctx["out"]
    cell_checks = validate_runbook(os.path.join(out, "RUNBOOK.cell.md"), cell_vars(ctx).keys(), problems)
    validate_runbook(os.path.join(out, "RUNBOOK.parent.md"), parent_vars(ctx).keys(), problems)
    want = {"%s.%s" % (c["case_id"], k["id"]) for c in ctx["cases"] for k in c.get("checks") or [] if "use" in k or "command" in k}
    got = {c[0] for c in cell_checks}
    for missing in sorted(want - got):
        problems.append("RUNBOOK.cell.md: case check %s was not compiled in" % missing)
    for cfg in ctx["configs"]:
        for key in ("config_id", "agent", "model", "model_provider"):
            if not cfg.get(key):
                problems.append("sweep.yaml: a configuration lacks %s" % key)
    if len({c["config_id"] for c in ctx["configs"]}) != len(ctx["configs"]):
        problems.append("sweep.yaml: two configurations share a config_id")
    try:
        plan_text = open(os.path.join(out, "plan.json"), encoding="utf-8").read()
        json.loads(plan_text)
        # The plan is written into the parent runbook, where `{{` starts a template variable and the heredoc word ends the plan.
        if "{{" in plan_text or PLAN_HEREDOC in plan_text:
            problems.append("plan.json holds `{{` or `%s` (in a case or check name), which cannot be written into the parent runbook" % PLAN_HEREDOC)
    except (OSError, ValueError):
        problems.append("plan.json does not parse")
    if problems:
        print("VALIDATION FAILED (%d):" % len(problems))
        for prob in problems:
            print("  - " + prob)
        return 1
    weak = [c["case_id"] for c in ctx["cases"] if not gating_checks(c)]
    print("VALIDATION OK: sweep.yaml, %d case files, both runbooks (%d code checks in the cell, %d bytes)."
          % (len(ctx["cases"]), len(cell_checks), os.path.getsize(os.path.join(out, "RUNBOOK.cell.md"))))
    if weak:
        print("  Weak checks (no gating code check, not counted toward the gate): %s" % ", ".join(weak))
    return 0


def cmd_validate(args):
    return validate(load_sweep(args.dir, args.variant, csv(args.cases), csv(args.configs), args.max_runs))


# ----------------------------------------------------------------------------- register, run, fetch


def task_body(name, description, runbook, variables, timeout_sec):
    fm, _body = split_frontmatter(runbook)
    init = {"instruction": runbook, "vars": variables, "agent": fm["agent"], "model": fm["model"], "snapshot": fm["snapshot"],
            "file_paths": [], "runbook_evals_version": 2, "strict_evaluation": bool(fm.get("strict_evaluation")),
            "code_checks": {"sources": [], "timeout_sec": int((fm.get("code_checks") or {}).get("timeout_sec") or 120)}}
    if fm.get("model_provider"):
        init["model_provider"] = fm["model_provider"]
    if fm.get("mcp_servers"):
        init["mcp_servers"] = fm["mcp_servers"]
    run = {"activity": "runbook", "cpus": 2, "memory": "4G", "timeout_sec": timeout_sec, "langfuse_tracing": True,
           "instruction_path": "init_params.instruction", "template_variables_path": "init_params.vars",
           "agent_path": "init_params.agent", "model_path": "init_params.model", "model_provider_path": "init_params.model_provider",
           "snapshot_path": "init_params.snapshot", "files_path": "init_params.file_paths",
           "strict_evaluation_path": "init_params.strict_evaluation", "code_checks_path": "init_params.code_checks",
           "mcp_servers_path": "init_params.mcp_servers"}
    return {"name": name, "description": description, "entity_type": "task", "is_private": True, "has_file_uploads": False,
            "is_chat_flow": False, "workflow": {"steps": ["run"], "init_params": init, "step_configs": {"run": run}}}


def put_task(api, collection, body):
    status, resp = api.json("PUT", "/api/v1/tasks/%s/%s" % (collection, body["name"]), body)
    how = "updated"
    if status == 404:
        status, resp = api.json("POST", "/api/v1/tasks/%s" % collection, body)
        how = "created"
    if status not in (200, 201):
        die("Could not register %s (http %s): %s" % (body["name"], status, json.dumps(resp)[:300]))
    status, stored = api.json("GET", "/api/v1/tasks/%s/%s" % (collection, body["name"]))
    ip = ((stored or {}).get("workflow") or {}).get("init_params") or {}
    if ip.get("runbook_evals_version") != 2:
        die("%s was stored without runbook_evals_version 2; Jetty would run no checks." % body["name"])
    print("  %s %s: %s / %s, evals v%s, strict %s, %d-byte runbook" % (how, body["name"], ip.get("agent"), ip.get("model"),
                                                                   ip.get("runbook_evals_version"), ip.get("strict_evaluation"), len(ip.get("instruction") or "")))


def upload(api, path):
    boundary = "----sweep" + uuid.uuid4().hex
    with open(path, "rb") as f:
        content = f.read()
    body = (("--%s\r\nContent-Disposition: form-data; name=\"files\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
             % (boundary, os.path.basename(path))).encode() + content + ("\r\n--%s--\r\n" % boundary).encode())
    req = urllib.request.Request(api.base + "/api/v1/sandbox/upload", data=body, method="POST", headers={
        "Authorization": "Bearer " + api.token, "User-Agent": UA, "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=120, context=sp.SSL_CTX) as r:
            return json.loads(r.read())["file_paths"][0]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        die("Upload of %s failed: %s" % (path, e))


def required_secrets(ctx):
    names = ["JETTY_API_TOKEN"]
    for runbook in ("RUNBOOK.cell.md", "RUNBOOK.parent.md"):
        fm, _ = split_frontmatter(open(os.path.join(ctx["out"], runbook), encoding="utf-8").read())
        for name, spec in (fm.get("secrets") or {}).items():
            env = (spec or {}).get("env") or name
            if env not in names:
                names.append(env)
    return names


def collection_env(api, collection):
    status, body = api.json("GET", "/api/v1/collections/%s/environment" % collection)
    if status != 200 or not isinstance(body, dict):
        die("Could not read the environment of collection %s (http %s)." % (collection, status))
    env = body.get("environment_variables", body)
    return env if isinstance(env, dict) else {}


def cmd_secrets(args):
    ctx = load_sweep(args.dir, args.variant)
    api = jetty_api()
    env = collection_env(api, ctx["collection"])
    names = ["JETTY_API_TOKEN"]
    token_env = ctx["sweep"]["system_under_test"].get("token_env")
    if token_env and token_env not in names:
        names.append(token_env)
    for name in check_secrets(ctx["cases"]):
        if name not in names:
            names.append(name)
    missing = [n for n in names if not env.get(n)]
    print("Collection %s needs: %s" % (ctx["collection"], ", ".join(names)))
    if missing and args.add_jetty_token and "JETTY_API_TOKEN" in missing:
        status, _ = api.json("PATCH", "/api/v1/collections/%s/environment" % ctx["collection"], {"environment_variables": {"JETTY_API_TOKEN": api.token}})
        print("Added JETTY_API_TOKEN to the collection environment (http %s)." % status)
        missing = [n for n in missing if n != "JETTY_API_TOKEN"] if status in (200, 201, 204) else missing
    if missing:
        print("MISSING: %s. Add them as collection environment variables on Jetty, then run this again." % ", ".join(missing))
        return 4
    print("All present.")
    return 0


def cmd_register(args):
    ctx = load_sweep(args.dir, args.variant, csv(args.cases), csv(args.configs), args.max_runs)
    if validate(ctx):
        return 1
    api = jetty_api()
    env = collection_env(api, ctx["collection"])
    missing = [n for n in required_secrets(ctx) if not env.get(n)]
    if missing:
        die("Collection %s lacks these environment variables: %s. Add them (see `sweep.py secrets`), then register again."
            % (ctx["collection"], ", ".join(missing)), 4)
    out = ctx["out"]
    script_path = upload(api, os.path.join(HERE, "sweep_parent.py"))
    print("Uploaded sweep_parent.py (the plan is in the parent runbook)")
    sut = ctx["sweep"]["system_under_test"]
    cell = open(os.path.join(out, "RUNBOOK.cell.md"), encoding="utf-8").read()
    parent = open(os.path.join(out, "RUNBOOK.parent.md"), encoding="utf-8").read()
    put_task(api, ctx["collection"], task_body(ctx["cell_task"], "One cell of the %s sweep: one agent and model pair runs the whole test suite; "
                                               "Jetty runs every case check after the agent exits." % sut["name"], cell, cell_vars(ctx), 3600))
    put_task(api, ctx["collection"], task_body(ctx["parent_task"], "Compatibility sweep of %s: starts one cell per configuration, waits, and "
                                               "builds the grid and the gate." % sut["name"], parent, parent_vars(ctx, script_path), 7200))
    variant = (" --variant %s" % ctx["variant"]) if ctx["variant"] else ""
    print("Registered. Start the sweep with:\n  python3 %s run %s%s" % (os.path.relpath(os.path.abspath(__file__)), args.dir, variant))
    return 0


def run_overrides(ctx, args):
    """What `run` was asked to change for this one run, as the parent task's variables.
    A configuration is named by its config_id in this sweep or written out as agent:model[@provider]."""
    chosen = {}
    if getattr(args, "configs", None):
        by_id = {c["config_id"]: sp.config_text(c) for c in ctx["configs"]}
        parts = [p.strip() for p in re.split(r",(?=\s*[a-z][a-z-]*[:_])", args.configs) if p.strip()]
        chosen["configs"] = ",".join(by_id.get(part, part) for part in parts)
    if getattr(args, "attempts", None):
        chosen["attempts"] = str(args.attempts)
    if getattr(args, "max_runs", None):
        chosen["max_runs"] = str(args.max_runs)
    return chosen


def cmd_run(args):
    ctx = load_sweep(args.dir, args.variant)
    api = jetty_api()
    status, task = api.json("GET", "/api/v1/tasks/%s/%s" % (ctx["collection"], ctx["parent_task"]))
    if status != 200:
        die("Task %s is not registered. Run `sweep.py register` first." % ctx["parent_task"])
    variables = dict(task["workflow"]["init_params"]["vars"])
    sweep_id = "swp_%s_%s" % (time.strftime("%Y%m%d%H%M%S", time.gmtime()), uuid.uuid4().hex[:4])
    variables["sweep_id"] = sweep_id
    # This run's own choices, checked here the way the parent will check them.
    chosen = run_overrides(ctx, args)
    if chosen:
        if "configs" not in variables:
            die("Task %s was registered before runs could choose their configurations. Run `sweep.py compile` and `register` again." % ctx["parent_task"])
        try:
            _plan, changes = sp.effective_plan(plan_json(ctx), chosen.get("configs"), chosen.get("attempts"), chosen.get("max_runs"))
        except ValueError as e:
            die(str(e))
        variables.update(chosen)
        for change in changes:
            print("This run only: %s" % change)
    status, resp = api.json("POST", "/api/v1/run/%s/%s" % (ctx["collection"], ctx["parent_task"]), {"init_params": {"vars": variables, "sweep_id": sweep_id}})
    wf = (resp or {}).get("workflow_id") if isinstance(resp, dict) else None
    if not wf:
        die("The sweep did not start (http %s): %s" % (status, json.dumps(resp)[:300]))
    tid = wf.split("--")[-1]
    print("Sweep %s started. Parent run: %s" % (sweep_id, tid))
    print("  https://flows.jetty.io/%s/%s/%s" % (ctx["collection"], ctx["parent_task"], tid))
    print("  Follow it:  sweep.py status %s %s%s" % (args.dir, tid, (" --variant %s" % ctx["variant"]) if ctx["variant"] else ""))
    return 0


def cmd_status(args):
    ctx = load_sweep(args.dir, args.variant)
    api = jetty_api()
    status, detail = api.json("GET", "/api/v1/trajectory/%s/%s/%s" % (ctx["collection"], ctx["parent_task"], args.run_id))
    if status != 200:
        die("No run %s of %s (http %s)" % (args.run_id, ctx["parent_task"], status))
    sweep_id = (detail.get("init_params") or {}).get("sweep_id")
    print("parent %s: %s, verdict %s, sweep_id %s" % (args.run_id, detail.get("status"), (detail.get("attributes") or {}).get("verdict"), sweep_id))
    status, body = api.json("POST", "/api/v1/db/trajectories/%s/%s/query?limit=200" % (ctx["collection"], ctx["cell_task"]),
                            {"param_key": "sweep_id", "param_value": sweep_id})
    for t in (body or {}).get("trajectories") or []:
        ip = t.get("init_params") or {}
        print("  cell %s #%s: %s (%s) %s / %s" % ((ip.get("vars") or {}).get("config_id"), (ip.get("vars") or {}).get("attempt"),
                                             t.get("status"), t.get("trajectory_id"), ip.get("agent"), ip.get("model")))
    return 0 if detail.get("status") in sp.TERMINAL else sp.STILL_RUNNING


def cmd_fetch(args):
    ctx = load_sweep(args.dir, args.variant)
    api = jetty_api()
    status, detail = api.json("GET", "/api/v1/trajectory/%s/%s/%s" % (ctx["collection"], ctx["parent_task"], args.run_id))
    if status != 200:
        die("No run %s of %s (http %s)" % (args.run_id, ctx["parent_task"], status))
    outputs = ((detail.get("steps") or {}).get("run") or {}).get("outputs") or {}
    sweep_id = (detail.get("init_params") or {}).get("sweep_id") or args.run_id
    dest = os.path.join(args.dir, "results", sweep_id)
    os.makedirs(dest, exist_ok=True)
    got, lost = [], []
    for f in outputs.get("results_files") or []:
        name = f["path"].split("app--results--")[-1].replace("--", "/")
        raw = api.download(f["path"])
        if raw is None:
            lost.append(name)
        else:
            target = os.path.join(dest, name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as out:
                out.write(raw)
            got.append(name)
    print("parent %s: %s, verdict %s" % (args.run_id, detail.get("status"), (detail.get("attributes") or {}).get("verdict")))
    print("Fetched %d files into %s: %s" % (len(got), dest, ", ".join(sorted(got))))
    grid = os.path.join(dest, sp.GRID_FILE)
    if os.path.isfile(grid):
        print("\n" + open(grid, encoding="utf-8").read())
    if os.path.isfile(os.path.join(dest, sp.HTML_FILE)):
        print("Open the report: %s" % os.path.abspath(os.path.join(dest, sp.HTML_FILE)))
    if lost:
        print("NOT FETCHED (%d): %s. The files above are complete; run `fetch` again for the rest." % (len(lost), ", ".join(sorted(lost))), file=sys.stderr)
        return 6
    return 0


def cmd_batch(args):
    """The whole wizard from one argument string, up to a compiled, validated sweep. Launches nothing."""
    parts = re.split(r",\s*(?=(?:configs|cases|attempts|max_runs|collection|token_env|name)=)", args.spec.strip())
    target, opts = parts[0].strip(), {}
    for part in parts[1:]:
        key, _, value = part.partition("=")
        opts[key.strip()] = value.strip()
    if cmd_preflight(args):
        return 2
    ns = argparse.Namespace(target=target, token_env=opts.get("token_env"), name=opts.get("name"), root=args.root)
    found, _amb = classify(target, ns.token_env)
    rc = cmd_detect(ns)
    if rc:
        return rc
    d = os.path.join(args.root, opts.get("name") or sut_name(found))
    mode = opts.get("cases", "generate")
    if mode in ("generate", "both"):
        cmd_generate(argparse.Namespace(dir=d, force=False))
    if mode not in ("generate",):
        source = mode if mode not in ("both", "provide") else None
        if source and os.path.exists(source):
            cmd_add_cases(argparse.Namespace(dir=d, source=source))
    cmd_init(argparse.Namespace(dir=d, configs=opts.get("configs"), attempts=opts.get("attempts"), max_runs=opts.get("max_runs"),
                                collection=opts.get("collection") or args.collection))
    plan_ns = argparse.Namespace(dir=d, variant=None, cases=None, configs=None, max_runs=None)
    cmd_plan(plan_ns)
    return cmd_compile(plan_ns)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def scoped(name, fn, run_id=False):
        s = sub.add_parser(name)
        s.add_argument("dir")
        if run_id:
            s.add_argument("run_id")
        s.add_argument("--variant")
        s.add_argument("--cases")
        s.add_argument("--configs")
        s.add_argument("--max-runs", dest="max_runs")
        s.add_argument("--attempts")
        s.set_defaults(fn=fn)
        return s

    sub.add_parser("preflight").set_defaults(fn=cmd_preflight)
    sub.add_parser("trust").set_defaults(fn=cmd_trust)
    s = sub.add_parser("detect")
    s.add_argument("target")
    s.add_argument("--token-env", dest="token_env")
    s.add_argument("--name")
    s.add_argument("--root", default="sweeps")
    s.set_defaults(fn=cmd_detect)
    s = sub.add_parser("generate")
    s.add_argument("dir")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_generate)
    s = sub.add_parser("shortlist")
    s.add_argument("--agents")
    s.add_argument("--vendors")
    s.add_argument("--all", action="store_true")
    s.add_argument("--offline", action="store_true")
    s.set_defaults(fn=cmd_shortlist)
    s = sub.add_parser("add-cases")
    s.add_argument("dir")
    s.add_argument("--from", dest="source", required=True)
    s.set_defaults(fn=cmd_add_cases)
    s = sub.add_parser("cases")
    s.add_argument("dir")
    s.set_defaults(fn=lambda a: print_case_table(load_cases(a.dir)) or 0)
    s = sub.add_parser("init")
    s.add_argument("dir")
    s.add_argument("--configs")
    s.add_argument("--attempts")
    s.add_argument("--max-runs", dest="max_runs")
    s.add_argument("--collection")
    s.set_defaults(fn=cmd_init)
    scoped("plan", cmd_plan)
    scoped("compile", cmd_compile)
    scoped("validate", cmd_validate)
    scoped("register", cmd_register)
    s = scoped("secrets", cmd_secrets)
    s.add_argument("--add-jetty-token", action="store_true")
    scoped("run", cmd_run)
    scoped("status", cmd_status, run_id=True)
    scoped("fetch", cmd_fetch, run_id=True)
    s = sub.add_parser("batch")
    s.add_argument("spec")
    s.add_argument("--root", default="sweeps")
    s.add_argument("--collection")
    s.set_defaults(fn=cmd_batch)
    args = ap.parse_args()
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
