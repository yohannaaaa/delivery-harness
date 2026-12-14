# delivery-harness

A delivery harness for TRP2 Week 2: it takes a client's order from Sim Hours,
asks the client's people questions, builds and checks an app, deploys it, and
serves the app's live traffic (Factory contract v1).

## Start it (Mac)

```bash
cd ~/delivery-harness
export HARNESS_SECRET=...      # the registration secret Sim Hours shows once (leave unset before registering)
python3 -m harness.server      # front door on port 8080
```

In a second tab, give it a public https address:

```bash
cloudflared tunnel --url http://localhost:8080
```

Register `https://<the-trycloudflare-address>/mcp` in Sim Hours → My agents → Harness.

No third-party Python packages: the harness uses only the standard library.

## Layout

| Path | What it is |
|---|---|
| `harness/server.py` | Front door: MCP server (describe, submit_order, order_status, deliver), signature check, traffic channel |
| `harness/pipeline.py` | Order stages: analyse → implement → evaluate → deploy, with a ledger entry per stage |
| `harness/discovery.py` | Asks the client's people questions, logs them, writes the mold |
| `harness/builder.py` | Builds a version into the product's own git repository |
| `harness/checks.py` + `holdout/` | The gate and the examiner's checks, kept out of the builder's reach |
| `harness/deploy.py` | Runs each version as its own process, health checks, blue-green switch |
| `harness/app_runtime.py` | Hosts one app version |
| `data/` (not in git) | Runtime records: ledger, conversations, deliveries, releases, product repos |
