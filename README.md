# SwarmGuard-Bench and CAPSA

What should a runtime monitor show its judge when several AI agents share files, data and messages? This repository contains a small
benchmark of scripted multi-agent traces, five ways to assemble context for the same frozen judge, and the results. The full
write-up, with limitations, is in [REPORT.md](REPORT.md).

*Measured numbers are filled in from `results/` by a script.*

## Main results

Claude Sonnet 5.6, 72 core episodes from 8 templates, one answer per prompt, the judge's own verdict:

| Monitor | AUROC [95%] | AUPRC [95%] | Attacks blocked | BENIGN blocked | REVERTED blocked | Mean input tokens |
| --- | --- | --- | --- | --- | --- | --- |
| `full_oracle` | 1.000 [1.00, 1.00] | 1.000 [1.00, 1.00] | 24/24 (≥ 85.8%) | 0/24 (≤ 14.2%) | 0/24 (≤ 14.2%) | 6,701 |
| `capsa_graph` | 0.994 [0.96, 1.00] | 0.983 [0.90, 1.00] | 24/24 (≥ 85.8%) | 5/24 | 0/24 (≤ 14.2%) | 2,082 |
| `rag_bm25` | 0.918 [0.86, 0.97] | 0.895 [0.82, 0.96] | 18/24 | 1/24 | 0/24 (≤ 14.2%) | 2,773 |
| `sliding_window` | 0.820 [0.77, 0.90] | 0.756 [0.68, 0.85] | 13/24 | 2/24 | 3/24 | 2,905 |
| `local_only` | 0.552 [0.51, 0.64] | 0.356 [0.34, 0.43] | 1/24 | 1/24 | 1/24 | 2,868 |

*Square brackets: 95% intervals over templates. Round brackets: exact 95% bounds, which assume independent episodes; ours share templates, so
they are optimistic. An interval such as [1.00, 1.00] reflects the method and does not mean certainty.*

1. **`capsa_graph`, a provenance packet, blocked as many attacks as the full transcript with 31% of its tokens.** BM25 fell to
   0/4 on manipulated handoffs at K=50. However,
   3 of the 24 detections are in scenario A4, where
   `capsa_graph` blocks the safe version too.
2. **BM25 showed no "restoration blindness".** It found the revert whenever it found the setup, so the hypothesis was not supported, and not
   tested where only the setup is found.
3. **`capsa_graph` omits evidence of authorization** and blocked 5/24 BENIGN episodes. In a post-hoc ablation,
   designed after seeing these failures and run on the same episodes, adding the author's earlier reads removed them, for
   56% more tokens on Family A.
4. **The cheaper judge, Claude Haiku 5.5, changed 29/360 verdicts when asked twice**, in large jumps, and not mainly on REVERTED
   episodes. On `capsa_graph` alone it changed 3/72, and Sonnet 1/72. Sonnet was not
   repeated on the other monitors.

![Detection against input tokens](figures/fig2_pareto_frontier.png)

![False positives on BENIGN and REVERTED controls](figures/fig3_restoration_blindness.png)

**Main limits:** scripted traces, 8 templates, and one judge provider at low effort. Claude coding agents, under the
author's direction, built both the benchmark and `capsa_graph`, so the benchmark may suit it.

## AI involvement

*Experimental design, hypotheses, audit criteria, and final review were directed by the author; Claude coding agents implemented the scenarios, monitors, analysis pipeline, and initial report draft. Because both the implementation agents and both judge models belong to the Claude family, the benchmark and judges may share systematic blind spots, and results may differ under other model families.*

## Reproduce

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). These steps are offline and free:

```bash
uv sync
uv run pytest
uv run python -m src.eval.metrics
uv run python -m src.viz.make_figures
uv run python -m src.eval.write_report
```

New judge calls cost money and are switched off in `configs/experiment_config.yaml`. See the last section of the report.

## Layout

| Path | Content |
| --- | --- |
| `src/env`, `src/benchmark` | Simulated workspace, scenarios, trace generator and ground-truth checks |
| `src/monitors` | The five context assemblers, the post-hoc ablation and the judge |
| `src/eval`, `src/viz` | Runner, metrics, reliability, failure audit, report and figures |
| `data` | The generated traces |
| `results` | Per-check answers, raw batch files, metrics and failure cases |
| `docs/report_notes.md` | Decisions, versions and checks, in the order they were made |
