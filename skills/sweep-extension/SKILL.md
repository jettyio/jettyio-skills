---
name: sweep-extension
description: Turn one agent extension (an MCP server, a public repo, or a CLI) into a compatibility sweep on Jetty - a stored plan, a set of test cases, and two runbooks that run those cases across agent and model configurations and produce a pass/fail grid. Use when the user wants to test an MCP server, CLI or repo across agents or models, asks for a "sweep", a "compatibility grid" or an "eval matrix" for an extension, or says things like "does my MCP work in Codex and Gemini", "test my CLI across agents", or "run my extension against several models".
argument-hint: "<mcp url | mcp config json | git url | local path | cli name or install one-liner>[, configs=agent:model,..., cases=generate|provide|both, attempts=N, max_runs=N, token_env=NAME, collection=NAME]"
---

# Sweep an Extension

You are a wizard. You take one system under test (SUT) and leave the user with a runnable sweep: `sweep.yaml`, one file per test case, two runbooks registered as Jetty tasks, and the command that starts them. A sweep runs every test case on every agent and model configuration and reports a grid.

Everything mechanical is done by `scripts/sweep.py`, which sits next to this file. Call it as `python3 <skill-dir>/scripts/sweep.py`. It needs PyYAML: when `python3 -c 'import yaml'` fails, use `uv run --with pyyaml python3 <skill-dir>/scripts/sweep.py` instead. It reads the Jetty token from `JETTY_API_TOKEN`, then `~/.config/jetty/token`. Your own work is the judgment: reviewing the generated cases, writing checks that prove an outcome, and explaining the plan.

Three rules hold throughout:

- **Ask at most five questions to build the sweep, each with a default.** The five are configurations, test cases, attempts, run cap, and the go-ahead on the plan. Never ask what the target is: classify it. Consent is asked for apart from those five and is never folded into them or skipped: before starting a local command the user gave as an MCP server, before storing a token in the collection, when a credential is missing, and before every run that spends money. With `AskUserQuestion` unavailable (Codex, Gemini CLI, Cursor), ask each as a plain text question.
- **Write nothing until preflight passes, and register nothing until the plan is accepted.**
- **A failing check is a result. An outage is an error with no verdict.** Never describe a cell that did not finish as a broken extension, and never retry a case to make a check pass.

For batch use the whole flow runs from one argument string and asks nothing:

```
sweep-extension "https://mcp.example.com/mcp, configs=shortlist, cases=generate, attempts=1, max_runs=8"
```

Run `sweep.py batch "<that string>" --collection <collection>`. It stops after compiling and validating, and prints the plan. It launches nothing. `configs=` takes `shortlist`, `shortlist:all` or pairs written out; `cases=` takes `generate`, or the path of a proposal file or folder, which then is the whole suite. Two more keys can go in the string: `token_env=NAME` for an MCP server that needs a bearer token, and `collection=NAME`.

## Which Jetty this talks to

`sweep.py` talks to `https://flows-api.jetty.io` unless told otherwise. A folder is pointed at another Jetty (a local stack, reached through a tunnel so that sandboxes can call it too) by a `.sweep-extension.env` file in it or in a folder above it:

```
JETTY_API_BASE_FROM=~/code/jetty-local/.env:JETTY_API_URL   # NAME_FROM=dotenv-file:KEY
JETTY_API_TOKEN_FILE=~/.config/jetty/local-dev-token        # NAME_FILE=file holding the value
JETTY_COLLECTION=my-collection                              # NAME=value
```

The file holds no secret, only where each value lives, and a variable already set in the environment wins over it. `preflight` prints the address it reached and which settings file it read. When the address is not the one the user expects, stop and say so: the cure is that file, in the folder the user is working in. Say which Jetty and which collection you are using in the first line you print, so nobody starts a sweep against the wrong one. Never change these variables yourself.

## Step 1: Preflight

```bash
python3 <skill-dir>/scripts/sweep.py preflight
```

Exit code 2 means there is no working Jetty token. Tell the user to run the `jetty-setup` skill and stop. Write nothing.

Exit code 5 means the folder's `.sweep-extension.env` points at an address that is not Jetty's own and the user has not trusted that file, so the token was not sent. Show the user the file's path and the address, and stop. Trusting it is their decision: they run `python3 <skill-dir>/scripts/sweep.py trust` in that folder themselves. Never run `trust` for them, and never work around it by setting the address in the environment.

