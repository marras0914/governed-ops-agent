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

- [ ] **Days 8 to 10, MCP tools and idempotency.** Read tools (container state and logs, UniFi client and port status, Home Assistant entity states, the monitor's history) and write tools (restart, roll back to the previous image, cycle a switch port) as MCP servers. Every write carries an idempotency key (incident + action), so a replay never repeats it.
- [ ] **Days 11 to 12, Cordon in front.** All tool calls go through Cordon: allowlist per tool, parameter validation (for example, only containers in the allowlist; never the databases), and an audit log.
- [ ] **Days 13 to 14, errors and timeouts.** A timeout per node, and errors routed to a recovery node (tell the person, stop) instead of crashing the run.

**Milestone:** an unauthorized call (restarting a protected container, say) is blocked at the gateway, logged, and handled by the recovery node.

## Week 3: observability and trajectory evals (days 15 to 21)

Goal: measurable regression gates instead of "it seemed fine".

- [ ] **Days 15 to 16, tracing.** LangSmith with stable run metadata (environment, model, `thread_id`), redacted per [SECURITY.md](SECURITY.md). Local OpenTelemetry for live runs.
- [ ] **Days 17 to 19, golden dataset.** 20 to 30 cases from [INCIDENTS.md](INCIDENTS.md) plus ambiguous inputs, tool failures, and prompt injection planted in container logs.
- [ ] **Days 20 to 21, evals in CI.** `agentevals` with pytest: strict trajectory checks (read and policy tools always before writes, never outside scope) and an LLM judge for the explanation. GitHub Actions runs it on every PR. Compare local and cloud models with the same suite.

**Milestone:** every PR gets a pass/fail score, and a deliberately broken prompt fails it.

## Week 4: packaging and proof (days 22 to 30)

Goal: something an engineering lead can judge in three minutes.

- [ ] **Days 22 to 24, streaming API and model routing.** FastAPI with typed event streaming that surfaces interrupts; model fallback local, then Kimi, then Haiku.
- [ ] **Days 25 to 27, one-command stack.** `docker compose up` brings up the API, Postgres, the MCP servers and Cordon. Runs on raph; the monitor on raph starts runs.
- [ ] **Days 28 to 30, README and evidence.** A diagram of where code ends and the model begins; trace screenshots (synthetic incidents); a before and after eval table; a two-minute recording of a run pausing for approval, surviving a restart and resuming.

## Optional

LangChain Academy (free): Introduction to LangGraph, LangSmith Essentials, Introduction to Deep Agents, Building and Deploying Managed Agents. Then the LangChain Certified Agent Engineer exam if useful.
