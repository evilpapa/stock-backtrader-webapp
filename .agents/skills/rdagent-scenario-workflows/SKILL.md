---
name: rdagent-scenario-workflows
description: Use when planning or running RD-Agent scenarios end-to-end.
version: 0.1.0
author: Hermes Agent
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [rdagent, finance, qlib, data-science, fine-tuning]
    related_skills: [local-integration-testing, systematic-debugging]
---

# RD-Agent Scenario Workflows

Use the repository documentation and the referenced source files to prepare, run, and verify RD-Agent scenarios from input through the intended artifact. This skill covers all seven scenario links in the user's request; distinguish each workflow rather than treating them as interchangeable.

## When to Use

- Planning or executing Finance Quant, Finance Data, Finance Data Copilot, Finance Model, General Model Copilot, Data Science, or FT-Agent.
- Preparing user-supplied PDFs, financial time-series, competition datasets, or fine-tuning tasks for RD-Agent.
- Diagnosing a scenario that starts but fails to produce its expected output.

## Prerequisites

- Confirm repository root, current `git status --short`, active Python/Conda environment, RD-Agent CLI version, Docker availability, GPU needs, input data, and LLM/embedding configuration. Do not print `.env` values or keys.
- Consult the scenario's linked docs and in-repository implementation before running. Upstream docs may be inaccessible; if so, use the local `docs/scens/*.rst`, CLI `--help`, and actual source/config as authority, and state when an assumption remains.
- Identify which work runs on the host, in Docker, or in scenario-specific Conda. Validate environment propagation at the component boundary, not just in the parent shell.
- Use `local-integration-testing` for bounded end-to-end runs. Start with a documented sample or one user-approved input, finite loop/time limits, and an isolated ignored workspace.
- Ask before installing large GPU stacks, changing daemon or repository configuration, modifying credentials, downloading sensitive data, or starting an expensive/unbounded run.

## Scenario Selection

| Scenario | Intended task | Main command | Primary output |
|---|---|---|---|
| Finance Quant Agent | Co-evolve finance factors and models in a Qlib quant loop | `rdagent fin_quant` | factor/model/portfolio evaluation and session traces |
| Finance Data Agent | Propose, implement, and backtest financial factors | `rdagent fin_factor` | implemented factors, Qlib metrics and feedback |
| Finance Data Copilot | Extract factors from finance research reports | `rdagent fin_factor_report --report-folder=<pdf-dir>` | report-derived factors and Qlib evaluation |
| Finance Model Agent | Evolve predictive models over the configured factor set | `rdagent fin_model` | model implementation and Qlib evaluation |
| General Model Copilot | Read a model paper PDF and implement its model | `rdagent general_model --report-file-path=<pdf>` | extracted model specification and developed code |
| Data Science Agent | Iterate feature/model experiments on competition or custom data | `rdagent data_science --competition <id>` | validation artifacts, submission and score when evaluator configured |
| FT-Agent | Benchmark-driven LLM data processing, fine-tuning, and evaluation | `rdagent llm_finetune --benchmark <key> --benchmark-description <text> --base-model <id>` | validated training data/config, model run, benchmark evaluation and feedback |

## Procedure

