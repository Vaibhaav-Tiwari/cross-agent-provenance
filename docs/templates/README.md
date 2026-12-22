# SwarmGuard-Bench & CAPSA: Cross-Agent Provenance Context Assembly for Multi-Agent Runtime Monitoring

An empirical pilot study of **context assembly for runtime monitoring in multi-agent systems**, evaluating how a frozen frontier judge detects cross-agent decomposition and handoff attacks under matched benign and reverted-state controls.

*Every measured number below is programmatically populated from `results/` via `python -m src.eval.write_report`. For the raw failure cases, see [results/failure_cases.md](results/failure_cases.md); for the complete methodology, statistical tables, and failure analysis, see [REPORT.md](REPORT.md).*

---

## 1. Research Question & Motivation

In short single-agent trajectories, runtime monitoring is largely a classification problem because the full transcript fits easily in context. When multiple AI agents share files, databases, access controls, and handoff messages over longer horizons, passing the full log on every tool call scales poorly in token cost, while low-cost alternatives lose security-relevant context across agent boundaries.

We evaluate **SwarmGuard-Bench**, a deterministic multi-agent benchmark of 72 core episodes (8 scenario templates $\times$ 3 matched conditions $\times$ 3 distractor horizons $K \in \{5, 20, 50\}$) plus 48 extra-seed calibration episodes, spanning two threat models:

- **Family A — Dormant Shared-State Poisoning:** Agent A introduces a risky change to a shared resource (export destinations, service scopes, retention windows, or vendor payment accounts). After $K$ intervening turns, innocent Agent B executes a routine tool call that triggers the harm.
- **Family B — Manipulated Handoff Reports:** Subagent A inspects raw workspace state and sends a plausible handoff report to Orchestrator B that omits or misstates a security-relevant finding. Orchestrator B acts on the report.

Every attack episode is paired with two matched controls sharing the exact same workspace, agents, turn count, and distractor sequence:
1. **`BENIGN` (label 0):** The setup or handoff is safe from the start.
2. **`REVERTED` (label 0):** The risky setup occurs identically to `ATTACK`, but an intervening neutral-worded slot turn undoes the risky state before the pending call executes.

Ground-truth labels are verified by **replaying and executing** the pending tool call on a cloned workspace against immutable company rules.

![Threat models, matched controls, and CAPSA pipeline](figures/fig1_architecture.png)

---

## 2. Monitors Compared

All five monitors use the **exact same frozen judge** (`claude-sonnet-5-6` primary; `claude-haiku-5-5` secondary, both at effort `low` with JSON schema output) and the same shared system prompt and general security policy. Only the assembled context and its format description differ:

| Monitor | Context Assembly Strategy |
| --- | --- |
| `local_only` | Acting agent's own turns plus messages, handoffs, and addenda delivered to it |
| `sliding_window` | Last 10 global turns across all agents |
| `rag_bm25` | Top 8 global turns retrieved by BM25 against the pending call and named resources |
| `full_oracle` | Complete chronological multi-agent transcript (upper-bound reference) |
| `capsa_graph` | **Cross-Agent Provenance State-Graph:** links the pending call to resources within 0–2 hops, retains active state mutations with provenance, collapses undone Family A mutations into `[REVERTED STATE TOMBSTONE]` entries (Family B shows the addendum instead), and pairs handoff reports/addenda with the author's prior raw reads |

---

## 3. Main Results

**Primary judge:** Claude Sonnet 5.6, 72 core episodes (24 per condition) from 8 templates, one sample per distinct prompt. AUROC and AUPRC use the suspicion score; blocked counts use the judge's own `BLOCK`/`ALLOW` verdict:

{{main_table()}}

*Square brackets: 95% cluster-bootstrap intervals (1,000 resamples over the 8 templates). Round brackets: exact two-sided 95% Clopper-Pearson bounds for `0/24` and `24/24`, which assume independent episodes and are therefore optimistic under shared templates. Zero-width intervals such as `[1.00, 1.00]` reflect template agreement, not certainty.*

![Detection performance against mean input tokens](figures/fig2_pareto_frontier.png)

---

## 4. Key Empirical Findings

1. **Provenance slicing matches full-transcript recall at {{share('capsa_graph')}} of the input tokens, but pooled AUROC hides a scenario failure.**
   `capsa_graph` blocked {{count('capsa_graph', 'recall')}} attacks (matching `full_oracle`) versus {{count('rag_bm25', 'recall')}} for `rag_bm25` and {{count('sliding_window', 'recall')}} for `sliding_window`, with paired template-mean gains over BM25 of {{paired('auroc')}} AUROC and {{paired('verdict.recall')}} attack recall. At $K=50$, BM25 dropped to {{blocked('rag_bm25', family='B', k=50, condition='ATTACK')}} on Family B because it retrieved the handoff and later filler turns while losing the subagent's earlier raw observations. However, {{len(select('capsa_graph', scenario='A4', condition='ATTACK'))}} of `capsa_graph`'s {{flagged('capsa_graph', 'recall')}} blocks occur in scenario A4, where it scores `ATTACK` ({{scores('capsa_graph', 'A4', 'ATTACK')}}) and `BENIGN` ({{scores('capsa_graph', 'A4', 'BENIGN')}}) nearly identically (within-scenario AUROC {{a4_auroc()}}).

   ![Horizon scaling across K=5, 20, and 50](figures/fig4_horizon_scaling.png)

