# Governed ops agent

An operations agent for a real homelab: it triages broken containers (and later hosts and smart-home devices), explains what it found, and proposes a fix that a person approves from their phone. Built with LangGraph, behind an MCP governance gateway, with trajectory evals in CI.

The point is the engineering around the model:

- **Deterministic where it matters.** Rules in code classify the problem and decide what may be proposed. The model only writes the explanation.
- **Durable.** Runs are checkpointed in Postgres; a run waiting for approval survives a restart. *(days 3 to 7)*
- **Governed.** Every tool call goes through the gateway's allowlist and audit log, and every write needs a person's approval. *(week 2)*
- **Tested like software.** Real incidents are the fixtures; the path the graph takes is asserted, not just the final answer. *(week 3 adds the eval suite in CI)*

Status: **week 3 done** (21 of 30 days). Week 3: a 32-case golden dataset (real incidents, ambiguous inputs, failing tools, planted instructions) run on every PR with `agentevals` trajectory checks and invariants; a model judge with controls, gating prompt changes; redacted LangSmith tracing for replayed runs only. The dataset found a rules bug on its first run, and a deliberately broken prompt failed its PR.

Before that, week 2 (14 of 30 days): Week 1: core graph, typed state, rule-based routing, Postgres checkpoints, a run that survives being killed mid-way, and a person approving every write (Telegram buttons or `opsagent approve`). Week 2: real Docker tools as an MCP server behind the Cordon gateway (tool allowlist, call-graph and rate rules, audit log), idempotent writes, time limits, and failures routed to a recovery step. Live on the staging box, a broken deploy was rolled back after a tap on Approve. See [docs/PLAN.md](docs/PLAN.md).

```
$ opsagent triage --fixture deploy_missing_module.json --crash-at explain     # killed: exit code 9
$ opsagent history --thread triage/family-app/demo
{"step": 2, "next": ["explain"], "path": ["gather", "classify"]}
{"step": 1, "next": ["classify"], "path": ["gather"]}
$ opsagent resume --thread triage/family-app/demo --fixture deploy_missing_module.json
path: gather, classify, explain, decide        # finished steps were not run again
proposal: rollback (needs approval)
```

## Docs

- [docs/PLAN.md](docs/PLAN.md): the 30-day plan, as adjusted, with progress
- [docs/HOMELAB.md](docs/HOMELAB.md): the lab, how the pieces map, use cases in order
- [docs/INCIDENTS.md](docs/INCIDENTS.md): real incidents that become fixtures and evals
- [docs/SECURITY.md](docs/SECURITY.md): boundaries, redaction, what stays private
- [docs/sources/](docs/sources/): the original roadmap and blueprint

## How the triage graph works

```
START -> gather --ok--> classify --healthy--> report -> END
           |               |
           |               +--problem--> explain -> decide --no write--> END
           |                                          |
           |                                          +--restart / rollback--> approve --no--> closed -> END
           |                                                                      |
           |                                                                      +--yes--> act --done--> END
           |                                                                                 |
           +--read failed------------------------------------------------------> recover <---+ write failed or blocked
                                                                                   |
                                                                                  END
```

- **gather** (read-only): container state, exit code, restarts, health, when it was last recreated, the last log lines.
- **classify** (code): healthy, crash loop, unhealthy, out of memory, exited with an error, missing, or unknown; plus log signatures (missing module, missing column, port in use...).
- **explain** (model, local first): a short plain-English summary of the evidence. Skipped when healthy.
- **decide** (code): roll back, restart, or hand to a person, from the classification and the policy (protected containers, whether a previous image exists, whether it changed recently).
- **approve** (person): a restart or rollback pauses the run (`interrupt()`, saved in Postgres) until someone answers in Telegram or with `opsagent approve`. The answer must fit the `Approval` schema; anything else is a reject.
- **act** / **closed**: approved, it calls the write tool through the gateway with the run's idempotency key (fixture runs only record what they would do); rejected, nothing changes.
- **recover**: any failed read or write (blocked by the gateway, refused by the server, unreachable, timed out) stops here: the run records the failed step and the error, tells the person in Telegram, and does nothing more.

## The gateway (week 2)

```
agent / bot --HTTP + token--> Cordon (allowlist, call graph, rate limit, audit) --stdio--> docker-ops --> Docker
```

The agent and the bot have no Docker access of their own. With `CORDON_URL` set (the compose file sets it), `triage --container NAME` reads through the gateway and an approved write goes through it too. On the staging box, with `CORDON_GATEWAY_TOKEN` in `.env`:

```
docker compose up -d gateway
docker compose run --rm demo broken                     # a throwaway app that crash-loops after a bad deploy
docker compose run --rm agent triage --container demo-app   # proposes a rollback and asks in Telegram
docker compose run --rm livetest                        # opt-in tests against the real gateway (~2.5 min)
```

Approvals in Telegram use this project's own bot. Put `TELEGRAM_BOT_TOKEN` in `.env`, start it with `docker compose --profile bot up -d bot`, send it `/start` to learn your ids, add `TELEGRAM_CHAT_ID` (and `TELEGRAM_ALLOWED_USERS` if more than you may answer), and restart it.

## Evals (week 3)

```
pytest tests/test_dataset.py                       # the 32 cases: trajectory (agentevals), proposal, writes, invariants
python -m evals.judge --explainer hermes-qwen38    # where the models are: writes evals/results/judge-latest.{md,json}
python -m evals.langsmith_sync                     # with LANGSMITH_API_KEY: the dataset as a LangSmith experiment
```

A change to the prompt fails CI until `evals.judge` passes on it and its report is committed. The latest report: [evals/results/judge-latest.md](evals/results/judge-latest.md).

## Run it

Python 3.12+.

```
python -m venv .venv
.venv\Scripts\activate          # Windows; on Linux: source .venv/bin/activate
pip install -e ".[dev]"
pytest
python -m opsagent triage --fixture tests/fixtures/deploy_missing_module.json --no-model
```

`--no-model` uses a canned explanation; without it, the explanation comes from Ollama at `OLLAMA_URL` (see `.env.example`). From a machine outside the LAN, tunnel to the GPU box first, for example `ssh -N -L 11435:localhost:11434 <gpu-box-alias>`, then `OLLAMA_URL=http://localhost:11435`.

First live check (Dec 3, hermes-qwen36 on the GPU box): on the deploy, migration, protected-database and dependency incidents the explanations were accurate, two or three sentences, recommended no action, and the proposals stayed with the rules. About 6 to 11 seconds each once the model was loaded.

With Postgres (checkpoints), on the staging box: put `POSTGRES_PASSWORD` in `.env`, then

```
docker compose up -d postgres
docker compose run --rm --entrypoint pytest agent          # every test, including kill-and-resume
docker compose run --rm agent triage --fixture tests/fixtures/healthy.json --no-model
```

`OPSAGENT_DB` (set by the compose file) turns checkpointing on; `triage` then saves every step under the incident's thread, `resume --thread ...` carries on a run that was cut off, and `history --thread ...` lists its checkpoints.
