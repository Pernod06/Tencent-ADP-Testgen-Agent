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
| swt-bench-verified-tencent-adp-traces.zip | full inference traces for all 433 instances, redacted, 59.8 MB |

## Reproduction

See repro/README.md for the environment, the three steps (generation, selection, official
evaluation) and the notes on the harness diff.

## Inference traces

swt-bench-verified-tencent-adp-traces.zip holds the agent event streams, the prompt and metadata of every generation round, the
probe sources, the behaviour manifests and the local differential runs on the original code and
on the agent's own candidate fix, plus the official evaluation reports. The README inside the
archive describes the layout and the redaction.

| item | value |
| --- | --- |
| sha256 | 4ba7225599f4840353b4ea3f6dba4dd2086e2c033e300ddb61244798ebaa7a9b |
| size | 59.8 MB |
| redaction | internal gateway host, machine paths, internal model alias, internal project names and agent session IDs replaced |

Patches, probe sources, behaviour manifests, test outputs, evaluation reports and dataset inputs
inside the archive are byte-identical to the original run. The method sources in the archive are
the same scrubbed copies as repro/.

## Submission bundle

The submission email attaches the predictions as a JSONL zip and the aggregate evaluation report.
The submitted predictions differ from the evaluated file only in the model_name_or_path field.
Generation and probe selection never read the reference fix, the golden test patch, the hints
or the official test lists.

## Notes

- The harness under repro/benchmark/swt-bench/work/upstream/ is a fork of logic-star-ai/swt-bench
  (MIT). Our local diff is in repro/harness.diff.
- Machine-specific values (absolute paths, the internal model alias and the internal model
  gateway host) are removed from the published code and come from environment variables.
