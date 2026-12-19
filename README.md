# Tencent ADP — SWT-Bench Verified test generation agent

Submission artifacts and the reproduction framework for the method **Tencent ADP** on
SWT-Bench Verified (433 instances). Project homepage: https://adp.tencent.com

## Result

| metric | value |
| --- | --- |
| resolved | 392 / 433 = 90.53% |
| mean coverage | 0.7918 |
| mean coverage delta | 0.7233 |
| unresolved / error | 41 / 0 |

## Contents

| path | content |
| --- | --- |
| predictions-tencent-adp.jsonl | submitted predictions, one line per instance, method name Tencent ADP |
| repro/ | reproduction framework: evaluation harness, generation and selection pipeline, agent skill, public datasets |

## Reproduction

See repro/README.md for the environment, the three steps (generation, selection, official
evaluation) and the notes on the harness diff.

## Artifacts distributed separately

The full inference traces and the submission bundle are not stored in this repository. They are
shared with the SWT-Bench maintainers on request.

The submitted predictions differ from the evaluated file only in the model_name_or_path field.
Generation and probe selection never read the reference fix, the golden test patch, the hints
or the official test lists.

## Notes

- The harness under repro/benchmark/swt-bench/work/upstream/ is a fork of logic-star-ai/swt-bench
  (MIT). Our local diff is in repro/harness.diff.
- Machine-specific values (absolute paths, the internal model alias and the internal model
  gateway host) are removed from the published code and come from environment variables.
