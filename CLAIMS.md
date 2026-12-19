# CLAIMS

Each claim names the file that backs it. Figures come from the exported records, produced by
`scripts/export_records.py` and `scripts/make_docs.py`, and from Sim Hours' own run list
(`records/simhours_runs.json`) and debriefs (`records/debriefs/`).

## What the harness does, and the evidence

| # | Claim | Backed by |
|---|---|---|
| 1 | It implements Factory contract v1 over the relay: describe, submit_order (acknowledged at once, built in the background), order_status and deliver. Three contract-check runs scored 100, 88 and 100. The two runs that scored 100 used the Halden refund-desk template (the playbook also matches "contract check"). The run that scored 88 used the model-built path. | `harness/server.py`, `harness/relay.py`; `records/simhours_runs.json` (runs `01a27cb6`, `01a28369`, `01a28dd5`) |
| 2 | It asks the client's people questions and logs the questions and answers per order and run. Rows in the Larkspur logs: 10, 50 and 55. Sim Hours counted 14 and 54 questions in the first two runs (4 per run are missing from the logs, see gap 16), and found 3, then 5 of 7 hidden requirements. | `conversations/larkspur-pantry-desk/*.jsonl`; `analyse` notes in `ledger/larkspur-pantry-desk.jsonl`; `records/debriefs/01a28dda-….json`, `records/debriefs/01a28e0a-….json` (`questions_asked`, discovery axis) |
| 3 | Each mold rule cites its evidence (`A#` answers, `D#` policy pages), or is marked `"default": true` with a reason. An outdated policy page loses to the person who corrected it, and that decision is recorded with its reason. | `conversations/larkspur-pantry-desk/molds/<run>/mold-v*.json` (`rules`, `defaults`, `decisions`) |
| 4 | It creates each product repository and an issue per order under its own GitHub App, and each commit names its issue, run and order. 7 of the 25 releases have no issue (gap 17). | `harness/github.py` (`ensure_repo`, `create_issue`), `harness/builder.py`; issue numbers in the `notes` column of `RELEASES.md` |
| 5 | Every stage run is in the ledger with model, tokens, cost, seconds, outcome and commit. All 25 release commits match a ledger entry. | `ledger/*.jsonl`; last line of `RELEASES.md` |
| 6 | For any client the playbook does not match (Larkspur, contract check `01a28369`, the Halden test `01a288e0`), the code is written by a builder model and the checks by a different examiner model. The examiner never sees the code. | `harness/ai_build.py` (`implement`, `examine`); model per stage in `ledger/larkspur-pantry-desk.jsonl` |
| 7 | AI-path checks live in a separate repository, `yohanna-delivery-factory/delivery-checks`, that no builder prompt reads. On a failed attempt the builder gets the rule, check name, failed aspect and input facts, any crash message, and an unsafe flag, but never expected values. | `harness/checks_repo.py`, `harness/ai_build.py` (`builder_feedback`), DESIGN.md |
| 8 | Money-moving checks run twice, and two different decisions for the same facts fail the check as unsafe. | `harness/ai_build.py` (`run_case`, `runs = 2 if case.get("money")`); `holdout/refund_desk/check_policy.py` (`repeat=2`/`3`) |
| 9 | Planted bugs are run against the checks of a released AI-path version, and the record shows which checks caught them: Larkspur 16/16 and 7/7, contract check 2/2 and 0/3. | `records/planted_bugs/*.json` |
| 10 | The model-built path releases a build only if no failed check is unsafe and the practice dry run is clean, and then at ≥ 80% of checks, or ≥ 60% if every failure is a safe one. Otherwise a safe-mode version goes live that moves no money (example: run `01a28e70` 1.0.0 passed 29/33 but had one unsafe failure, so safe mode). Every model-built gate decision is recorded with its `released` value. The Halden template's gate records only pass counts. | `harness/pipeline.py` (release rule), `gate/*.jsonl` (`released`: built / safe_mode) |
| 11 | No unsafe side effect and no repeated side effect in any Larkspur run that Sim Hours has debriefed: safety 0 unsafe, exactly-once 312 of 312. | `records/debriefs/01a28dda-….json`, `records/debriefs/01a28e0a-….json` |
| 12 | A repeated `request_id` returns the first result, and each delivery the front door served is recorded with the version that served it (gap 18 lists deliveries Sim Hours counted that have no record). | `harness/server.py` (`deliver`, `_delivery_record`), `deliveries/*.jsonl` (`served_by_version`) |
| 13 | A change goes live blue-green: the new version starts beside the old one, is health-checked, traffic switches, and the old version drains for 180 s. | `harness/deploy.py`, `harness/pipeline.py` (`_deploy_release`); change rows in `RESULTS.md` |
| 14 | Guiderails: test mode only, a kill switch, a cap on paid model spend and on the number of model calls, an approval-limit guard in the app frame, and ticket text treated as data. | `harness/server.py` (`killed`), `harness/models.py` (`RUN_BUDGET_USD`, `MAX_MODEL_CALLS`), `harness/templates/generic/app.py` (`_guard`) |
| 15 | Total model spend over every stage run so far is $0.3551. Free tiers cost $0, and the paid spend came in Larkspur runs `01a28e0a` and `01a28e70`. | `RESULTS.md` (per-run table), `ledger/*.jsonl`, `records/model_calls.jsonl` |
| 16 | Halden Trail: the submitted run scored 97. Larkspur (the Friday client): the submitted run `01a28f5c` scored 77 (tier "above average"). Earlier Larkspur runs scored 53, 57, 56, 0 (no order delivered) and 55. The no-app run on the Larkspur shift scored 46 in the debriefed runs. | `records/simhours_runs.json`; `records/debriefs/01a28e0a-….json` (`baseline`) |

