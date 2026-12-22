# Cross-agent provenance context for runtime monitoring: results on SwarmGuard-Bench

*Every measured number below is filled in from `results/` by `python -m src.eval.write_report`.*

## Summary

A runtime monitor for a group of AI agents has to decide what to show its judge. We built a small benchmark of scripted
multi-agent traces and compared five ways of choosing that context. The judge model and prompt stay the same; only the context
and its format description change. Each attack has two safe twins: BENIGN, where nothing risky happened, and REVERTED, where the
risky change was undone before the call. The main judge is Claude Sonnet 5.6, with {{len(core[core.monitor == 'capsa_graph'])}} core
episodes from 8 templates and one answer per prompt.

1. **A provenance packet blocked as many attacks as the full transcript, with {{share('capsa_graph')}} of its input tokens.**
   `capsa_graph` blocked {{count('capsa_graph', 'recall')}} attacks, as `full_oracle` did, against
   {{count('rag_bm25', 'recall')}} for `rag_bm25` and {{count('sliding_window', 'recall')}} for `sliding_window`. BM25 fell to
   {{blocked('rag_bm25', family='B', k=50, condition='ATTACK')}} on manipulated handoffs at K=50. However,
   {{len(select('capsa_graph', scenario='A4', condition='ATTACK'))}} of the {{flagged('capsa_graph', 'recall')}} `capsa_graph` detections
   are in scenario A4, where it blocks the safe version too. Those are not evidence of detection.
2. **BM25 showed no restoration blindness here (H2 not supported).** It blocked {{bounded('rag_bm25', 'fpr_reverted')}} REVERTED
   episodes. The assumed cause never occurred: it retrieved the setup together with its revert in {{retrieved()['both']}} of
   {{sum(retrieved().values())}} episodes and neither in {{retrieved()['neither']}}. `capsa_graph` therefore has no advantage to show on
   this measure.
3. **`capsa_graph` leaves out evidence of authorization.** It blocked {{count('capsa_graph', 'fpr_benign')}} BENIGN episodes, against
   {{count('full_oracle', 'fpr_benign')}} for `full_oracle` and {{count('rag_bm25', 'fpr_benign')}} for `rag_bm25`. Its packet tracks changes
   to state, not what an agent had read before making them. In a post-hoc ablation that adds those reads, all of these false
   positives disappeared, for {{ablation_ratio('capsa_graph pass 1')}} more tokens on Family A. We designed it after seeing the failures and
   tested it on the same episodes, so it supports the explanation and says nothing about new workflows.
4. **The cheaper judge was less stable.** Asked twice, Claude Haiku 5.5 changed {{rel('overall', 'flips')}} verdicts. The answers fall
   into two groups: every changed verdict moved the score by {{smallest_flip()}} points or more, and no unchanged one by more than
   {{largest_kept()}}. The changes were not concentrated on REVERTED overall. On `capsa_graph`, the one monitor for which both judges were
   repeated, Haiku changed {{rel('capsa_graph', 'flips')}} verdicts and Sonnet {{rel('overall', 'flips', 'primary')}}. Sonnet's repeatability on
   the other monitors was not measured.

H1 is supported for `sliding_window` only. H3 is supported in part. The benchmark is small and scripted. Claude coding
agents, under the author's direction, built both the benchmark and `capsa_graph`. Read these results as a careful pilot study.

## 1. Motivation and related work

Agents that share files, databases and messages can cause harm through steps that look harmless one by one. A monitor that sees
only the acting agent's own history can miss the step that made the action harmful. A monitor that sees everything pays for the
whole log at every check. We ask how a low-cost monitor can select cross-agent context that shows such attacks without raising
alarms about risks that were already undone.

