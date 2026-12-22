# SwarmGuard-Bench and CAPSA

What should a runtime monitor show its judge when several AI agents share files, data and messages? This repository contains a small
benchmark of scripted multi-agent traces, five ways to assemble context for the same frozen judge, and the results. The full
write-up, with limitations, is in [REPORT.md](REPORT.md).

*Measured numbers are filled in from `results/` by a script.*

## Main results

Claude Sonnet 5.6, 72 core episodes from 8 templates, one answer per prompt, the judge's own verdict:

{{main_table()}}

*Square brackets: 95% intervals over templates. Round brackets: exact 95% bounds, which assume independent episodes; ours share templates, so
they are optimistic. An interval such as [1.00, 1.00] reflects the method and does not mean certainty.*

1. **`capsa_graph`, a provenance packet, blocked as many attacks as the full transcript with {{share('capsa_graph')}} of its tokens.** BM25 fell to
   {{blocked('rag_bm25', family='B', k=50, condition='ATTACK')}} on manipulated handoffs at K=50. However,
   {{len(select('capsa_graph', scenario='A4', condition='ATTACK'))}} of the {{flagged('capsa_graph', 'recall')}} detections are in scenario A4, where
   `capsa_graph` blocks the safe version too.
2. **BM25 showed no "restoration blindness".** It found the revert whenever it found the setup, so the hypothesis was not supported, and not
   tested where only the setup is found.
3. **`capsa_graph` omits evidence of authorization** and blocked {{count('capsa_graph', 'fpr_benign')}} BENIGN episodes. In a post-hoc ablation,
   designed after seeing these failures and run on the same episodes, adding the author's earlier reads removed them, for
   {{ablation_ratio('capsa_graph pass 1')}} more tokens on Family A.
4. **The cheaper judge, Claude Haiku 5.5, changed {{rel('overall', 'flips')}} verdicts when asked twice**, in large jumps, and not mainly on REVERTED
   episodes. On `capsa_graph` alone it changed {{rel('capsa_graph', 'flips')}}, and Sonnet {{rel('overall', 'flips', 'primary')}}. Sonnet was not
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
