# sweep-extension

A wizard skill that turns one agent extension (an MCP server, a public repo, or a CLI) into a compatibility sweep on Jetty: a stored plan, a set of test cases, and two runbooks that run those cases across agent and model configurations and produce a grid.

It ships with the Jetty plugin; in Claude Code it is `/jetty:sweep-extension <target>`. It uses the plugin's `jetty-setup` skill when there is no Jetty token yet.

## Layout

| Path | What it is |
|------|------------|
| `SKILL.md` | The wizard: nine steps, five questions, the batch form |
| `scripts/sweep.py` | Local CLI: preflight, detect, shortlist, generate, add-cases, plan, compile, validate, register, run, status, fetch |
| `scripts/sweep_parent.py` | The orchestrator. Uploaded at registration and run inside the parent runbook's sandbox. Standard library only |
| `tests/test_sweep.py` | Offline tests of the plan and aggregation rules |
| `sweeps/<sut-name>/` | One folder per system under test: `target.json`, `sweep.yaml`, `cases/*.yaml`, the two compiled runbooks, `plan.json`, `results/<sweep_id>/` |
| `sweeps/<sut-name>/<variant>/` | A variant of the same sweep with its own selection of cases and configurations (the smoke sweep) and its own pair of tasks |

## How a sweep runs

1. `sweep.py register` uploads `sweep_parent.py`, then creates two Jetty tasks stamped `runbook_evals_version: 2`: `<sut-name>-sweep` (the parent) and `<sut-name>-sweep-cell`.
2. `sweep.py run` starts the parent with a fresh `sweep_id`. The parent runbook holds the compiled plan as text, and the parent task holds `configs`, `attempts` and `max_runs` as parameters a run may change.
3. The parent agent writes the plan out and runs `sweep_parent.py plan`, which checks the plan against its fingerprint, applies the run's choices, and saves the plan the run uses as `plan.json` in the results. A choice it cannot read stops the run there.
4. The parent agent runs `sweep_parent.py launch`. It starts one cell per configuration and attempt with `POST /api/v1/run/<collection>/<cell task>`, overriding `agent`, `model`, `model_provider` and `snapshot`, and passing `sweep_id` both as a variable and as a top-level init param. Cells past the run cap and unsupported configurations are recorded as skipped.
5. Each cell agent carries out the whole suite in one sandbox and saves files. After it exits, Jetty runs every case check, named `<case_id>.<check_id>`.
6. `sweep_parent.py wait` polls. A cell that ends with no verdict is started once more, then recorded as an error.
7. `sweep_parent.py aggregate` reads each cell's run record, manifest and check entries and writes `sweep_report.json`, `sweep_report_schema.json`, `grid.md` and `report.html`. Every code check of a cell is one test case. `runs` in the report holds one row per test case, configuration and attempt; the gate and the grid are derived from those rows. `sweep_parent.py rebuild` regenerates those files from a fetched `sweep_state.json` without starting anything. The parent's own `gate` check makes its verdict the sweep's gate.

## Running the tests

```bash
python3 tests/test_sweep.py
```

## Setup

The scripts read the Jetty token from `JETTY_API_TOKEN`, then `~/.config/jetty/token` (the file `jetty-setup` writes). They need PyYAML; without it, run them as `uv run --with pyyaml python3 scripts/sweep.py ...`.

```bash
python3 scripts/sweep.py preflight
```