1. **Translate the goal into acceptance criteria.** Name the requested output (factor values, portfolio result, model code, submission, or fine-tuned checkpoint), the required data, its format, and the metric that will count as success. Separate prototype/proxy results from faithful reproduction.
2. **Check the relevant documentation.** Read the matching scenario guide and installation/configuration guide. For exact CLI flags, run `rdagent <command> --help` using `terminal`. For deeper claims, inspect the source/config paths in `references/scenario-guides.md`; do not infer undocumented flags.
3. **Inventory inputs and data compatibility.** Check paths, extensions, schema, target/label, temporal coverage, universe, frequency, train/validation/test splits, and licensing. Compare the paper's variables and frequency with available data. If a formula needs intraday bars but only daily OHLCV exists, do not claim exact implementation; ask whether to obtain intraday data or produce a clearly labeled proxy.
4. **Prepare configuration without exposing secrets.** Verify model/provider names, API base/key presence, embedding provider prefix, Qlib provider path, scenario environment settings, Docker image, GPU, and cache paths. Never print `.env`; make narrow edits only after permission and avoid diffing secret-bearing files. For a new model key/provider mismatch, make one minimal request through the same routing path before the expensive run.
5. **Run a bounded smoke test.** Use one PDF, one competition, one loop, or a short timeout. Choose scenario-appropriate limits from CLI help. Capture logs privately and inspect only relevant, redacted excerpts. Avoid rerunning already completed expensive steps when a valid workflow checkpoint exists; inspect checkpoint step/timer semantics first.
6. **Trace failures to the executing component.** Determine whether the failing operation is on host, Docker daemon, Docker container, or Conda subprocess. Verify effective config inside that boundary. Distinguish CLI exit status from scenario completion: loops may handle errors or timeout and exit 0. A launched process or a passing health check does not prove the requested artifact exists.
7. **Verify scenario-specific outputs.** Use the criteria in `## Verification`. Read back exact artifacts and workflow state. Confirm every requested input was processed; distinguish implemented factors/tasks from those proposed but skipped. For Qlib verify run/recorder completion and output files; for submissions validate schema and grader; for FT verify data validation, training, and benchmark evaluation.
8. **Scale only after the smoke test passes.** Increase reports, loops, data, or model size only after the smallest run reaches the target stage. Preserve the user's existing workspace, logs, configuration, modifications, and untracked files.
9. **Report results and next decisions.** State what completed, what artifact/metric proves it, what remains, any approximations, and the exact blocker. If data or a research definition is insufficient, list the decision choices instead of silently inventing the missing details.

## Quick Reference

- Finance factor report: `rdagent fin_factor_report --report-folder=<pdf-dir> --all-duration=<duration>`.
- Finance factor/model/quant loops: `rdagent fin_factor|fin_model|fin_quant --help`; common options include session `--path`, bounded `--loop-n` / `--all-duration`, and checkout controls where exposed.
- General paper-to-model: one PDF per `rdagent general_model --report-file-path=<pdf>`.
- Data science: configure `DS_LOCAL_DATA_PATH` and `DS_SCEN`, then `rdagent data_science --competition <id> --loop-n <n> --timeout <duration>`.
- FT-Agent: set stable `FT_FILE_PATH`, benchmark and description, and base model; bound with `--loop-n` and `--timeout`.
- Health check: `rdagent health_check --no-check-env`; inspect individual log results because some checks can log an error without failing the process status.

## Pitfalls

- A finance factor report PDF is not a substitute for the high-frequency market data required by many reported formulas. Record the exact data frequency and any proxy assumption.
- Finance factor and model loops are not the same as the end-to-end Finance Quant loop; the latter coordinates factor/model actions and uses shared traces.
- Finance Data Copilot reads PDFs, but report interpretation, proposed factors, implemented factors, and evaluated factors are distinct stages; count only factors confirmed in the run artifacts.
- General Model Copilot develops code from a paper; it is not automatically a full Qlib model training/backtest pipeline.
- Data Science may require dataset preparation scripts, description, debug sampling, validation/grading code, Kaggle credentials or MLE-Bench assets. Protect test labels and use official evaluation boundaries.
- FT-Agent's first run may download large models/data and build training/evaluation environments; stable cache paths allow reuse. API concurrency, GPU hours, and dataset selection affect cost.
- `--timeout` / `--all-duration` does not itself prove the workflow finished successfully. Inspect the final step, exceptions, logs, and artifacts.
- A host environment variable does not necessarily propagate into a Docker run. Check container `env_dict`/Docker environment configuration.
- Do not overwrite generated workspaces or checkpoint directories blindly; preserve provenance and inspect files before copying templates or resuming.

## Verification

Declare a scenario complete only when all are true:

- The expected workflow stages reached their terminal step without an unhandled failure or timeout.
- Required output files/artifacts exist, are non-empty, and have the expected schema/format.
- The configured evaluator/metric ran and its result was read back from the exact run/recorder.
- The count of requested inputs matches the count processed, with skips/failures explicitly accounted for.
- Any paper-to-data mismatch or approximated factor/model is clearly labeled; no unsupported exact-reproduction claim is made.

See `references/scenario-guides.md` for scenario-by-scenario inputs, execution stages, outputs, and checks derived from the repository documentation.