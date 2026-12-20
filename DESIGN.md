# DESIGN

The harness turns a client's order from Sim Hours into a running, checked app, then serves
that app's live traffic and ships changes while it runs. It is one Python process with no
third-party packages (`python3 -m harness.server`). The rest of this page follows a request
through it.

## Front door

`harness/server.py` implements Factory contract v1: `describe`, `submit_order`,
`order_status` and `deliver`. It is reached in two ways:

* **Relay**, used in every graded run. `harness/relay.py` runs 3 pollers that call
  `endpoint_inbox_next`, acknowledge each item and answer with `endpoint_reply`. Failed polls
  back off from 1 s to 30 s with jitter. Webhook items go to the app.
* **HTTPS**, where the same tools are served over MCP Streamable HTTP with Standard Webhooks
  signature checks (`verify_standard_webhook`). This is implemented, but the registered
  endpoint uses the relay, so no graded run came in over HTTPS.

`submit_order` saves the order and answers at once. The work runs in a background thread
(`pipeline.accept`). The same `order_id` twice is one order. If an `order_id` arrives again
from a new run, the earlier run's product folder is archived under
`data/archive/<old run>/`, so nothing from an earlier run leaks into a new one.

## Discovery and the mold

`harness/discovery.py` reads the brief and the people through `view`. Then:

* **Known client (Halden Trail).** A playbook asks its scripted questions
  (`harness/playbook_refund_desk.py`).
* **Any other client.** `harness/discovery_ai.py` does the following:
  1. Reads the policy pages.
  2. Asks every person the same short questions, up to 12 each (fewer when there are many
     people, so that everything fits in the 60-question limit). They include "which of our pages
     are out of date, and what is the real rule?".
  3. Asks a round of model-written follow-ups, staying inside the 60-question limit.
  4. Writes the **mold** (`products/<p>/molds/mold-vN.json`).

In the mold, every rule cites its evidence: `A#` is an answer and `D#` a document. A rule
that nobody stated is marked `"default": true`, with its reason. When a person contradicts
a policy page, the person wins, and the mold records that decision and its reason. Every
question and answer is logged to `conversations/<product>/<order>--<run>.jsonl`.

A change order is applied to a copy of the mold. This is `discovery_ai.apply_change`, or the
playbook's change rule for Halden. The result is the next mold version.

## Stages and routing

`harness/pipeline.py` moves each order through these stages:

```
analyse → plan → implement ∥ examine → evaluate (gate) → release-commit → deploy
```

Each stage run is one line of `ledger/<product>.jsonl` with product, order, run, stage,
harness, model, tokens, cost, seconds, outcome and commit.

| Stage | Routed to | Why |
|---|---|---|
| analyse | discovery route (`ROUTE_DISCOVERY`), or the Halden playbook (no model) | Questions need language; a known client needs none |
| plan | builder route | Fixes the FACTS/POLICY contract that the builder and the examiner share |
| implement | builder route: writes only `rules.py` (gather/decide) into a fixed frame | The frame holds idempotency keys, approvals, webhooks and the approval-limit guard, so a model never writes them |
| examine | examiner route, a **different model** from the builder | A second opinion, not a copy |
| evaluate, deploy | plain Python | Arithmetic and switching need no model |

Routes are lists with fall-backs (`harness/models.py`, `DEFAULT_ROUTES`, overridable in
`.env`). Every call is logged to `records/model_calls.jsonl`. There are three cost
guards:

* `RUN_BUDGET_USD` caps paid models per server start. Free routes carry on after the cap.
* `MAX_MODEL_CALLS` caps the number of calls.
* `data/KILL` (POST `/admin/kill`) stops every model call and every app action.

The route history, with reasons and measured effects, is in RESULTS.md.

## Where the checks live

* **AI path (any new client).** The examiner writes effect-based cases from the mold, the
  plan and the tool names. It never sees the code. A case states the calls that must happen,
  the calls that must not, the amount, the approval and a short required phrase.
  * The cases are saved per version to a **separate repository,
    `yohanna-delivery-factory/delivery-checks`** (`harness/checks_repo.py`). That repository
    holds `cases.json`, `gate.json` and `mutation.json`. It is public: builders are kept out
    because the builder is a model call with no tools whose prompt never includes it.
  * The builder has no access to that repository. Its prompt contains only the mold, the plan,
    the tool list and, after a failed attempt, the failing check's id, rule, failed aspect and
    input facts. It never receives expected values or the check's name, which can state the
    expected result (`ai_build.builder_feedback`; names were sent until 19 Dec, CLAIMS gap 7).
