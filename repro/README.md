# Reproduction framework — Tencent ADP on SWT-Bench Verified

Everything needed to rerun the method that produced the submitted predictions: the evaluation
harness, the generation and selection pipeline, and the skill given to the agent.

## Layout

| path | content |
| --- | --- |
| benchmark/swt-bench/ | pipeline sources: generation, differential screening, probe selection, streaming selection and evaluation, evaluation launch |
| benchmark/swt-bench/work/upstream/ | evaluation harness, fork of logic-star-ai/swt-bench at commit be12d4c with our local diff applied (MIT, see LICENSE inside) |
| benchmark/swt-bench/work/official-verified-eval.json | public SWT-Bench Verified split used for selection and evaluation |
| benchmark/swt-bench/work/verified-zsp.parquet | public SWT-Bench Verified ZeroShotPlus parquet, runtime metadata for the instance containers |
| skill/ | the contract-driven test generation skill handed to the agent |
| harness.diff | our local diff against the harness base commit |

The pipeline resolves the harness at work/upstream relative to its own directory, so keep this
layout when cloning.

## Environment

- Docker reachable through DOCKER_HOST. The vfs storage driver works but is slow. The run used
  SWT_CONTAINER_NETWORK=host so containers can reach the package index.
- Python dependencies of the harness are pinned in work/upstream/pyproject.toml and uv.lock.
  The pipeline additionally needs pyarrow and unidiff.
- Agent credentials through CODEBUDDY_API_KEY or CODEBUDDY_AUTH_TOKEN. The model alias is not
  published; pass it through SWT_GEN_MODEL.

## Steps

    cd benchmark/swt-bench
    export DOCKER_HOST=unix:///var/run/docker.sock
    export SWT_CONTAINER_NETWORK=host
    export CODEBUDDY_API_KEY=...

    export SWT_GEN_MODEL=<模型别名>

    # 1. generation: probes, candidate fix, local differential screening
    SWT_CASE_ROOT=$PWD/work/run SWT_RUN_NAME=run SWT_GEN_MODEL=$SWT_GEN_MODEL \
        SWT_WORKERS=4 python runner.py

    # 2. selection: one probe per instance
    python select_probes.py --case-root work/run --out work/predictions.jsonl \
        --model "$SWT_GEN_MODEL" --jobs 8 --model-name "Tencent ADP"

    # 3. official evaluation
    export SWT_SKIP_GOLD=1
    cd work/upstream
    PYTHONPATH=$PWD/src python -m src.main \
        --dataset_name ../official-verified-eval.json --is_swt False --split test \
        --predictions_path ../predictions.jsonl --patch_types vanilla \
        --exec_mode unit_test --compute_coverage True --max_workers 8 --timeout 1800 \
        --run_id repro

Steps 2 and 3 can also run while step 1 is still generating: stream_select_eval.py selects the
finished instances in batches and feeds them to the evaluation harness, and the final selection
pass reuses the recorded choices.

## How the method runs

1. The agent works inside the instance container with only Bash, Read, Glob, Grep, Edit and
   Write available and thinking disabled. The container starts only after the checkout is
   detached at base_commit and all refs, reflogs and unreachable objects are pruned, so the
   agent cannot reach commits after the base commit. Generation fails closed when the container
   cannot start; there is no fallback to the host.
2. It locks the behaviour contract from the issue, writes minimal probes, reproduces them on the
   original checkout and writes its own candidate fix.
3. The caller reverts production changes, reruns every probe on the original code and on the
   candidate fix, drops probes that pass before the fix or fail after it, and runs a grounding
   review against the behaviour manifest.
4. Selection keeps one probe per instance. The reference fix, the golden test patch, the hints
   and the official test lists are never read by generation or selection.

## Notes

- The published copy drops machine-specific values: the two launch scripts resolve their own
  location, and the model alias, run names and Docker socket come from environment variables.
  The original run used an internal model alias and an internal model gateway. Set
  CODEBUDDY_BASE_URL when the gateway is not the public product endpoint.
- The harness diff covers a larger Docker client timeout, a switch that skips the gold run,
  environment and test-directive fixes, and a per-run_id lock so that a streaming evaluation and
  the final pass never write the same instance log twice. Grading and log parsing are
  unmodified.
