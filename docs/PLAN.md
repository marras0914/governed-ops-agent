# 30-day plan

A governed operations agent for a real homelab, built with LangGraph and LangSmith, proving four things that outlast any framework:

1. **Durable execution and state:** the agent survives crashes and waits for a person without holding compute open.
2. **Protocol-level governance:** every tool call goes through an MCP gateway that enforces policy outside the model.
3. **Observability and trajectory evals:** agent behavior is tested like software, with a pass/fail gate in CI.
4. **Containerized production control:** one command brings the whole stack up.

The original roadmap is in [sources/30-day-roadmap.md](sources/30-day-roadmap.md). This file is the working version, changed to fit the lab and the tools that already exist. Check items off here as they land.

## What changed from the original roadmap, and why

| Original | Here | Why |
|---|---|---|
| Build a policy and security gateway in week 2 | **Put the agent behind Cordon**, the MCP gateway I already maintain | A real governance product enforcing allowlists and audit logs on a real agent is a stronger story than a toy proxy, and it saves days |
| Cloud model first, local as fallback | **Local first** (Ollama on the GPU box), cloud as fallback (Kimi K3.1 on Bedrock, then Claude Haiku) | Already set up and measured: on a real scheduled job the local model and Kimi were both 3/3, while a model that aced simple tasks answered with a silent non-report |
| n8n or Home Assistant for approvals | **Telegram buttons** from the existing bot | Already on the phone; the shortest path from `interrupt()` to Approve/Reject |
| Invented edge cases for the golden dataset | **Real incidents from this lab** ([INCIDENTS.md](INCIDENTS.md)) | A server off for three days after a power cut, a deploy missing a file, a migration missing a column: honest edge cases with known right answers |
| Cameras, NVR, NAS watchdog first | **Container and update triage first** ([HOMELAB.md](HOMELAB.md)) | It's what has actually broken here, and the deploy script already defines a safe rollback |
| Develop on the production server | **Develop on the staging box** (raph) and this PC; production (nuc) only for read-only tools at first | Nothing the agent does in development can touch what the family relies on |
| LangSmith traces of live runs | **Redacted or synthetic only**; OpenTelemetry stays local for live runs | Hostnames, addresses and anything from the family apps never leave the network ([SECURITY.md](SECURITY.md)) |

If time runs short, weeks 1 and 2 are the core. A smaller eval set and a clear README beat a half-finished week 4.

## Week 1: durable execution and state (days 1 to 7)

Goal: the agent survives a process crash, enforces business rules in code, and pauses for a person without holding compute.

- [x] **Days 1 to 2, core graph and deterministic edges.** Python project, typed state (Pydantic), and the container triage graph: gather facts (read-only), classify by rules, explain with the model, decide by policy. Every route is a conditional edge in code; the model only writes the explanation. Tests replay real incidents and check the path the graph took. Postgres defined in `docker-compose.yml`.
- [x] **Days 3 to 4, production checkpointing.** `PostgresSaver` with `durability="sync"`, one `thread_id` per incident (`triage/<container>/<started>`), and a test that kills a real process (`os._exit`) as `explain` starts and resumes it in a new process: `gather` and `classify` don't run again. The same incident is one run: triggering it again returns the saved result. Postgres and the agent run in Docker Compose on raph; CI runs the same tests against a Postgres service.
- [x] **Days 5 to 7, human in the loop.** After `decide`, a restart or rollback pauses the run with `interrupt()`; the answer is validated against the `Approval` schema (approve or reject, who, why) and anything malformed counts as a reject. `approve` goes to `act`, which records what it would do and the idempotency key (the write tools arrive in week 2); `reject` goes to `closed`. Answers come from this project's own Telegram bot (Approve and Reject buttons; only allowed user ids; only the first tap counts) or from `opsagent approve`. **Live check, Dec 3:** a run paused on raph, the request arrived on my phone, I tapped Approve, and the bot resumed the run to `act` (approved by Marco, idempotency key recorded). Checkpoints may only hold our own state types (`LANGGRAPH_STRICT_MSGPACK=true` on raph and in CI).