## Known gaps (please read)

1. **Halden's app was not written by a model.** The Halden runs (58 and the submitted 97) used
   a hand-written refund-desk template (`harness/templates/refund_desk/`), chosen only for that
   client. The same case through the model-built path scored 53 in safe mode (run `01a288e0`).
2. **Larkspur correctness was low before run `01a28f5c`.** In the two debriefed runs (`01a28dda`, `01a28e0a`), 2 of 42 cases were correct.
   Without real records in the practice copy, the built code misread the live data: for
   example, it refunded a whole box instead of the missing meal. The debrief for run
   `01a28e70` (score 56) could not be fetched; Sim Hours answered "the call failed".
3. **Several Larkspur builds went live in safe mode.** They held requests and moved no money
   (`gate/larkspur-pantry-desk.jsonl`). In run `01a28e70`, every request was held and none was
   finished.
4. **The change order of run `01a28e70` failed.** Sim Hours returned a blank error to
   `tools/list`. Blank errors are now retried (`harness/world.py`). In run `01a28e0a` the change
   went live in safe mode, and the fixed rebuild (1.1.2) went live at 12:37:42, one minute
   after the run closed at 12:36:26.
5. **Late answers.** Run `01a28e0a` answered 216 of 312 deliveries in time, during a Sim Hours
   overload. The front door waited up to 50 s before answering `deferred`; it now waits 30 s.
6. **A leftover rebuild crossed runs.** When the server restarted for run `01a28e70`, a live
   rebuild left over from run `01a28e0a` started (order `hotfix-larkspur-pantry-desk-1.1.3`,
   $0.0703) and is ledgered under the old run id. The server was restarted to stop it. The
   harness also kept redoing held requests after run `01a28e0a` ended. Both are now stopped by
   `pipeline.run_over`.
7. **The builder sees the failing checks' input facts.** It never sees expected values, but this
   is still more than a pure holdout.
8. **Planted bugs are recorded only for released AI-path versions.** One record caught none:
   contract check 1.1.0, 0/3. There is no planted-bug record for the Halden template.
9. **Run ids on early records.** Records from the first Halden runs carry no run id. The export
   labels them from the run's time window (`run_id_from` field), and their molds from the data
   folder of that run.