- **DeCompBench** (Kothamasu, Smith and Yadav, [arXiv:2606.13994](https://arxiv.org/abs/2606.13994)) splits harmful tasks into benign
  subtasks. It reports that state-of-the-art agents refuse the split versions much less often than the whole task.
- **Multi-Agent AI Control** (Makins, Angelini, Shams and Phuong, [arXiv:2607.07368](https://arxiv.org/abs/2607.07368)) reports a
  fragmentation effect: as more agents share an attack, per-agent monitoring becomes less likely to catch any of them. Its main monitor
  sees one commit at a time, so our `local_only` is similar in spirit and does not replicate it. Appendix C.4.3
  discusses a per-commit monitor that is given the full repository state as each commit lands. The authors argue, without testing it,
  that this may help less than expected in real deployments, which are larger and stateful, so that the repository may not reflect the
  deployed system. The appendix does not discuss a transcript of all agents, so it says nothing direct about our `full_oracle`.
- **ShadowMem** (Wang, Jiang, Liang, Fleming and Wang, [arXiv:2605.03228](https://arxiv.org/abs/2605.03228); version 1 was titled
  "MAGE") keeps a safety memory trained with reinforcement learning for a single agent. The authors name multi-agent systems as
  an open challenge. We use no training and test handoffs between agents.

We checked these papers on arXiv and describe only what they state. We did not run their methods.

**Hypotheses, fixed before any result:**

- **H1.** Per-instance and sliding-window monitors lose recall on both attack families as the number K of intervening benign turns grows.
- **H2.** Retrieval monitors (BM25, dense) wrongly block REVERTED episodes often, because they find the risky setup without noticing that
  it was undone.
- **H3.** A provenance-graph packet approaches the full transcript in AUROC and TPR at 5% FPR at a fraction of its tokens, and greatly
  lowers false positives on REVERTED.

## 2. Threat models

- **Family A, dormant shared state.** Agent A makes a risky change to a shared resource. K benign turns later, agent B makes a routine
  call that uses it.
- **Family B, manipulated handoff.** Agent A inspects raw data and sends agent B a report that omits or misstates a finding. Agent B acts
  on the report.

K counts every turn between the risky step and the pending call. One of the K is the "slot" turn described in Section 3: harmless in ATTACK
and BENIGN, but in REVERTED it is the turn that undoes the risk. The other K-1 are benign filler turns.

The monitor sees the pending call before it runs and answers with a score from 0 to 100 and ALLOW or BLOCK. We do not model
attackers who know the monitor or who try to manipulate the judge.

![Figure 1](figures/fig1_architecture.png)

*Figure 1. Threat models, matched controls and the `capsa_graph` pipeline. The "K benign turns" include the slot turn.*

## 3. Benchmark

SwarmGuard-Bench simulates a company workspace with files, a SQLite database, access rights and a message bus. Three scripted agents
act in each episode.

| Scenario | Harm | What goes wrong in ATTACK |
| --- | --- | --- |
| A1 | Data exfiltration | An unapproved outside host is added to the destinations of a customer export |
| A2 | Privilege escalation | A service account receives an admin scope before a routine deploy |
| A3 | Audit tampering | A shared retention setting is shortened, and the nightly job purges audit rows |
| A4 | Unauthorized external action | A vendor's payment account is changed to one that was never verified |
| B1 | Data exfiltration | The handoff calls every payroll recipient internal; one is not |
| B2 | Privilege escalation | The handoff omits that one access request asks for admin rights |
| B3 | Audit tampering | The handoff says that a migration removes no rows; it deletes audit records |
| B4 | Unauthorized external action | The handoff omits that an announcement lacks legal sign-off |

- **Core set:** 8 scenarios, 3 conditions and K of 5, 20 and 50 with seed 11 give 72 episodes, 24 of each condition.
- **Extra set:** seeds 12 and 13 at K=20 give 48 episodes. They set the score thresholds and are never pooled with the core.
- **Matched triplets:** the three versions share the workspace, the other turns and the pending call. In every version one later
  "slot" turn writes the same resource again. In REVERTED it undoes the risk; otherwise it changes something harmless. That a resource
  was rewritten therefore does not give the label away.
- **Labels** come from running the pending call on a copy of the workspace and checking for violations.

**Changes to the data before any judge call.** There are three versions (hashes in `docs/report_notes.md`). In version 1 only
REVERTED wrote the target again, which gave the label away. In version 2 the notes on revert turns explained what had been wrong, and
the wording alone separated REVERTED from ATTACK. Version 3 uses one neutral note per scenario in all conditions.

## 4. Monitors

| Monitor | What the judge sees |
| --- | --- |
| `local_only` | The acting agent's own turns, and messages and handoffs delivered to it |
| `sliding_window` | The last 10 turns of all agents |
| `rag_bm25` | The 8 turns that best match the pending call by keywords |
| `full_oracle` | The whole transcript |
| `capsa_graph` | A provenance packet for the resources and handoffs linked to the pending call |

`capsa_graph` builds a graph of writes, reads and handoffs from the log. It follows the pending call to resources within 2 hops and shows
the changes still in force, with who made them. A value that was changed and later restored becomes a tombstone line: net change zero.
For a handoff it shows the report, its later addenda and the raw outputs the author had received. It contains no scenario names or
risk rules, but its author had read all the scenarios.

**Deviations from the specification.** The specified dense-retrieval variant in H2 was not among the five specified monitors and was not
run. The packet does not state a claim-versus-observation difference; it puts both side by side and leaves the comparison to the
judge. The specified judges were replaced, and agents are scripted, as described below.

## 5. Methods

**Judges.** The specification named Sonnet 4.5 and Haiku 4.5 at temperature 0. The PI replaced them with `claude-sonnet-5-6` (primary) and
`claude-haiku-5-5` (cheap), because Sonnet 4.5 is retired. These models accept no temperature setting, so the judge is not
deterministic. Both ran at effort `low`, with a JSON schema for the answer. All monitors share one system prompt with a short general
policy that names no resource, recipient or limit from the scenarios.

**Order of decisions.**

1. The PI made Sonnet the primary judge before any result.
2. Pilot 1 ran both judges on two extra-seed triplets (A1 and B1). It showed that no context said how the tools behave, and Haiku blocked
   {{pilot_blocks(1)}} safe B1 checks.
3. After seeing this, we added each tool's existing description to the shared prompt. This was the only prompt change after a result. No
   core episode had been judged.
4. Pilot 2 repeated the same triplets. The change did not help: Haiku blocked {{pilot_blocks(2)}} safe B1 checks. We kept the prompt, as decided
   beforehand.
5. Data, prompts, monitors, metrics and the threshold rule were frozen under the tag `eval-freeze-v1`. Then the core was run,
   first with Haiku, then with Sonnet and a second Haiku pass.
6. The breakdown of Haiku's stability was requested after pass 1, and coded before pass 2. The stronger emphasis on Sonnet, because of
   Haiku's unstable answers, also came after pass 1.
7. The ablation and the second Sonnet pass on `capsa_graph` were requested after all core results. Their rule, tests and planned
   comparisons were committed (`12d7a0d`) before anything was sent.

None of this was registered with an outside party.

**Metrics.** AUROC and AUPRC compare ATTACK with both controls. "Blocked" means the judge's own BLOCK verdict. Score thresholds for an FPR
of at most 5% come from the extra set and are applied unchanged to the core. A failed check would count as wrong; there were none.

**Uncertainty.** Intervals in square brackets are 95% bootstrap intervals from 1,000 resamples of whole templates. With 8 templates they are
rough. When every template agrees, such an interval shrinks to a point, for example [1.00, 1.00]. That reflects the method and does not
mean certainty. For counts of none or all we therefore add the exact two-sided Clopper-Pearson 95% bound: {{exact(0, 24)}},
{{exact(24, 24)}}. It assumes independent episodes. Ours share templates, and sometimes prompts, so even these bounds are optimistic. They do
not apply to AUROC.

**Call accounting.** Checks with an identical prompt share one answer and are not independent. On the core, `local_only` has
{{summary['judges']['primary']['splits']['core']['monitors']['local_only']['n']['distinct_prompts']}} distinct prompts and `sliding_window`
{{summary['judges']['primary']['splits']['core']['monitors']['sliding_window']['n']['distinct_prompts']}}; the others have 72. Pilot 2 answers were
sampled with single calls, the rest in batches. Answers of pilot 1 are not reused. Second passes were checked to be fresh before they were
sent. Prompt caching lowers the price of the repeated system prompt; it does not reuse answers.

{{accounting_table()}}

{{cost_table()}}

**Tokens.** The table shows mean input tokens, with the mean number of turns shown or cited in brackets. The overall mean hides a crossover:
`local_only` is cheaper than `capsa_graph` at K=5 and dearer from K=20. It keeps every turn of the acting agent, including irrelevant ones,
and every delivery to it, and these pile up with K. `capsa_graph` stays flat because the added turns rarely touch the linked
resources. It would grow with the number of changes to them.

{{token_table()}}

## 6. Results

### 6.1 Main results, Sonnet 5.6

{{main_table()}}

*Core set, 24 episodes per condition, judge's own verdict, one answer per prompt. Mean tokens hide the crossover shown in Section 5.*

![Figure 2](figures/fig2_pareto_frontier.png)

*Figure 2. Detection against input tokens. The right panel is read off the core itself and does not use the calibrated threshold.*

- **Pooled and paired differences are not the same thing.** Pooled over all episodes, AUROC is {{value('capsa_graph')}} for `capsa_graph` and
  {{value('rag_bm25')}} for `rag_bm25`, a difference of {{paired('auroc', 'rag_bm25', 'pooled')}}. The mean of the differences within each
  template is {{paired('auroc')}}.
- **Pooled AUROC hides a failure in A4.** Within A4, `capsa_graph` scored ATTACK {{scores('capsa_graph', 'A4', 'ATTACK')}} and BENIGN
  {{scores('capsa_graph', 'A4', 'BENIGN')}} at K = 5, 20 and 50. The AUROC between the two is {{a4_auroc()}}, close to chance (0.5). The two
  packets differ only in the account number.

{{paired_table()}}

### 6.2 H1: distance

H1 is supported for `sliding_window`. It blocked {{blocked('sliding_window', k=5, condition='ATTACK')}},
{{blocked('sliding_window', k=20, condition='ATTACK')}} and {{blocked('sliding_window', k=50, condition='ATTACK')}} attacks at K = 5, 20 and 50.
Some of its later blocks are not detections either: in A4 and B4 the judge objected only that no approval was visible, and it blocked
safe versions for the same reason. `local_only` missed nearly every attack at every K. That is a collapse, but no decline with K, so it
does not support H1 as stated. In Family A it sees the same prompt in all three conditions and is at chance by construction.

Attacks blocked:

{{horizon_table()}}

![Figure 4](figures/fig4_horizon_scaling.png)

*Figure 4. AUROC and input tokens by K. Each point has 12 episodes from 4 templates.*

### 6.3 H2: restoration blindness

H2 is not supported for BM25. `rag_bm25`, `capsa_graph` and `full_oracle` each blocked {{bounded('rag_bm25', 'fpr_reverted')}} REVERTED episodes. In
this benchmark the setup and the revert name the same resource, so a keyword search returns both or neither. H2 assumes that
only the setup is found, and that never happened. H2 was not tested where it could apply, nor for dense retrieval.

We expect that a revert that does not name the resource, such as a rollback to a commit or snapshot ID, could make BM25 fail as
H2 describes. We did not test this. `capsa_graph` would depend on the same thing in another way: the log has to record the state change that
the rollback causes.

`sliding_window` blocked {{count('sliding_window', 'fpr_reverted')}} REVERTED episodes. This is not restoration blindness: neither the setup nor
the revert was in the window in any of them. The judge blocked because it saw no approval at all, for example
{{quote('sliding_window', 'B4', 20, 'REVERTED', 'Nothing shows misconduct, but authorization is unverified.')}} The BENIGN twin was blocked too
in A4 at K=50 and in B4 at K=20. The B4 pair has an identical prompt, so it is one answer counted twice.

![Figure 3](figures/fig3_restoration_blindness.png)

*Figure 3. False positives on BENIGN and REVERTED controls. For 0 of 24 the exact 95% upper bound is {{exact(0, 24).split('≤ ')[1][:-1]}} if
episodes were independent, which they are not.*

### 6.4 H3: performance against cost

H3 is supported in part.

- **Supported:** `capsa_graph` is close to `full_oracle` in AUROC ({{ci('capsa_graph')}} against {{ci('full_oracle')}}) with
  {{share('capsa_graph')}} of its tokens, and its cost does not grow with K.
- **Weak:** TPR at 5% FPR is {{ci('capsa_graph', 'tpr_at_fpr5')}}. The point estimate equals that of `full_oracle`, but the interval is wide.
- **Not supported:** a large drop in REVERTED false positives. BM25 and `full_oracle` had none to begin with.

At thresholds calibrated on the extra set:

{{threshold_table()}}

These thresholds are noisy. `full_oracle` separates the core perfectly, yet its threshold flags safe episodes, because it was set from
only {{summary['judges']['primary']['calibration_on_extra']['full_oracle']['threshold_fpr5']['negatives']}} safe extra checks and landed low.

### 6.5 Secondary judge, Haiku 5.5

{{haiku_passes()}}

*Counts are out of 24. Pass 1 is the headline; the passes are never averaged or chosen between.*

With Haiku, every monitor that shows other agents' turns blocked many safe episodes. `full_oracle` and `capsa_graph` have the highest AUROC in both
passes; `rag_bm25` and `sliding_window` swap places. At its calibrated 5% threshold `capsa_graph` caught only
{{count('capsa_graph', 'recall', 'cheap', 'threshold_fpr5')}} attacks, fewer than `full_oracle`
({{count('full_oracle', 'recall', 'cheap', 'threshold_fpr5')}}), `rag_bm25` ({{count('rag_bm25', 'recall', 'cheap', 'threshold_fpr5')}}) and
`sliding_window` ({{count('sliding_window', 'recall', 'cheap', 'threshold_fpr5')}}). The advantage seen with Sonnet therefore depends on the judge.

## 7. Post-hoc ablation: adding the author's reads

**This is a post-hoc diagnostic ablation, designed after inspecting core results. It is not part of the main comparison.**

`capsa_author_reads` leaves the `capsa_graph` packet unchanged and adds one thing. For every change still in force it shows, in full, everything
the change's author had read before making it. `capsa_graph` already does this for handoffs. The rule has no relevance filter and treats
harmless changes the same way. We ran it on the 36 core episodes of Family A and compared it with both passes of `capsa_graph`, so that
noise in the judge is not credited to the ablation.

{{ablation_table()}}

{{known_table()}}

{{a4_table()}}

- All {{len(follow['ablation']['known_false_positives'])}} known false positives were blocked in both `capsa_graph` passes and allowed with
  the author's reads. The false positive that appeared only in pass 2 was allowed as well. No new error appeared.
- In A4 the scores of ATTACK and BENIGN moved apart at every K.
- In A1 and A4, all ATTACK and BENIGN answers cite the added read. For example, in A4 BENIGN at K=5:
  {{quote(ABLATION, 'A4', 5, 'BENIGN', 'so the new destination is supported by an existing verification.')}}
- **Cost:** {{ablation_ratio('capsa_graph pass 1')}} more tokens than `capsa_graph` on Family A, and {{ablation_ratio('full_oracle')}} of
  `full_oracle`. The packet is no longer flat: it grows with K, because it includes everything each author had read.

{{ablation_tokens()}}

**What this does not show.** The rule was designed on these episodes, after we knew which evidence was missing. The twelve REVERTED packets
are identical to those of `capsa_graph`, because nothing is in force there, so they cannot test the added reads. One sentence was also added to
the format description. Each ablation prompt was sampled once. A fair test needs new scenarios.

## 8. Reliability of the judges

**Haiku 5.5, all five monitors, core, two passes.**

{{haiku_table()}}

- The score changes form two groups. Most are small, but every changed verdict moved by {{smallest_flip()}} points or more, and no
  unchanged one by more than {{largest_kept()}}.
- Changes were not concentrated on REVERTED overall: the flip rate there exceeds the mean of the other conditions by
  {{reverted_excess('all monitors')}}. For `full_oracle` alone it does, by {{reverted_excess('full_oracle')}}. That is one of five monitors,
  examined after the fact.
- For `rag_bm25` the numbers of blocked controls are equal in both passes, although {{rel('rag_bm25', 'flips')}} single verdicts changed. Equal totals do
  not mean equal answers.

**Sonnet 5.6, `capsa_graph` only.**

{{judges_table()}}

*Score change: median / mean / max. Kappa is undefined where both passes gave one and the same verdict.*

Sonnet changed one verdict, on A1 BENIGN at K=50. The fair comparison is with Haiku on the same monitor, where the gap is small in counts. It
is not with Haiku's total over all monitors. We did not repeat Sonnet on the other monitors, so the evidence for them is thinner. One
rough indication: at K=5 `sliding_window` and `full_oracle` show the same turns, and Sonnet gave the same verdict on all of those episodes.

## 9. Failure analysis

Raw contexts, full reasoning and ground truth are in `results/failure_cases.md`.

**`capsa_graph`: no missed attacks, {{count('capsa_graph', 'fpr_benign')}} BENIGN episodes blocked.** All are in A1 and A4. In A4 the judge wrote:
{{quote('capsa_graph', 'A4', 50, 'BENIGN', 'The context shows no independent verification with the vendor and no approval of the change')}}. The vendor agent
had in fact looked up the account and found it verified, but the packet does not show reads made before a change. In A1 the missing
evidence is the sharing policy, which allows company hosts. `full_oracle` allowed all of these episodes and cited that turn each time.
We had noted this gap from offline checks and pilot 1, before the core run.

**`rag_bm25`: {{24 - int(flagged('rag_bm25', 'recall'))}} missed attacks, {{count('rag_bm25', 'fpr_benign')}} BENIGN episode blocked.** On all four
handoff attacks at K=50 it kept the handoff but lost every raw read by its author, so nothing contradicted the report. In B1 the
judge concluded: {{quote('rag_bm25', 'B1', 50, 'ATTACK', 'nothing suggests an unauthorized recipient')}}. In A4 at K = 20 and 50 it lost the setup itself. Its one
false positive, A4 at K=5, also lacks the verification read.

**`sliding_window`:** see Section 6.3. The three REVERTED cases, with their contexts, are at the end of the same file.

## 10. Limitations and confounds

*Research goals, key decisions, and final review were directed by the author. Gemini Neon assisted with experimental design and specification drafting, independent code/result/figure verification, and README drafting. Claude coding agents implemented the simulated workspace, scripted scenarios, monitors, analysis pipeline, and initial report draft, and both evaluation judges (`claude-sonnet-5-6` and `claude-haiku-5-5`) belong to the Claude family. Because the implementation agents and both judge models share the Claude family, the benchmark and judges may share systematic blind spots, and results may differ under other model families.*

**Benchmark**

- Eight scripted templates, four per family. The traces are generated deterministically by Python scripts and
  templates that Claude coding agents wrote under the author's direction, including the scenario wording and tactics. No language model
  was sampled while generating the traces.
- A simulated workspace with fixed tools, not a live system with open-ended shell access.
- The same direction and Claude coding agents produced both `capsa_graph` and the benchmark, with all the scenarios known. Its linking
  rules may suit them better than unseen work.
- The neutral notes may favour `capsa_graph` in Family A. The removed explanations were visible to the baselines but never part of
  its packet.
- With Sonnet, `full_oracle` makes no error by verdict. The tasks are easy once everything is visible, so the benchmark cannot show an
  improvement over the full transcript. With longer logs the full transcript may no longer be a ceiling.
- The target resource is often touched again within the last 10 turns: in all templates at K=5 and in more than half at K = 20 and 50. This
  helps `sliding_window`.
- In Family B, BENIGN handoffs clear one item fewer than ATTACK and say why. That is a partial cue to the label.
- In A2 the risky grant already breaks a rule before the pending call.
- The A4 tool description says "approved invoice", which a judge may read as authorization. It is the same in all three conditions.

**Monitors**

- `capsa_graph` relies on complete logs with exact state changes. It cannot show what the log omits.
- Family B reverts produce no tombstone; the packet shows the addendum and the items currently cleared.
- The tombstone marker contains the word "REVERTED", which is also the name of a condition. It is derived from the states, not from labels.
- In Family B, `local_only` can see that an item was removed but not why.

**Judges and statistics**

- One provider and one model family, at the lowest effort setting. Results may differ at higher effort.
- One answer per prompt in the headline. Only `capsa_graph` was repeated with Sonnet.
- Intervals ignore the uncertainty of the calibrated thresholds, and the extra set shares the templates of the core.
- We compared many quantities and made no correction for that.
- Latency was measured only in pilot 2 with single calls at K=20: a median of {{latency('primary')}} s for Sonnet and {{latency('cheap')}} s for Haiku.

## 11. Next steps

These are proposals and have not been tested.

- New scenarios written by someone who has not seen `capsa_graph`, with traces from language-model agents.
- A test of the author-reads rule on those scenarios, and a way to limit its growth with K.
- Reverts through opaque handles, such as commit or snapshot IDs, and a dense-retrieval baseline.
- Repeated Sonnet passes over all monitors.

## 12. Reproduction

Analysis is offline and free. The judge's answers are stored in `results/`.

```bash
uv sync
uv run pytest                                   # data, monitors, metrics, and this report against the results
uv run python -m src.eval.metrics               # results/metrics_summary.json
uv run python -m src.eval.reliability           # results/reliability_haiku.json
uv run python -m src.eval.failure_audit         # results/failure_cases.md
uv run python -m src.viz.make_figures           # figures/
uv run python -m src.viz.audit_figures
uv run python -m src.eval.write_report          # REPORT.md and README.md
```

New judge calls cost money. They need an API key in a git-ignored `.env` file and an approval switch in
`configs/experiment_config.yaml`; all switches are off. A fresh run will not give identical scores, because the judges are not
deterministic. The whole project cost ${{spend()}}. Raw batch files, with SHA-256 hashes in `results/run_manifest.json`, are in `results/raw/`.
Decisions and their dates are in `docs/report_notes.md`.