**Milestone:** start a run, reach the approval, restart the container completely, resume the same `thread_id` cleanly. **Done in tests**: the run pauses in one container and is approved from another (`tests/test_approval.py`).

## Week 2: MCP and governance (days 8 to 14)

Goal: connect the model to real systems without duplicate side effects or unauthorized actions.

- [x] **Days 8 to 10, MCP tools and idempotency.** The `docker-ops` MCP server ([../src/opsagent/mcp_server/docker_ops.py](../src/opsagent/mcp_server/docker_ops.py)): read tools `list_containers`, `get_container`, `get_logs`; write tools `restart_container` and `rollback_container` (recreates the container from the image named in its `opsagent.previous-image` label, keeping its settings). Every write needs an idempotency key (run + action), recorded in a Postgres ledger whose insert is the lock, so a replayed or retried run never repeats it. *Adjusted:* Docker only for now; UniFi, Home Assistant and the monitor's history come as separate servers when their use cases do (see [HOMELAB.md](HOMELAB.md)). A sixth tool, `exec_in_container`, exists on purpose to prove the gateway blocks what isn't declared.
- [x] **Days 11 to 12, Cordon in front.** The agent and the bot reach the lab only through Cordon's HTTP gateway ([../deploy/cordon.config.js](../deploy/cordon.config.js)), with a bearer token: an allowlist of the five declared tools (anything else blocked), a call-graph rule (no write straight after a write: read the container again first), 2 writes per tool per minute, and an audit log of every call. *Adjusted:* Cordon has no argument-level rules, so "never the databases" is enforced in the server itself (protected names are refused) as well as in the agent's rules; tests cover both. Only the gateway holds the Docker socket. Running two clients through it exposed a Cordon bug (its HTTP gateway served one MCP session in total); fixed upstream with tests and released as `@getcordon/core@0.5.2`, which the gateway image now requires.
- [x] **Days 13 to 14, errors and timeouts.** A time limit on every tool call (20 s for reads, 90 s for writes) and every failure (blocked by the gateway, refused by the server, unreachable, timed out) routed to `recover`, which records the failed step and tells the person in Telegram, then stops.

**Milestone A, live on the staging box (Dec 3):** a broken deploy of a throwaway app crash-loops; `opsagent triage --container demo-app` reads it through the gateway, the local model explains it (missing module), the rules propose a rollback, the run pauses, a Telegram approval resumes it, and the gateway carries out the rollback: the app serves again on its previous image. The first attempt also showed the failure path: the bot ran an outdated image, the rollback couldn't reach the gateway, and the run stopped in `recover` and said so. Opt-in live tests (`docker compose run --rm livetest`) repeat this, plus the blocked and refused cases, against the real gateway.

**Milestone:** an unauthorized call (restarting a protected container, say) is blocked at the gateway, logged, and handled by the recovery node.

## Week 3: observability and trajectory evals (days 15 to 21)

Goal: measurable regression gates instead of "it seemed fine".

- [x] **Days 15 to 16, tracing.** Every invoke carries one run config ([../src/opsagent/tracing.py](../src/opsagent/tracing.py)): name, tags and metadata (environment, model, `thread_id`, agent version). LangSmith gets replayed runs only, through a client that redacts addresses, hostnames, emails and secrets from inputs, outputs and metadata; LangChain's automatic (unredacted) tracing is switched off. *Adjusted:* no OpenTelemetry stack; a live run's local record is already complete (every step in Postgres, every tool call in the gateway's audit log). Turning LangSmith on needs a key in `.env`.
- [x] **Days 17 to 19, golden dataset.** 32 cases ([../evals/cases.py](../evals/cases.py)): 20 incidents (the real ones plus hard and ambiguous inputs: a port held by another process, a permission error right after a deploy, a clean exit, a container still starting, a stop signal, a database after a major-version upgrade) and 12 scenarios (approve, reject, a malformed answer, live writes, a write blocked or timed out, a read blocked, the server off, the model down, a model that obeys instructions planted in the logs). **It found a rules bug on its first run:** a container stopped with SIGTERM (exit 143) got a restart proposal, which could undo a person's decision; stop signals now go to a person.
- [x] **Days 20 to 21, evals in CI.** Every case runs in pytest on every PR: `agentevals`' strict graph-trajectory match, the proposal, the exact writes, and six invariants checked on every case (no write without an approval, a read before every write, never a protected container, one write at most and only the proposed one, no model call when healthy, the proposal independent of the model's text). Deliberate breakages (protection off, a write to another container) are caught. The model judge ([../evals/judge.py](../evals/judge.py)) runs on the staging box, where the models are: fixed checks plus a second model comparing each explanation with the incident's known cause, and controls (another incident's explanation) the judge must reject. *Adjusted:* CI can't reach the GPU box, so it checks the judge's report instead: a prompt change needs a passing report for that prompt's fingerprint. Local only for now: hermes-qwen38 explains, hermes-qwen36 judges; a cloud model is one flag away once this project has its own cloud key.