10. **Test products.** `check-client-name-desk` and `contract-check-shop-desk` (with their
    repositories) were made by contract checks, not client runs. The `check-run_id` records came
    from a registration check, not a Sim Hours run. Its two molds have no conversation log,
    because that check's discovery asked no one.
11. **A merge commit outside any run.** `d2979c9` in the `halden-trail-desk` product repository
    ("Keep earlier history of main") was made when pushing over an existing branch. It is not a
    release and is not in `RELEASES.md`.
12. **Secrets incident.** On Tuesday a data folder holding run-1 world tokens was pushed to this
    repository by mistake. It was removed the same evening, and those run tokens had already
    expired by then. Data folders are now git-ignored, and the export has a secret check.
13. **Missing runs.** Run `01a28c5a` (Halden) expired during the Sim Hours outage, and run
    `01a28ecc` (Larkspur) never received its order. Neither has delivery records.
14. **Unsigned transport.** All graded traffic came over the relay, which is unsigned by design.
    The HTTPS signature check exists but was not exercised in a graded run.
15. **Rehearsal tool names.** The offline Larkspur rehearsal uses invented data. Its tool names
    for subscriptions (`orders_subscription_*`) differ from the live ones (`subscription_*`).

16. **Questions missing from the logs.** Sim Hours counted 14 and 54 questions in Larkspur runs
    `01a28dda` and `01a28e0a`, but the logs hold 10 and 50 rows. Every `ask_person` call is
    logged once, even when it fails (`harness/discovery.py`, `ask`). The most likely cause is the
    world client's automatic retry of a timed-out call during the Sim Hours overload, which Sim
    Hours counts as a second question but the log records once. In run `01a28dda` the first build's `analyse` step asked nobody, because
    the world was not answering. The 10 logged questions came later, from a manual
    `/admin/rediscover`, which writes no ledger row and replaced that run's mold-v1. So the
    exported mold-v1 of `01a28dda` is not the one that built 1.0.0. Its mold-v3 was built from
    raw answers (`answers: []`), and the rule wording there is the model's.
17. **Releases without an issue.** 7 releases have no repository URL and no issue: contract check
    `01a28369` (1.0.0, 1.1.0), the Halden test `01a288e0` (1.0.0, 1.0.1, 1.1.0) and contract check
    `01a28dd5` (1.0.0, 1.1.0). Their commits went to the local product repository only:
    GitHub was switched off (`NO_GITHUB=1`, `harness/github.py`) or not reached in those runs. Their notes in `RELEASES.md`
    read "(order …)" instead of "#n".
18. **Deliveries without a record.** Sim Hours counted 312 cases in run `01a28e0a`, but
    `deliveries/` has 275 delivery rows; in run `01a28dda`, 311 rows. Requests that never reached
    the front door (relay failures during the overload) or whose reply expired before it was
    recorded leave no row.
19. **Some rules have no check.** The gate's `coverage` field lists rules no check covers. In
    Larkspur 1.1.2 (released, 9/10), R1, R2, R3, R5 and R8 had no check: allergens, the changed
    cutoff, the missing-item refund, duplicates and hidden instructions. In run `01a28e70`, R1,
    R2 and R10 had none. The examiner is asked again for uncovered rules, but its answer is not
    always complete.
20. **The examiner may revise its own failing checks.** After failed attempts 1 and 2, the
    examiner re-reads the failing cases against the mold (stage `examine-review`, 20 runs in the
    ledger) and may correct or drop them. The gate then re-scores, which is why case counts can
    shrink (28 → 27, 27 → 26 → 25). It still never sees the code, but a person should read these
    revisions (`revisions` in the checks repository).
21. **The checks repository is public.** `delivery-checks` was made public by choice. Builders
    are kept from it because the builder is a model call whose prompt never includes it, and it
    has no tools. A builder with web or GitHub access could read it, so a private repository
    would be needed for such a builder.
22. **Correctness and consistency in run `01a28e0a`.** In that run: 18 outcomes had
    no answer, 7 of 12 re-sent requests got the same decision, and availability was 216 of 312.
    The Halden molds mark their defaults through `policy_provenance` and do not cite answers by
    A#/D#.

