# RD-Agent Scenario Guides (Repository-Derived)

Use this reference alongside current `rdagent <command> --help`. Paths are relative to the RD-Agent repository root unless noted. The public ReadTheDocs URLs in the request were not fetchable in this session, so these details were verified against the checked-out repository's `docs/scens/`, CLI, settings, and scenario code. Re-check them against the user's installed version before relying on exact defaults.

## Common startup / runtime

1. Linux is the documented platform. Install RD-Agent and make Docker usable as the current user without `sudo` for Docker scenarios. Verify Docker with a real container run, not only daemon status.
2. Load the user's configured shell/Conda environment correctly. Inspect command `--help`; don't infer options across scenarios.
3. Configure the LLM chat and embedding provider per `docs/installation_and_configuration.rst`. When using a separate LiteLLM proxy for embeddings, the docs require the `litellm_proxy/` model prefix and proxy key/base. Never print credentials.
4. Confirm Qlib data provider path, time coverage, market/universe, and frequency. The finance Qlib templates use local Qlib data, CSI300/SH000300 defaults, and train/valid/test segments; templates may differ by stage.
5. Before an expensive run, use one input/one loop and a finite timeout. Inspect trace session snapshots and artifacts after each stage. Only broaden the run after success.

## Finance Quant Agent — `fin_quant`

- **Purpose:** Combined finance R&D loop that alternates factor and model hypotheses/implementations and evaluates them in Qlib; configured with `QuantBasePropSetting` (`rdagent/app/qlib_rd_loop/conf.py`) and `QuantRDLoop` (`rdagent/app/qlib_rd_loop/quant.py`).
- **Input:** Configured Qlib market data and base feature/factor sources; optional `base_features_path` in direct module use.
- **Stages:** hypothesis/action proposal (`factor` or `model`) → task conversion → selected factor/model coder → Qlib runner → feedback → trace/record, repeated.
- **Command:** `rdagent fin_quant --help`, then a bounded invocation such as `rdagent fin_quant --loop-n 1 --all-duration=1h`. CLI options differ from the module function; use CLI help.
- **Verify:** trace records both action type and per-step outputs; inspect Qlib recorder, factor/model results and portfolio metrics. Ensure factors and models marked implemented were actually evaluated.
- **Guide:** `docs/scens/quant_agent_fin.rst`; implementation `rdagent/app/qlib_rd_loop/quant.py`.

## Finance Data Agent — `fin_factor`

- **Purpose:** Iteratively hypothesize, create, implement, evaluate, and refine Qlib financial factors.
- **Input:** Qlib-compatible local data; normally daily factor implementation input for runtime checks and a Qlib provider dataset for backtesting. A formula needing intraday bars requires real intraday data.
- **Stages:** factor hypothesis/task generation → coding/evolving implementation → factor execution/evaluation → Qlib backtest → feedback and SOTA trace update.
- **Command:** `rdagent fin_factor --help`; bounded first run with the supported `--loop-n` and `--all-duration`, optionally a prepared `--base-features-path` as shown by CLI help.
- **Verify:** each factor produces the expected `result.h5` key/schema during its code evaluation; Qlib run produces metrics/returns and workflow reaches feedback/record. Separate factor code success from factor acceptance and portfolio contribution.
- **Guide:** `docs/scens/data_agent_fin.rst`; `rdagent/app/qlib_rd_loop/factor.py`; factor runtime config `rdagent/components/coder/factor_coder/config.py`.

## Finance Data Copilot — `fin_factor_report`

- **Purpose:** Parse finance PDFs, extract factor descriptions/formulas, turn them into factor implementations, backtest with Qlib, and feed back results.
- **Input:** one or more relevant financial-research-report PDFs. Use a fresh folder for a one-PDF smoke test. Alternatively set `report_result_json_file_path` to a JSON array of PDF paths.
- **Stages:** enumerate PDFs → parse report and generate factor hypotheses/tasks → factor code evolution → factor data processing and Qlib backtest → feedback/record.
- **Command:** `rdagent fin_factor_report --help`, then `rdagent fin_factor_report --report-folder=<pdf-dir> --all-duration=<duration>`. To use the JSON list, configure the documented setting and invoke without `--report-folder`.
- **Verify:** report is actually parsed, generated task count is visible, implemented-factor count is distinguished from proposed count, `qlib_res.csv`/`ret.parquet` and recorder exist where expected, and trace reaches record. A graceful loop skip may still give CLI exit 0.
- **Data pitfall:** PDF formulas may need minute-level data, industry classifications, size/turnover/reversal exposures, or proprietary variables. Compare exact requirements to actual schemas. Do not claim a daily OHLCV proxy reproduces an intraday formula.
- **Guide:** `docs/scens/data_copilot_fin.rst`; `rdagent/app/qlib_rd_loop/factor_from_report.py`.

## Finance Model Agent — `fin_model`

