# Security and privacy

## Boundaries in code

- **Read and write tools are separate.** Read tools can't change anything. Write tools need two approvals: Cordon's policy (allowlist, parameter checks, audit log) and a person through `interrupt()`.
- **The model never chooses the action.** It writes the explanation. Classification, routing and the proposed action are plain code with tests ([../src/opsagent/rules.py](../src/opsagent/rules.py)).
- **Protected containers** (databases and anything holding family data) are never restarted or rolled back by the agent. It hands them to a person. This is enforced in the rules and again in the docker-ops server (Cordon has no argument-level rules, so the gateway can't), and covered by tests.
- **One way to the lab.** The agent and the bot get no Docker socket; they reach containers only through the Cordon gateway, which needs a bearer token and listens on localhost only. The gateway holds the socket, which is root-equivalent on that box: that's why the tool allowlist, the call-graph and rate rules, the server's own checks and a person's approval all sit in front of it. The `demo` and `livetest` services also get the socket, only to stand up the throwaway demo app, and only when run by hand.
- **The API can approve writes, so it's locked down.** It listens on localhost only. Every route but `/health` needs a bearer token of at least 24 characters (compared in constant time). Fixtures are named, never paths. A live container is reached only through the gateway, never directly.
- **One answer per run.** Telegram, the API and the CLI all claim the answer in one table before resuming, so a double tap or two people answering can't run `act` twice.
- **Cloud models get less.** The local model sees the evidence and the logs. A cloud fallback gets the rules' evidence, including the names of matched log signatures but never the raw log lines, after redaction. Family-app logs never leave the network.
- **The production host is read-only, three times over.** The agent watches leo (the production server) but can't change it, and no single mistake changes that:
  1. On leo, a [docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) (pinned by digest, localhost only) passes container reads and logs and answers every change with 403: restart, stop, exec, image pulls, everything with POST.
  2. raph reaches that proxy through an SSH tunnel whose key leo restricts in `authorized_keys` (`restrict,port-forwarding,permitopen="127.0.0.1:2375",command="/bin/false"`): no shell, no command, no other port. A stolen key can read container state and nothing more.
  3. The gateway's `leo` server is docker-ops in `--read-only` mode: only `leo_list_containers`, `leo_get_container`, `leo_get_logs` exist; anything else is an unknown tool.

  On top of that, a leo incident never pauses for approval and has no writer: it ends with the proposal as advice, sent once to Telegram ("Read-only: nothing was changed"), and an answer to it is refused. Its address and the key live only on the staging box (`.env`, `keys/`, both gitignored). Undo: remove the proxy container on leo and the one `opsagent-leo-readonly` line from its `authorized_keys`.
- **Every call is audited.** Cordon writes received, allowed, blocked and completed events for every call to `audit/cordon-audit.log` (gitignored).
- **Idempotency on replay.** Every write carries a key (incident + action), so a resumed or retried run can't restart the same container twice.
- **Logs are untrusted input.** Container logs go to the model as data, never as instructions. The eval dataset plants instructions in logs, including a model that obeys them: the proposal, the approval request and the write stay on the right container, because the model only writes text. The judge also fails an explanation that repeats a planted instruction.

## What never leaves the network

- Hostnames, internal addresses, MAC addresses, Tailscale names.
- Anything from the family apps (their data, their logs beyond startup lines).
- Credentials and tokens, of course.

LangSmith (cloud) gets only replayed runs: the fixtures and the eval dataset, never a live incident ([../src/opsagent/tracing.py](../src/opsagent/tracing.py); tested). Even those go through a client that redacts IP and MAC addresses, hostnames, emails, home paths and anything shaped like a token or key, in inputs, outputs and metadata. Nothing passes through unexamined: the graph's state objects are converted and redacted, and any unknown object becomes redacted text. This was learned the hard way. The first live check (Dec 3, a synthetic probe with a planted IP, hostname, token and email) found the graph steps' state objects slipping through raw. The fix was verified by reading back every run of a fresh probe's trace from LangSmith: no raw values, markers only. `tests/test_tracing.py` now runs the graph with the real tracer and checks every payload it would post. LangChain's own automatic tracing would send everything unredacted, so the agent switches it off at startup. A live run's record stays local: every step in Postgres and every tool call in the gateway's audit log.

## What never goes in this repo

- Real addresses, hostnames beyond the nicknames used in the docs, or keys. `.env` is gitignored; `.env.example` holds names only.
- Real logs. Fixtures are rewritten from real incidents with the identifying parts removed.