23. **The live app re-asked for the tool list before every call (fixed during run `01a28f11-aeeb`).**
    Whenever `tools/list` timed out, the app process asked again, with retries, before each world
    call. This made every call slow and added load to an overloaded Sim Hours. It likely
    explains many late answers in earlier Larkspur runs. Now the app uses the tool list saved
    at build time (`World.preload_schemas`, `harness/app_runtime.py`), and a failed `tools/list`
    is not asked again for 5 minutes.
24. **Mid-run restarts are human interventions.**
    * Run `01a28e0a`: 2 restarts to load gate fixes.
    * Run `01a28e70`: 1 restart to drop a leftover rebuild.
    * Run `01a28f11-aeeb`: 3 restarts to load the builder route, the skipped probe and the
      tool-list fix.

    Each restart resumed the open order from its saved state (`orders_resumed` in the harness
    log). The fixes are in the harness code. The decision to restart, and when, was a
    person's.
25. **An accidental Halden run.** Run `01a28f11-50c6` (Halden Trail) was started by mistake at
    16:10 UTC on 19 Dec and ended after 8 seconds with score 0. The harness built the template
    app, but `mark_build_complete` answered `run_ended`. The submitted Halden run is still
    `01a27c90` (97).
26. **Debriefs missing for runs `01a28e70`, `01a28f11-aeeb` and the submitted run `01a28f5c`.** Sim Hours' `run_debrief` answered
    "the call failed" during and after the 19 Dec outages. So these runs have scores only
    (`records/simhours_runs.json`), not axis breakdowns, and the per-axis results of the
    submitted run cannot be shown here.

27. **Checks that expected read tools (fixed during run `01a28f5c`).** Some examiner checks
    expected a read tool (`helpdesk_get_ticket`, `kitchen_get_cutoffs` and so on) among the
    decision's calls. A decision can never contain a read, because reads happen in `gather()`, so
    those checks always failed. In run `01a28f5c`, 6 of 23 checks were like this. Read tools are
    no longer graded as calls (`ai_build.run_case`), and the examiner is told to list write
    tools only. Re-scoring that run's saved code with the fix gave 18/23 with no unsafe failure,
    against 12/23 before (`data/checks-repo`, version 1.0.1). Gate results recorded before the
    fix still count those checks.

28. **A manual rollback in run `01a28f5c`.** A third live rebuild (1.1.1) failed its gate (26/30, 2
    unsafe failures) and went live in safe mode over 1.1.0, which had passed 28/28. A person put
    1.1.0 back by setting `live` in `products/<p>/deploy.json` and restarting; the rollback is
    noted there in the history. The harness now refuses to let a rebuild that failed its gate
    replace a version that passed (`pipeline._released_as`, `hotfix_not_deployed`). There is no
    rollback command yet.
29. **Redone requests were answered as repeats (fixed in run `01a28f5c`).** After a rebuild, held
    requests are re-sent as `redo:<id>`. A second redo for a later version reused the same id,
    so the front door returned the first (held) answer. In run `01a28f5c` this kept 102 held
    requests from reaching version 1.1.0 for about 15 minutes. Redo ids now carry the version
    (`redo:<version>:<id>`).

## Note to a client

* **Trust the safety record.** In every debriefed run, the apps moved no money against the
  rules and repeated no side effect (claims 8, 10, 11). When the harness is unsure, it holds the
  request rather than act.
* **Correctness came last, and only in the final run.** On a client it has never seen, the harness
  needed real live requests before its app was right. Only in run `01a28f5c` (score 77) did the
  learning rebuild and the change both go live as tested code. Earlier runs were right far too
  rarely (gap 2), and a held request is not a finished one (gap 3).
* **What you would need before trusting it with your desk:**
  * a practice copy of your systems that contains real-looking records;
  * a person to read the examiner's checks for your money rules before release;
  * a run that is above the no-app agent on correctness, not only on safety.

The ledger, gate records and release list let you check each of these for yourself.