The collection is the token's scope, as preflight prints it. If the token is not scoped to one collection, use `JETTY_COLLECTION`, then the collection the user named, or ask.

## Step 2: Target

```bash
python3 <skill-dir>/scripts/sweep.py detect '<the argument>' [--token-env NAME]
```

It classifies the argument without a question and prints what it found: type, version, and the tool or subcommand count.

| Type | Detected when | Read |
|------|---------------|------|
| `mcp` | A URL that answers an MCP `initialize`, or a config block with `command` and `args` (a local server: see below) | `tools/list`: names, descriptions, input schemas, annotations |
| `repo` | A git URL, or a local path with a manifest | README examples, the test command, the commit |
| `cli` | A command name or an install one-liner | `--help` and the version |

- **A config block with a `command` is a program that detect starts on this machine,** with the user's environment. Before running detect on one, show the user the exact command and arguments and get a yes. A URL needs no such question.
- `BLOCKED` with exit code 3: the MCP needs a credential, or it answered `initialize` but not `tools/list` (the message says which; for the second, try again later and generate nothing from a partial list).
- For a credential: ask which environment variable holds a bearer token and run detect again with `--token-env`. That variable must exist locally now and as a collection environment variable on Jetty later. If the server offers only an interactive OAuth login, it cannot run headless: say so and stop.
- `AMBIGUOUS`: the one case where you ask which type is meant.
- A CLI that is not installed locally has no subcommands read. Offer to install it, or go on with provided cases.

Detect prints `DIR=sweeps/<sut-name>`. Every later command takes that folder.

## Step 3: Configurations

```bash
python3 <skill-dir>/scripts/sweep.py shortlist
```

It prints the shortlist: four agents (`opencode`, `claude-code`, `codex`, `antigravity`) crossed with the newest model of five vendors (Anthropic, DeepSeek, GLM, OpenAI, Google). The models are read live from OpenRouter's public catalogue, so "newest" is true on the day of the sweep. When the catalogue cannot be reached, a list kept in the script is used and the output says `fallback`.

How a pair is written depends on what the agent can reach:

| Agent | Models | Written as |
|-------|--------|-----------|
| `opencode` | All five vendors, through OpenRouter | `opencode:deepseek/<model>@openrouter` |
| `claude-code` | All five vendors, through OpenRouter | `claude-code:anthropic/<model>@openrouter` |
| `codex` | OpenAI directly, the other four through OpenRouter | `codex:<model>@openai`, `codex:z-ai/<model>@openrouter` |
| `antigravity` | Gemini only, from its own catalogue | `antigravity:gemini-3.7-flash@google` |

Ask which pairs to run (multi-select). Offer the default selection first, then the whole shortlist, then single pairs:

- **Default selection (8 pairs, the `DEFAULT=` line):** `opencode` on each vendor's model, so the model varies and the agent does not, plus each other agent on its own vendor's model, so the agent varies. Pass it to `init` as `--configs shortlist`.
- **Whole shortlist (16 pairs, the `ALL=` line):** `--configs shortlist:all`. It is over the default run cap of 12, so say which pairs the cap would skip.
- `--agents` and `--vendors` narrow the list, for example `shortlist --agents opencode,codex --vendors anthropic,glm`.

Before showing the list, read the model column. The pick is the newest tool-calling model per vendor, the cheaper one when two came out the same day, with dated snapshots and single-purpose models left out. When that is plainly not the vendor's model for coding, take one of the "next candidates" instead and say that you did. The user can still add any pair as `agent:model` or `agent:model@provider`. Without a provider, the agent's usual one is used.

A pair of one vendor's agent and another vendor's model (`claude-code` on a GLM model, `codex` on a Claude model) is allowed and is often what the user wants to learn about. When such a cell fails, it is a result about that pairing.

For an `mcp` target, tell the user up front which pairs cannot run. Jetty connects MCP servers, with their token, for `claude-code`, `codex`, `gemini-cli`, `antigravity` and `opencode`. It cannot for `pi`, which has no MCP client. A pair that cannot run stays in the plan as skipped with `unsupported_config`, so the grid shows what was left untested.

