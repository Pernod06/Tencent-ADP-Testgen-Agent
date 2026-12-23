# Tencent ADP — SWT-Bench Verified test generation agent

Submission artifacts and the reproduction framework for the method **Tencent ADP** on
SWT-Bench Verified (433 instances). Project homepage: https://adp.tencent.com

## Result

| metric | value |
| --- | --- |
| resolved | 401 / 433 = 92.61% |
| mean coverage | 0.8108 |
| mean coverage delta | 0.7358 |
| unresolved / error | 32 / 0 |

## Contents

| path | content |
| --- | --- |
| predictions-tencent-adp.jsonl | submitted predictions, one line per instance, method name Tencent ADP |
| repro/ | reproduction framework: evaluation harness, generation and selection pipeline, agent skill, public datasets |
| swt-bench-verified-tencent-adp-traces.zip | full inference traces for all 433 instances, redacted, 60.0 MB |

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
| sha256 | 3f68bd7be977c0cf9d7e84e748a8503625c90056771907e0a02d01814c7a861b |
| size | 60.0 MB |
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

- The run behind these artifacts is the third full run of the method. Generation used the main
  pass plus a parallel pass for 25 sympy instances and a retry pass for 12 instances, and probe
  selection and official evaluation were streamed while generation was still running. The
  archive README documents both.
- Every agent container starts only after the checkout is detached at base_commit and all refs,
  reflogs and unreachable objects are pruned, and generation fails closed when the container
  cannot start.
- The harness under repro/benchmark/swt-bench/work/upstream/ is a fork of logic-star-ai/swt-bench
  (MIT). Our local diff is in repro/harness.diff.
- Machine-specific values (absolute paths, the internal model alias and the internal model
  gateway host) are removed from the published code and come from environment variables.
- The predictions and traces of the earlier 90.53% run stay in the git history.