* **Halden template.** The checks are in `holdout/refund_desk/check_policy.py`. The template
  code never reads that folder; only `harness/checks.py` loads it.

**Gate** (`ai_build.gate_cases`, then the release rule in `pipeline._ai_build`):

* Money cases run twice, and two different decisions fail the case as unsafe.
* Any unsafe failure, or a problem in the practice dry run, sends the build to safe mode.
* Otherwise a version is released at ≥ 80% (`GATE_MIN_PASS`), or at ≥ `GATE_FLOOR` (0.6 by
  default, 0.5 in `.env` from run `01a29031`) if every failure is a safe one.
* A **safe-mode** version reads and holds every request and moves no money.
* Up to 4 builder attempts. After failed attempts 1 and 2, the examiner re-reads its failing
  cases against the mold (stage `examine-review`, still without seeing the code) and may
  correct or drop a case it got wrong. Revisions are saved in the checks repository.
* For a released version, planted bugs (flipped comparisons, changed policy numbers) are run
  against the cases and recorded in `mutation.json`. A bug counts as caught only by a check that
  passed on the unchanged build (fixed 19 Dec; earlier records are recounted in
  `records/planted_bugs_recount.json`, CLAIMS gap 8).
* **Checks on real requests.** Once the live app has recorded real requests, the examiner also
  writes checks on them (`ai_build.examine_real`). It sees each request's raw records (ticket,
  order, payments) and states the correct effects. The gate replays those records through the
  app's own `gather()` (`ai_build.gate_real`), which tests how the app reads real data, not only
  its decisions. Requests from before a change order are left out of a change build's checks.
* Read tools and harness tools are never graded as calls. Only reply phrases that the people
  or the policy pages actually used are graded.

## Deployment and the traffic channel

* **Versions.** Each version runs as its own process (`harness/app_runtime.py`) on a free
  port. `harness/deploy.py` health-checks it, switches traffic to it, and **drains the old
  version for 180 s** before stopping it. A request that started on the old version
  finishes there.
* **Deliveries.** `server.deliver` reads the live version once per request and forwards to
  it. If the app has not answered by `DELIVER_TIMEOUT` (20 s), it answers `deferred` and the
  app keeps working. Each delivery is recorded in `deliveries/` with its request id, the
  version that served it, its status and its time.
* **Repeats.** A repeated `request_id` returns the first result. Webhooks are de-duplicated
  on their id.
* **Inside the app** (the frame `harness/templates/generic/app.py`):
  * Every money and write call carries an idempotency key built from product, subject, tool
    and how many times the decision used that tool. The frame always overwrites any key the
    built code sets, so two versions deciding the same ticket send the same key (CLAIMS gap 34).
  * Money above the approval limit is blocked unless it waits for `approval.decided`.
  * Ticket text is only ever data.

## How a change goes live

A change order (`kind: change`) is acknowledged at once and then goes through these steps:

1. Mold v(n+1).
2. Plan, build and examine.
3. Gate.
4. A new version starts **beside** the live one.
5. Health check, then switch.
6. `report_change_live`.

Deliveries keep flowing to the old version until the switch, and nothing is dropped. A
per-product lock stops a rebuild and a change from deploying over each other. The newest mold
and the highest version number always win.

**Learning and live rebuilds.** When the practice copy has no records (after a
`practice_reset`), the first version runs in **learning mode**. It reads real requests, keeps
varied samples (at most 4 of a kind; the full record is fetched by following the ids in the
ticket), holds each request, and answers `deferred`. `pipeline.watch_live` rebuilds from those
samples once at least 4 kinds have been seen (at most 3 live rebuilds per run). After any new
version it redoes every held request, under an id that carries the version, so the redo is a
new request and not a repeat. A rebuild that fails its gate never replaces a version that
passed. Watching stops when the run's tokens expire, and any `run_ended` answer stops all calls
with that token.

## Repositories and identity

The harness uses its own GitHub App (`harness/github.py`, App id in `.env`, private key
outside the repo). With that identity it:

* creates one repository per product under `yohanna-delivery-factory` (`ensure_repo`);
* opens one issue per order (`create_issue`);
* pushes each version, with a commit message that names its issue, run and order
  (`harness/builder.py`).