**Cloudflare AI Gateway.** A pair written `@cloudflare` sends that cell's model traffic through the collection's own gateway. It is never a default: the user writes it. Through the gateway `claude-code` runs Anthropic models only, `codex` runs OpenAI models only, `opencode` and `pi` run both, and `gemini-cli` and `antigravity` do not route through it. A pair outside that is planned as skipped with `unsupported_config`, and the plan says why; tell the user up front, as for MCP. Two more things to say when a sweep uses the gateway: the collection must already hold the gateway's account id, gateway id and token (nothing here checks that), and the orchestrator run is not on the gateway unless `parent:` in `sweep.yaml` says so. The same model through the gateway and through another provider cannot be two pairs of one sweep, because they would share a configuration id.

## Step 4: Test cases

Ask: generate, propose, or both. Default: generate.

```bash
python3 <skill-dir>/scripts/sweep.py generate sweeps/<sut-name>              # generated cases
python3 <skill-dir>/scripts/sweep.py add-cases sweeps/<sut-name> --from FILE  # the user's proposed cases
python3 <skill-dir>/scripts/sweep.py cases sweeps/<sut-name>                  # the review table
```

What generation produces:

| Target | Cases |
|--------|-------|
| `mcp` | One `tool_call` case per tool. Up to two `scenario` cases that chain a list tool into a get tool. One `conformance` case: the agent sees every tool the server lists |
| `cli` | One `tool_call` case per subcommand in `--help` |
| `repo` | One `scenario` case per README usage example, and the repo's own test command as a `conformance` case |

### Cases the user proposes

A user who already has a suite (their own journey through the extension, the scenarios their customers hit) proposes it as a file, and the sweep runs it next to the generated cases or in place of them. `--from` takes any of:

- a text file with one instruction per paragraph or list item,
- a YAML or JSON file holding one case, a list of cases, or `cases:` with a list,
- a folder of such YAML or JSON files, which is the form to keep in the extension's own repo so that anyone can propose a case in a pull request.

A proposed case needs only an instruction or a list of steps. Everything else is optional:

```yaml
cases:
  - case_id: bind-a-repo             # optional; made from the name when absent
    name: Bind a repo and sync it
    proposed_by: taylor              # optional; kept in the case file
    steps:                           # a journey: numbered, carried out in order, stopped at the first failure
      - Run `prim init` in an empty folder.
      - Run `prim link` against the fixture repository.
    expect: ["linked to [\\w-]+/[\\w-]+"]   # patterns the saved answer must match
    checks:                          # the user's own checks, in the case-file form
      - {id: repo-bound, command: "test -f {{results_dir}}/cases/bind-a-repo/bound.json"}
    secrets: [E2E_REPO_TOKEN]        # given to every command check of this case
    depends_on: null                 # another case_id
```

Each proposal becomes a case file with `source: user`. One that brings `expect` or `checks` is taken as it is. One that brings neither gets a single drafted check and `checks_drafted: true`. A proposed `case_id` that exists already is refused, so a proposal never overwrites a case.

Proposed cases are the user's, including any that write: they are switched on unless the proposal says `enabled: false`. Tell the user which proposed cases write, before the plan.

Then **review the cases yourself before showing the table**. This is where the sweep gets its value:

Three things the generator already does for every case, and that you keep when you write or edit one:

- **Files are written with the agent's file tool, never through the shell.** A tool result or command output pushed through `echo`, `printf`, a heredoc, `python -c` or a variable travels as one command argument, and the OS refuses an argument over about 128 KB with `Argument list too long`. The case then looks like a failure of the extension when it is a failure to save. A command's own output goes to a file by redirection (`> file 2>&1`).
- **Large results are capped.** A case that asks for a result verbatim says: when it is longer than 4,000 characters, save the first 4,000 and add `"truncated": true` and `"result_chars"`. Never ask an agent to write a whole large payload back out.
- **Only what was received is saved.** When the agent's client returns an error or a cut-off result (for example because the result is too large for it), that is what the record holds, with `is_error: true`. That is a real result about the extension in that agent. Do not soften it and do not ask the agent to work around it.

For a read-only tool on an HTTP MCP server the generator also adds the check `result-matches-server`: Jetty calls the tool again, directly, with the arguments the record names, and requires the saved result to carry what the server returns. It catches a record the agent made up or mangled. It is not added for tools that write, because it would repeat the write.

Then the review itself:

