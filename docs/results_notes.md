## Routing changes, with reason and measured effect

Each effect is read from the `evaluate` and `examine` lines of `ledger/<product>.jsonl` (the gate
note `attempt N: passed/total checks`), from `records/model_calls.jsonl`, and from the scores in
`records/simhours_runs.json`. "Gate per attempt" lists the checks passed on each builder attempt of
the first build of the run.

| # | When (run) | Change | Reason | Measured effect |
|---|---|---|---|---|
| 1 | Halden `01a27c21`, `01a27c90` (15–16 Dec) | No model: the refund-desk template plus holdout checks; discovery by a scripted playbook | The Halden case was fully specified in the brief; plain code gives the same decision for the same facts | First-build gate 27/27 (run `01a27c21`) and 28/28 (run `01a27c90`); Halden scores 58, then 97 after template fixes between the runs |
| 2 | Contract check `01a28369` (17 Dec) | First AI path: builder `gemini:gemini-2.5-flash`, examiner `gemini:gemini-3.1-flash-lite` (a different model) | The Friday client was unknown, so the template could not be reused | Gate 4/5 on the new product, 5/5 on the change after one retry; contract-check score 88 (100 with the template) |
| 3 | Halden AI test `01a288e0` (18 Dec) | Same routes; Halden built through the AI path on purpose, as a rehearsal for an unknown client | To test the general path on a case with known answers | Gate 0/6, 2/7 and 0/6 on every attempt of its three builds; released in safe mode; score 53. This led to change 4 (a stronger examiner) |
| 4 | Larkspur `01a28dda` (19 Dec) | Examiner first route moved to `groq:openai/gpt-oss-120b`; Gemini kept as fall-back; Gemini output allowance tripled (it counts hidden thinking) | Stronger at arithmetic; Gemini answers were being cut off | Gate 0/1, 2/28 (2/27 after the examiner's review), 1/26 on all builds; the main cause was thin discovery (14 questions) and builder crashes, not the examiner; score 53 |
| 5 | Larkspur `01a28e0a` (19 Dec) | No route change; discovery question bank, crash feedback to the builder, 4 builder attempts | Fix the causes found in run `01a28dda` | First build 6/20 → 6/20 → 9/20 → 16/20 (released at 80%); 54 questions, 5 of 7 hidden requirements found; score 57 |
| 6 | Larkspur `01a28e0a`, change order (19 Dec) | The examiner call fell back to `gemini:gemini-3.1-flash-lite` after Groq answered HTTP 400 and Gemini 3.5 Flash timed out at 240 s; the coverage re-ask then went to Groq (`records/model_calls.jsonl`, 12:07–12:12 UTC) | Busy free tiers | The checks required whole sentences nobody at the client had said (`gate/larkspur-pantry-desk.jsonl`, version 1.1.0: every failure is `reply does not contain …`): 0/15 on all four attempts → safe mode. Gate fixed (only phrases the people or policy used are graded); the rebuild 1.1.2 passed 9/10 |
| 7 | Larkspur `01a28e70` (19 Dec) | Paid routes added first: builder `openrouter:anthropic/claude-haiku-5.5`, examiner `openrouter:openai/gpt-5-mini`, discovery `openrouter:anthropic/claude-haiku-5.5`; a spend cap (`RUN_BUDGET_USD`, set in `.env`, which is not in the repository) | Free examiners wrote weak or invented checks (change 6); a stronger examiner and a cap on spend | Examiner wrote 33 checks (run `01a28e0a`: 20); first build 17/33 → 20/33 → 24/33 → 29/33. Every accepted `implement` still came from `gemini:gemini-2.5-flash`: Claude Haiku's code calls failed (see `records/model_calls.jsonl`). One failed money check was unsafe, so the build went live in safe mode; score 56. Paid spend in the run: see the per-run table |
| 8 | Larkspur `01a28f11-aeeb` (19 Dec) | Builder and discovery on OpenRouter asked to reason briefly (`reasoning.effort: low`); paid output allowance doubled; then **builder first route switched back to `gemini:gemini-2.5-flash`** (Claude Haiku second) by a mid-run restart | In `01a28e70` Haiku returned empty code 8 of 8 times; `scripts/test_builders.py` showed all four candidates can write the code on a short task (`records/builder_trials.jsonl`). In this run Haiku's first build answer ran to the 32,000-token cap and did not parse | After the switch every `implement` came from Gemini; first build 21/28 → 26/28 (released), and the rebuild from live data passed 25/30 on attempt 1 and went live as built code (`gate/`, `ledger/`) |
| 9 | Larkspur `01a28f5c` (19 Dec) | Same routes as change 8; gate grades write tools only; redo ids carry the version | Fix the failures found in runs `01a28f11-aeeb` and `01a28f5c` (see CLAIMS gaps 27–29) | First build 19/23 (safe mode, learning); rebuilds from live data 12/23 → 11/23 and 17/32 → 20/32 (safe mode, real bugs caught); **change order 23/29 → 22/29 → 28/28, live as built code at 18:03**; score **77** (`records/simhours_runs.json`) |
| 10 | Larkspur `01a28ffc` (19 Dec) | Second builder added in parallel: `ROUTE_BUILDER2=openrouter:deepseek/deepseek-v4-flash` (then qwen3-coder); the gate's own checks pick the better candidate per attempt | Run `01a28f5c` lost ~25 minutes to rebuilds that failed their gate; a second, independent candidate per attempt should pass sooner (`scripts/test_builders.py`: all candidates compile a builder-sized task) | DeepSeek's candidate was chosen in most attempts (ledger: `chosen of 2`); the first build passed 22/23 on the made-up checks, but its `gather()` read only the ticket on live data (12 of 12 live samples were "gather read almost nothing"); later builds 18–28 of 33–40; score **60** |
| 11 | Larkspur `01a29031` (19 Dec) | Second builder switched off again (Gemini only) | Change 10's measured effect: the made-up checks preferred code that could not read real records | Every `implement` from `gemini:gemini-2.5-flash` (`chosen of 1`); learning rebuild 26/32 then 16–19/34–36; change build 29/47, then 19/27 released (`built_below_target`) at 22:05; score **69** |
| 12 | Larkspur `01a29031` (19 Dec) | `GATE_FLOOR` lowered from 0.6 to 0.5 (in `.env`, mid-run) | A build with no unsafe failure that passes half its checks does more good live than a safe-mode version that holds every request | The change rebuild 1.1.1 (19/27 = 70%, no unsafe failure) was released under the existing rule; no release in this run relied on the lower floor (`gate/`: floor 0.5 recorded) |

Run `01a29073` (score 59) used the routes of changes 11 and 12 with no further change: every
build except one hand-started rebuild failed on an unsafe check, and that rebuild went live five
minutes after the run closed (CLAIMS gap 36). Its effect on the comparison: same routes, scores
69 then 59, so the run-to-run variation of the same builder route
is at least as large as any effect measured for changes 10–12.

Not a routing change, but changed in the same way: after run `01a28e70`, learning mode (hold the
first live requests, rebuild from their real shapes) was switched off by default
(`LEARN_FIRST=0`), because in that run its rebuild also failed the gate (11/27 → 18/25) and held
requests stayed held. It was switched on again for run `01a28f11-aeeb` (`LEARN_FIRST=5` in `.env`)
once the builder route was fixed; there the rebuild from five real requests passed 25/30.

## Time and cost notes

* Model cost is what each provider reported. An OpenRouter call that reported no cost is
  counted at $1 / $5 per million tokens in / out (`harness/models.py`), a rate above every
  paid route used. Gemini and Groq free tiers cost $0.
* "Stage seconds" in the tables is wall-clock time of each stage, including waits on busy
  model providers and on Sim Hours. In runs `01a28e0a` and `01a28e70` Sim Hours answered
  "server is busy" (HTTP 503) and timed out for long stretches, which also shows in the
  delivery times.
* The apps call no model while serving, so the model cost per delivery is $0. Each run's
  build cost is shown spread over its deliveries for comparison.
