# delivery-harness

A delivery harness for TRP2 Week 2 (The Verified Delivery Harness). It takes a client's order
from Sim Hours, asks the client's people questions, builds and checks an app, deploys it,
serves the app's live traffic, and ships change orders while it runs (Factory contract v1).

How it works: [DESIGN.md](DESIGN.md). Runs and figures: [RESULTS.md](RESULTS.md) and
[RELEASES.md](RELEASES.md). What it claims and what it lacks: [CLAIMS.md](CLAIMS.md).

## Start it (Mac or Linux, Python 3.11+, no third-party packages)

1. Make your settings file:
   ```bash
   cd ~/delivery-harness
   cp .env.example .env
   chmod 600 .env
   ```
2. Fill in `.env`. It is git-ignored: never commit it.
   * `SIMHOURS_RELAY_URL`, `SIMHOURS_RELAY_KEY` and `SIMHOURS_ENDPOINT_ID`: the relay
     registration from Sim Hours (My agents → Endpoints, transport Relay).
   * `GITHUB_APP_ID`, `GITHUB_APP_KEY_FILE` and `GITHUB_ORG`: the harness's own GitHub App.
     The private key file stays outside the repository.
   * `GEMINI_API_KEY`, `GROQ_API_KEY` and `OPENROUTER_API_KEY`: model keys (free tiers are
     enough).
   * Optional: `RUN_BUDGET_USD` (cap on paid models per start) and `ROUTE_BUILDER`,
     `ROUTE_EXAMINER`, `ROUTE_DISCOVERY` (model routes, see below).
3. Start the harness:
   ```bash
   caffeinate -dims python3 -m harness.server     # macOS; on Linux: python3 -m harness.server
   ```
   It starts the front door on port 8080, restores the live version of each product, resumes
   any unfinished order, and starts the relay pollers. Then press **Start run** in Sim Hours.
   **Stop it (Ctrl+C) when the run ends.**

Admin routes, from localhost only:

| Route | What it does |
|---|---|
| `POST /admin/kill {"on": true}` | Kill switch |
| `POST /admin/hotfix {"product_id", "reason"}` | Rebuild and switch |
| `POST /admin/rerun {"order_id"}` | Run an order again |
| `POST /admin/rediscover {"order_id"}` | Discover again, then build |

Offline checks:

| Command | What it checks |
|---|---|
| `python3 tests/test_refund_desk.py` | The Halden template against its holdout checks |
| `python3 scripts/larkspur_rehearsal.py` | A full AI build on a fake copy of a client's API |
| `python3 scripts/check_models.py` | The model keys |
| `python3 scripts/check_paid.py` | Paid routes, with prices |

Records for review are produced by:

```bash
python3 scripts/export_records.py   # data*/ -> ledger/ conversations/ deliveries/ gate/ records/ (with a secret check)
python3 scripts/make_docs.py        # RELEASES.md and the tables of RESULTS.md
```

## Registered coding harnesses and models

`describe` reports them. The two coding harnesses:

* **`delivery-harness/ai_build`** (`harness/ai_build.py`): plan → implement → examine → gate.
  A builder model writes `rules.py` into a fixed frame (`harness/templates/generic/app.py`). A
  different examiner model writes the checks.
* **refund-desk template** (`harness/templates/refund_desk/`): the app for the solved Halden
  Trail case, chosen only for that client (`harness/playbook_refund_desk.py`).

Model routes, in order. The next model is used when one fails or is busy.

| Role | Routes set in `.env` (builder from Larkspur run `01a28f11-aeeb` on; others from `01a28e70` on) | Default without `.env` routes |
|---|---|---|
| builder | gemini:gemini-2.5-flash → openrouter:anthropic/claude-haiku-5.5 → groq:qwen/qwen3.8-27b → gemini:gemini-3.5-flash-lite | gemini:gemini-2.5-flash → groq:qwen/qwen3.8-27b → gemini:gemini-3.5-flash-lite → openrouter:nvidia/nemotron-3-ultra-550b-a55b:free |
| examiner | openrouter:openai/gpt-5-mini → groq:openai/gpt-oss-120b → gemini:gemini-3.5-flash → gemini:gemini-3.1-flash-lite | groq:openai/gpt-oss-120b → gemini:gemini-3.5-flash → gemini:gemini-3.1-flash-lite → openrouter:google/gemma-4-31b-it:free |
| discovery | openrouter:anthropic/claude-haiku-5.5 → gemini:gemini-2.5-flash → groq:openai/gpt-oss-20b | gemini:gemini-2.5-flash → groq:openai/gpt-oss-20b → gemini:gemini-3.5-flash-lite → openrouter:nvidia/nemotron-3-ultra-550b-a55b:free |

The builder and examiner lists never share a model.

## Layout

| Path | What it is |
|---|---|
| `harness/server.py` | Front door (MCP tools, Standard Webhooks check, admin routes), traffic channel, delivery records |
| `harness/relay.py` | Relay transport: pollers, acknowledgements, replies, webhooks |
| `harness/pipeline.py` | Order stages, ledger, release rule, change orders, live rebuilds, product locks |
| `harness/discovery.py`, `harness/discovery_ai.py` | Questions to the client's people, conversation logs, molds |
| `harness/ai_build.py` | Plan, probe, builder, examiner, gate, planted bugs |
| `harness/models.py` | Model routes, fall-backs, budget and call cap, call log |
| `harness/checks_repo.py` | Writes checks, gate and planted-bug records to the separate checks repository |
| `harness/checks.py`, `holdout/` | Gate and holdout checks for the Halden template |
| `harness/builder.py`, `harness/github.py` | Product repository, issue and commit, under the harness's GitHub App |
| `harness/deploy.py`, `harness/app_runtime.py` | One process per version, health check, switch, 180 s drain |
| `harness/templates/generic/app.py` | The fixed frame around AI-written rules: idempotency, approvals, webhooks, approval-limit guard |
| `ledger/`, `conversations/`, `deliveries/`, `gate/`, `records/` | Exported run records (see CLAIMS.md) |
| `data*/` (git-ignored) | Raw runtime state, including order files that hold world tokens |

## Credits

* **Libraries.** The Python standard library only. No third-party code is copied into this
  repository.
* **Who wrote the code.** It was written with an AI coding assistant (Claude, Anthropic)
  working in conversation with me. I chose the design and the routes, ran every Sim Hours run,
  and reviewed the results. The assistant wrote most of the Python under that direction.
* **Techniques.** The ideas come from the course brief's sources: holdout checks (McCarthy
  2026), mutation testing (DeMillo et al. 1978), blue-green release (Fowler 2010), Standard
  Webhooks, and the IETF Idempotency-Key draft.