1. **Pin arguments.** A generated `tool_call` case tells the agent to find valid values on its own. Where you can name a real object (a project, a record id), add `arguments:` to the case file so every configuration makes the same call.
2. **Add a check that proves the outcome.** The default checks only show that the agent saved a well-formed record, which is the agent's own word. Where the tool's result must contain something you know (a name, an id), add a `command` check on the result. Where the tool has a visible side effect, add a `command` check that reads it back with its own credential, listed under `secrets:`.
3. **Switch off what cannot be tested here.** A tool that needs an object the account does not have gets `enabled: false` and a `disabled_reason`.
4. **Leave writes off.** Any tool or subcommand that writes or deletes is generated switched off, and so is an MCP tool that nothing vouches for: no `readOnlyHint`, and no reading verb in its name. Its `disabled_reason` says which. Only the user turns one on; when they say a switched-off tool only reads, switch it on and add `result-matches-server` by generating again or by hand.
5. For proposed cases, read each one's checks. A case with `checks_drafted: true` has only "an answer was saved": draft a real check for it, show it, and remove the flag once the user confirms. A case with only `expect` patterns is checked against the agent's own answer, so where the outcome can be read back (a file, a record, a repository), add a `command` check that does.

Show the table and let the user remove or edit rows. A case with no gating code check is labelled a weak check and does not count toward the gate.

### The case file

```yaml
case_id: create-ticket      # letters, digits and hyphens only; the dot is reserved
revision: 1                 # add 1 on every edit; each run records the revision it ran
name: Create a ticket
kind: tool_call             # tool_call | scenario | conformance
source: generated           # generated | user
instruction: "Create a ticket titled 'Sweep test' in project DEMO. Save your answer to {{results_dir}}/cases/create-ticket/answer.md with your file-writing tool."
arguments: {project: DEMO}  # optional: compiled into the instruction
target_tools: [create_ticket]
depends_on: null            # another case_id; the agent skips this case when that one did not succeed
enabled: true
checks:
  - {id: answer-saved, name: An answer was saved, gating: true,
     use: min_size, path: cases/create-ticket/answer.md, bytes: 1}
  - {id: id-reported, name: The answer names a ticket id, gating: true,
     use: regex_present, glob: cases/create-ticket/answer.md, pattern: "DEMO-[0-9]+"}
  - {id: ticket-exists, name: The ticket exists in the tracker, gating: true,
     command: "id=$(grep -oE 'DEMO-[0-9]+' {{results_dir}}/cases/create-ticket/answer.md | head -1) && curl -sf -H \"Authorization: Bearer $TRACKER_TOKEN\" https://tracker.example.com/api/tickets/$id > /dev/null",
     secrets: [TRACKER_TOKEN]}
```

A check is either a built-in (`use:` one of `file_exists`, `json_valid`, `min_size`, `regex_present`, `regex_absent`; paths relative to the results directory) or a shell `command:` that exits 0 to pass. `applies_to: [agent, ...]` limits a check to some agents. Jetty runs every check after the agent has exited. A check's command is the whole check: write it inline, because nothing but the runbook is uploaded and a script file of yours is not in the sandbox. A check sees the results directory and the secrets it names. It does not see the agent's session or its MCP servers, so a case must save whatever it wants checked.

## Step 5: Attempts and Step 6: Run cap

Ask for attempts per cell (default 1) and the run cap (default: the whole plan when it is 12 cell runs or fewer, otherwise 12). A cell run is one configuration running the whole suite once. Then:

```bash
python3 <skill-dir>/scripts/sweep.py init sweeps/<sut-name> --collection <collection> \
  --configs '<pair>,<pair>' --attempts 1 --max-runs 12
```

## Step 7: Plan

```bash
python3 <skill-dir>/scripts/sweep.py plan sweeps/<sut-name>
```

Show its output as it is: cases, configurations, attempts, planned runs, skipped runs and the sandbox count (one per cell run, plus one for the orchestrator). Read the isolation line out in plain words before asking for a go:

> All test cases for one agent and model pair run in a single sandbox, in order, so an earlier case can affect a later one. Separate pairs never share a sandbox.

This is the fifth question: go, or change something. Nothing is registered before a go.

## Step 8: Write

```bash
python3 <skill-dir>/scripts/sweep.py secrets  sweeps/<sut-name>    # what the collection must hold
python3 <skill-dir>/scripts/sweep.py compile  sweeps/<sut-name>    # both runbooks + validation
python3 <skill-dir>/scripts/sweep.py register sweeps/<sut-name>    # both tasks
```