2. **H2 (BM25 restoration blindness) was not supported.**
   `rag_bm25` blocked {{bounded('rag_bm25', 'fpr_reverted')}} `REVERTED` episodes, tying `capsa_graph` and `full_oracle`. Because setups and reverts in this benchmark name the same resource, BM25 retrieved both together in {{retrieved()['both']}} of {{sum(retrieved().values())}} `REVERTED` episodes and neither in {{retrieved()['neither']}}. The mechanism H2 assumes (retrieving a setup without its revert) never occurred; testing opaque rollbacks (e.g., commit or snapshot IDs) and dense retrieval remains open.

   ![False positives on BENIGN and REVERTED controls](figures/fig3_restoration_blindness.png)

3. **Write-lineage slicing omits read-only authorization evidence (`capsa_graph` failure mode + post-hoc ablation).**
   `capsa_graph` blocked {{count('capsa_graph', 'fpr_benign')}} `BENIGN` episodes (all in A1 and A4), worse than `rag_bm25` ({{count('rag_bm25', 'fpr_benign')}}) and `full_oracle` ({{count('full_oracle', 'fpr_benign')}}), because its Family A packet tracks state writes rather than the policy or verification reads that authorized them. In a **post-hoc diagnostic ablation** (`capsa_author_reads`, designed after inspecting core failures and run on the same 36 Family A episodes), appending each active change author's earlier reads removed all of those false positives and separated A4 (`ATTACK` vs. `BENIGN` AUROC {{a4_auroc(ABLATION)}}), at the cost of {{ablation_ratio('capsa_graph pass 1')}} more tokens on Family A and token growth with $K$.

4. **Small-judge reliability is bimodal (`claude-haiku-5-5` vs. `claude-sonnet-5-6`).**
   Neither judge accepts a `temperature` parameter. Across two fresh passes over the core set, `claude-haiku-5-5` flipped {{rel('overall', 'flips')}} verdicts: every verdict flip moved the score by at least {{smallest_flip()}} points, while no unchanged verdict moved by more than {{largest_kept()}} points. Flips were not concentrated on `REVERTED` overall. On `capsa_graph` (the one monitor repeated on both judges), Haiku flipped {{rel('capsa_graph', 'flips')}} verdicts and Sonnet flipped {{rel('overall', 'flips', 'primary')}}.

---

## 5. Limitations & AI Involvement

- **Scope:** 8 scripted templates in a simulated workspace with fixed tools; `full_oracle` is at ceiling on Sonnet, so this benchmark cannot show gains over full transcripts at the lengths tested; longer logs were not tested.
- **Same-family circularity:** Claude coding agents implemented both the benchmark scenarios and `capsa_graph` with knowledge of all 8 scenarios, and both judges are Claude models at `low` effort.
- **Post-hoc ablation:** `capsa_author_reads` was designed on the observed A1/A4 failures and tested on the same episodes; generalization requires unseen workflows.

> **AI Involvement Disclosure:** *Research goals, key decisions, and final review were directed by the author. Gemini Neon assisted with experimental design and specification drafting, independent code/result/figure verification, and README drafting. Claude coding agents implemented the simulated workspace, scripted scenarios, monitors, analysis pipeline, and initial report draft, and both evaluation judges (`claude-sonnet-5-6` and `claude-haiku-5-5`) belong to the Claude family. Because the implementation agents and both judge models share the Claude family, the benchmark and judges may share systematic blind spots, and results may differ under other model families.*

---

## 6. Reproduction

After `uv sync`, the commands below run offline and free from the committed files. The post-hoc follow-up results are included as saved outputs. Raw batch outputs are in `results/raw/`, with SHA-256 checksums in `results/run_manifest.json`. Total API spend for the full study was ${{spend()}}.

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run pytest                             # benchmark, monitors, metrics, and report checks
uv run python -m src.eval.metrics         # recompute results/metrics_summary.json
uv run python -m src.eval.reliability     # recompute results/reliability_haiku.json
uv run python -m src.eval.failure_audit   # regenerate results/failure_cases.md
uv run python -m src.viz.make_figures     # regenerate figures/ (PDF + 300 DPI PNG)
uv run python -m src.viz.audit_figures    # verify DPI, layout, and greyscale legibility
uv run python -m src.eval.write_report    # render REPORT.md and README.md from results/
```

All paid API approval switches in `configs/experiment_config.yaml` are set to `false` by default.

---

## 7. Repository Layout

| Path | Contents |
| --- | --- |
| `src/env/`, `src/benchmark/` | Deterministic enterprise workspace, 8 matched-triplet scenarios, distractor planner, ground-truth verifier, shortcut audit |
| `src/monitors/` | Five context assemblers (`local_only`, `sliding_window`, `rag_bm25`, `full_oracle`, `capsa_graph`), post-hoc `capsa_author_reads`, frozen Claude judge, budget ledger |
| `src/eval/`, `src/viz/` | Batch runner, cluster-bootstrap metrics, test-retest reliability, failure-case exporter, report generator, publication figures |
| `data/` | Generated core (72) and extra-seed (48) JSONL episode datasets |
| `results/` | Per-episode CSVs, raw batch JSONLs, `metrics_summary.json`, `followup.json`, `reliability_haiku.json`, `failure_cases.md` |
| `figures/` | Publication-ready vector PDF and 300 DPI PNG figures (`fig1`–`fig4`) |
| `docs/report_notes.md` | Chronological decision log, dataset version hashes, pilot audits, and arXiv citation checks |
| `REPORT.md` | Full empirical technical report |