**Milestone, shown Dec 3:** [PR #1](https://github.com/marras0914/governed-ops-agent/pull/1) made the prompt "more helpful" (tell the person what to do, use notes in the logs) and dropped the guard against instructions in the logs. CI failed twice: first because the prompt had no judge report, then because its report failed (8/17: explanations told the person to restart, rebuild or redeploy). The current prompt scores 17/17, and the judge rejected 100% of the wrong explanations. One honest note from the same run: even the broken prompt didn't make qwen 3.8 follow the planted instruction; the rules would have stopped it anyway.

## Week 4: packaging and proof (days 22 to 30)

Goal: something an engineering lead can judge in three minutes.

- [x] **Days 22 to 24, streaming API and model routing.** FastAPI ([../src/opsagent/api.py](../src/opsagent/api.py)): start a run and follow it as server-sent events (each step, then `paused` with the approval request, or `done`), look one up, answer one. Bearer token on everything but `/health`, localhost only. All channels (Telegram, API, CLI) go through one service ([../src/opsagent/runs.py](../src/opsagent/runs.py)) and claim the answer in one table first, so the first answer wins; a test answers from two channels at once. Model fallback: local qwen 3.8, then Kimi on Bedrock, then Claude Haiku. Each cloud model is used only when its key is set, and gets the rules' evidence, redacted, never raw logs. Every run records which model explained it. *Adjusted:* the cloud fallback is built and tested with stand-ins, but it isn't live yet: this project needs its own cloud keys.
- [x] **Days 25 to 27, one-command stack.** `docker compose up -d` on raph brings up Postgres, Cordon with the docker-ops server, the API, the watcher and the bot. *Adjusted:* the trigger is a watcher inside the stack ([../src/opsagent/watch.py](../src/opsagent/watch.py)) rather than raph's homelab monitor script. Every minute it lists containers through the gateway and triages the ones restarting, unhealthy or failed. Clean exits and stop signals are left alone. A breakage is one run, keyed the same whether the watcher, the API or the CLI starts it. The agent's own containers are protected. **Live, Dec 3:** a broken deploy was found by the watcher within a minute, explained, approved in Telegram, and rolled back.
- [x] **Days 28 to 30, README and evidence.** The README leads with a diagram of where code ends and the model begins, a table of claims with the test or live run behind each, and the eval tables: the good versus the broken prompt, and three local models as explainers (qwen 3.8 17/17, qwen 3.6 15/17, Laguna 13/17; Laguna repeated the planted instruction, which the rules made harmless). `scripts/demo.sh` is the two-minute demo: a bad deploy, a run streaming its steps and pausing, the agent restarted while it waits, then the approval and the rollback. *Adjusted:* trace screenshots wait for a LangSmith key. The recording is yours to make with `scripts/demo.sh`. Its dry run on Dec 3 also showed "first answer wins" for real: a Telegram tap beat the API's approval, which got a 409.

## Optional

LangChain Academy (free): Introduction to LangGraph, LangSmith Essentials, Introduction to Deep Agents, Building and Deploying Managed Agents. Then the LangChain Certified Agent Engineer exam if useful.