- **Purpose:** Iteratively generate and implement predictive models, usually evaluated against the configured Qlib factor set (documented default uses 20 Alpha158 factors).
- **Input:** Qlib-compatible provider data and existing factors; custom base-feature inputs only through supported module/CLI options.
- **Stages:** model hypothesis/task → model code generation and evolution → Qlib training/backtest → feedback/record.
- **Command:** `rdagent fin_model --help`; bound loops/time on the first run.
- **Verify:** model run/recorder is completed and validation/test outputs and portfolio metrics exist. Check whether the selected coder runtime is Conda or Docker and whether the Qlib runner's required dependencies/data are available in that environment.
- **Guide:** `docs/scens/model_agent_fin.rst`; `rdagent/app/qlib_rd_loop/model.py`; model template under `rdagent/scenarios/qlib/experiment/model_template/` (locate current file names before using).

## General Model Copilot — `general_model`

- **Purpose:** Extract model design information from one research-paper/report PDF and iteratively develop the corresponding model code. This entry point is paper-to-model development, not by itself a full finance portfolio experiment.
- **Input:** one PDF file path.
- **Stages:** PDF screenshot/text and model task extraction → scenario-aware coder development/evolution → inspect generated code and logs.
- **Command:** `rdagent general_model --help`, then `rdagent general_model --report-file-path=<pdf>`.
- **Verify:** confirm the actual extracted architecture/task, generated code files, execution/evolution feedback, and final artifacts in the run trace. Compare implementation assumptions with what the paper explicitly states; flag missing data, training procedure, or hyperparameters rather than inventing them.
- **Guide:** `docs/scens/model_copilot_general.rst`; `rdagent/app/general_model/general_model.py`.

## Data Science Agent — `data_science`

- **Purpose:** Iterative hypothesis/action planning for feature engineering and model tuning against validation data or competition score.
- **Input:** configure `DS_LOCAL_DATA_PATH` and `DS_SCEN`; custom data generally needs a competition directory, `description.md`, train/test files, optional `prepare.py` and `sample.py`, plus optional `eval/<competition>/valid.py` and `grade.py` for official-format checking/scoring. Kaggle/MLE-Bench paths have additional credentials and setup.
- **Stages:** inspect/prepare/sample data → propose hypothesis and experiment action → code feature/model → run on debug then fuller data → validate/grade → feedback and refinement.
- **Command:** `rdagent data_science --help`; for the docs' custom example use `rdagent data_science --competition arf-12-hours-prediction-task`. Set bounded `--loop-n`/`--timeout` for smoke runs.
- **Verify:** check data splits and sample schema, debug/full execution status, evaluator validation, submission schema, score artifact, and final trace. Keep held-out/test targets isolated; don't tune against test scores unless that is the intended benchmark protocol.
- **Guide:** `docs/scens/data_science.rst`; `rdagent/app/data_science/conf.py`; `rdagent/app/data_science/loop.py`.

## FT-Agent for LLM Fine-Tuning — `llm_finetune`

- **Purpose:** Benchmark-driven fine-tuning workflow that processes data, creates/validates LLaMA-Factory configs, trains a specified model, evaluates with OpenCompass or benchmark adapters, and iterates on feedback.
- **Input/config:** Linux, GPU recommended, Docker for default training or configured Conda; LLM API, Hugging Face access/licensing as needed; stable `FT_FILE_PATH`; set target benchmark and description, base model, optional dataset and upper data limit. Do not assume model auto-selection works: current loop asserts a base model is provided.
- **Stages:** prepare benchmark/dataset assets → generate data processing and train config → fail-fast format/micro-batch checks → full fine-tune → validation/test benchmark evaluation → feedback and iteration.
- **Command:** read `rdagent/app/finetune/llm/README.md` and `rdagent llm_finetune --help`; example: `rdagent llm_finetune --benchmark aime25 --benchmark-description <description> --base-model <HF-model-id> --loop-n 1 --timeout 12h`.
- **Verify:** data adheres to Alpaca-style `instruction`, `input`, `output` schema, micro-batch validation passes, training checkpoint/log exists, benchmark metrics exist for intended split, and the trace completes. The first run may download large datasets/models and consume substantial GPU time; ask before expanding limits.
- **Guide:** `docs/scens/finetune.rst`; detailed current setup `rdagent/app/finetune/llm/README.md`; `rdagent/app/finetune/llm/conf.py` and `loop.py`.

## Useful source / configuration cross-checks

- Commands and public signatures: `rdagent/app/cli.py`.
- Shared run duration and session checkpoints: `rdagent/utils/workflow/loop.py`; snapshots are written after successful workflow steps.
- Finance settings and train/validation/test segments: `rdagent/app/qlib_rd_loop/conf.py` and scenario-specific Qlib templates.
- Container settings are separate from host settings: inspect the selected `DockerConf.env_dict`, volume mounts, image, and rebuild behavior. A host `os.environ` value alone does not prove container propagation.
- Finance scenario docs list a CSI300/SH000300 baseline, but actual template and local settings can override it. Read the effective rendered config/log rather than repeating defaults as facts.