- `secrets` lists the collection environment variables the sweep needs and which are missing. `JETTY_API_TOKEN` is always needed: the orchestrator calls the Jetty API with it. With the user's agreement, `secrets --add-jetty-token` stores the local token there. Any other missing secret is the user's to add; stop until it exists.
- `compile` turns the case files into `RUNBOOK.cell.md` (one configuration, the whole suite, every case check as a Jetty check with the id `<case_id>.<check_id>`) and `RUNBOOK.parent.md` (start the cells, wait, aggregate), and validates both. The case files are the source of truth: after any edit, add 1 to the case's `revision`, then compile and register again. A suite is refused when it would exceed 200 checks or a 120 KB runbook.
- `register` creates or updates the tasks `<sut-name>-sweep` and `<sut-name>-sweep-cell`, each stamped as an evals v2 runbook. Without that stamp Jetty runs no checks and computes no verdict, so never register these runbooks any other way.

Print the command that starts the sweep, as `register` prints it.

### What a run can change

The parent task carries three choices as its own parameters, so they show in Jetty's run form and anyone who can run the task can change them for one run, with no folder and no script:

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `configs` | the pairs in `sweep.yaml` | The pairs this run covers, comma-separated, each `agent:model@provider` |
| `attempts` | as compiled | How many times each pair runs the suite |
| `max_runs` | as compiled | The most cell runs this run starts; `0` is no cap |

From the folder, `sweep.py run sweeps/<sut-name> --configs <pair or config_id>,... --attempts N --max-runs N` sets them for that run only. A pair that was not compiled is checked as compiling checks it: one that cannot run the system under test is planned as `skipped: unsupported_config`, never started. A choice that cannot be read (an unknown agent, the same pair twice, more than 60 cell runs) stops the run in its first step, before any cell starts. Every run saves the plan it used as `plan.json` in its results, with what differed from the compiled plan under `overrides`.

The rest of the plan (the cases and their checks) is written into the parent runbook, where it can be read, and is fixed at compile time because the checks are compiled into the cell runbook. To change a case, edit its file, add 1 to its `revision`, then compile and register again.

## Step 9: Optional first run

Offer a smoke sweep: the first two cases on the first two configurations that can run.

```bash
python3 <skill-dir>/scripts/sweep.py compile  sweeps/<sut-name> --variant smoke --cases <id>,<id> --configs <config_id>,<config_id> --max-runs 2
python3 <skill-dir>/scripts/sweep.py register sweeps/<sut-name> --variant smoke
python3 <skill-dir>/scripts/sweep.py run      sweeps/<sut-name> --variant smoke
```

**Starting a sweep spends money: say how many runs it starts (cell runs plus one) and get a yes first.** Then follow it:

```bash
python3 <skill-dir>/scripts/sweep.py status sweeps/<sut-name> <run-id> [--variant smoke]   # exit 3 while running
python3 <skill-dir>/scripts/sweep.py fetch  sweeps/<sut-name> <run-id> [--variant smoke]   # results/<sweep_id>/ and the grid
```

A cell takes roughly 5 to 30 minutes. Check every minute or two, not in a tight loop.

## Reading the result

`fetch` writes `results/<sweep_id>/` and prints the table. Every code check Jetty ran on a cell is one test case: a row, with one cell value per configuration and one mark per attempt.

| File | What it is |
|------|------------|
| `report.html` | The report to open: gate, the test-case table grouped by case, the cell runs |
| `sweep_report.json` | The data. `runs` holds one row per test case, configuration, setup and attempt, with `state` (is there a result) apart from `status` (the result). The gate under `sweep` and the `grid` are derived from those rows. Also `configurations`, `setups`, `cases`, `test_cases` and `cells` (the cell runs with versions, cost and duration) |
| `sweep_report_schema.json` | The JSON Schema `sweep_report.json` follows |
| `plan.json` | The plan this run used: the compiled plan with the run's own `configs`, `attempts` and `max_runs`; `overrides` lists what differed |
| `grid.md` | The table as markdown |
| `summary.md` | The orchestrator's half page |

The marks in the table:

| Mark | Meaning |
|------|---------|
| `pass` | The check passed |
| `fail` | The run finished and this check failed. This is a result about the extension in that configuration |
| `error` | The check itself could not run, or the cell's report has no entry for it |
| `no verdict: <class>` | The cell ended with no verdict (sandbox, provider or start failure), after one automatic retry. This says nothing about the extension |
| `skipped: <reason>` | Not run: `budget` (the run cap), `unsupported_config`, or `dependency_failed` |
| `not scored` | The check applies to other agents only |

