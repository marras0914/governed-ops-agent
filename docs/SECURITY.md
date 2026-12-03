# Security and privacy

## Boundaries in code

- **Read and write tools are separate.** Read tools can't change anything. Write tools need two approvals: Cordon's policy (allowlist, parameter checks, audit log) and a person through `interrupt()`.
- **The model never chooses the action.** It writes the explanation. Classification, routing and the proposed action are plain code with tests ([../src/opsagent/rules.py](../src/opsagent/rules.py)).
- **Protected containers** (databases and anything holding family data) are never restarted or rolled back by the agent. It hands them to a person. This is enforced in the rules and again in the docker-ops server (Cordon has no argument-level rules, so the gateway can't), and covered by tests.
- **One way to the lab.** The agent and the bot get no Docker socket; they reach containers only through the Cordon gateway, which needs a bearer token and listens on localhost only. The gateway holds the socket, which is root-equivalent on that box: that's why the tool allowlist, the call-graph and rate rules, the server's own checks and a person's approval all sit in front of it. The `demo` and `livetest` services also get the socket, only to stand up the throwaway demo app, and only when run by hand.
- **Every call is audited.** Cordon writes received, allowed, blocked and completed events for every call to `audit/cordon-audit.log` (gitignored).
- **Idempotency on replay.** Every write carries a key (incident + action), so a resumed or retried run can't restart the same container twice.
- **Logs are untrusted input.** Container logs go to the model as data, never as instructions. The eval dataset plants instructions in logs, including a model that obeys them: the proposal, the approval request and the write stay on the right container, because the model only writes text. The judge also fails an explanation that repeats a planted instruction.

## What never leaves the network

- Hostnames, internal addresses, MAC addresses, Tailscale names.
- Anything from the family apps (their data, their logs beyond startup lines).
- Credentials and tokens, of course.

LangSmith (cloud) gets only replayed runs: the fixtures and the eval dataset, never a live incident ([../src/opsagent/tracing.py](../src/opsagent/tracing.py); tested). Even those go through a client that redacts IP and MAC addresses, hostnames, emails, home paths and anything shaped like a token or key, in inputs, outputs and metadata. LangChain's own automatic tracing would send everything unredacted, so the agent switches it off at startup. A live run's record stays local: every step in Postgres and every tool call in the gateway's audit log.

## What never goes in this repo

- Real addresses, hostnames beyond the nicknames used in the docs, or keys. `.env` is gitignored; `.env.example` holds names only.
- Real logs. Fixtures are rewritten from real incidents with the identifying parts removed.