The gate passes when every gating test case passes in every finished run and no cell run ended without a verdict. The orchestrator run's own verdict is the gate, so a failed verdict on that run can be the correct outcome. When you report to the user, lead with the grid and the gate line, then name each failing check and each cell with no verdict separately. Do not guess at causes you did not observe: point to the cell's run id instead.

## Where each piece of data lives

Three files, each written by whoever can vouch for it. Keep them apart: do not add sweep or cell data to a validation report.

| File | Written by | Holds |
|------|-----------|-------|
| `validation_report.json` (every run) | The agent, then completed by Jetty | The run's checks and verdict, and nothing else. It is Jetty's own contract: Jetty parses it, replaces the agent's entries for the checks it ran, and computes the verdict from it |
| `cell_manifest.json` (each cell) | The agent, through `cell.py` | What only the cell knows: the agent's version, the system under test's version, and which cases ran or were skipped. It is the agent's word, which is why it stays out of the report Jetty vouches for |
| `sweep_report.json` (the parent) | `sweep_parent.py` | What is true only across runs: the run rows, the gate, the grid and the cell runs |

A cell's identity travels with the run itself: `sweep_id`, `config_id` and `attempt` are top-level init params of every cell run, so the run list can filter on them and show them without opening a file.

With the `run-table` flag on, Jetty shows the same table live from the cell runs, with no file to download: open the cell task's runs, choose the table view, and filter on `sweep_id`. `sweep_report.json` stays the record of what the gate was when the sweep finished.

## Report styling

`report.html` follows the Jetty design system (its `tokens.css`, and its "Verdicts, checklists & judges" section for the status pills). The tokens it uses are the ones in the table below. The styles live in `HTML_CSS` in `scripts/sweep_parent.py`. Any HTML this skill produces, and any change you make to the report, keeps to the same tokens. Do not invent colours, fonts or radii, and keep it plain: one accent, no gradients, no shadows, no decoration.

| Token | Light | Dark | Used for |
|-------|-------|------|----------|
| `--bg` / `--surface` / `--surface-muted` | `#fbfaf6` / `#ffffff` / `#f7f5ee` | `#050a1f` / `#0a1230` / `#111c3f` | Page, cards and tables, table headers and group rows |
| `--border` | `#e7e2d0` | `#1a2750` | Every hairline; 1px, all four sides of a card |
| `--fg` / `--fg-muted` / `--text-subtle` | `#0a1230` / `#3d4f82` / `#6b655f` | `#f3efe4` / `#c8cfdf` / `#a8a29e` | Text, secondary text, ids and meta |
| `--accent` | `#f0a91f` | `#f5c14a` | Link underline and focus ring only |
| `--pass` / `--pass-soft` | `#0d7065` / `#dcf0eb` | `#3fc2b0` / `#0c2b2a` | Pass. Teal, not green, so it stays apart from fail for a colour-blind reader |
| `--fail` / `--fail-soft` | `#b03a2e` / `#f7e1dc` | `#f07a6a` / `#3a1512` | Fail |
| `--warn` / `--warn-soft` | `#8a530b` / `#fcecc4` | `#f5c14a` / `#1a2750` | Error and no verdict |

- **Type:** Outfit for headings (600, tight tracking), Nunito Sans for body at 15px, Geist Mono for ids, numbers in meta lines, table headers and status pills.
- **Status pill:** the system's `ej-verdict`: Geist Mono 11px, 600, uppercase, 0.08em tracking, fully rounded, soft background with the status colour as text. Every status also carries a glyph and a word, never colour alone.
- **Shape:** 10px radius on cards and tables, 4px grid for spacing, content width 1140px. A rounded box never gets a thicker border on one side.
- **Dark mode** follows the reader's system setting.

## Limits in this version

- One setup per sweep. Fixtures such as a husky hook or a worktree are not an axis yet.
- One version of the system under test per sweep. To compare versions (a CLI release against the one before), run one sweep per version.
- A check is code. A proposed case cannot bring a judge step or a file of its own into the sandbox: a check script goes inline in `command`.
- The cap counts cell runs, not dollars.
- Cost and duration are known per cell, not per case, because one cell runs the whole suite in one session.
- Whether a tool was really called is the agent's own record. `result-matches-server` proves the saved result is the real one for read-only tools on HTTP MCP servers; for anything else, add a check that reads a side effect back.
- A stdio MCP server's version is recorded as unknown inside the sandbox.
