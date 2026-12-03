# The homelab as the testbed

The original blueprint is in [sources/homelab-blueprint.md](sources/homelab-blueprint.md). This is the version for the lab that actually exists.

## What's in the lab

| Box | Role | Matters here because |
|---|---|---|
| **nuc** | Production: Docker apps (the family hub, a meal planner, a knowledge base, DNS filtering), the Hermes agent and its Telegram bot | The containers the agent will diagnose. Read-only tools only until week 2's gateway is in place |
| **donnie** | GPU box running Ollama (qwen 3.6 and 3.8, Laguna) | Local inference: routine triage costs nothing |
| **raph** | Staging and monitoring: a staging Hermes, nightly backups, a 5-minute health monitor that messages Telegram on changes | Where this project runs. The monitor becomes the trigger |
| **UniFi gateway** | Network, DHCP, switch ports | Read: client and port state. Write (gated): cycle a port |
| **Home Assistant** | Devices and automations | Read: entity states and availability. Write (gated): reload an integration |

Cloud: Kimi K3.1 on AWS Bedrock as the model fallback (Claude Haiku after it). Cordon is the MCP gateway.

## How the pieces map

| Layer | Here |
|---|---|
| Inference | Ollama on donnie for triage and explanations. A cloud model only when the local one fails or for multi-step reasoning, behind the same interface |
| Runtime and state | LangGraph service plus Postgres (`PostgresSaver`) in Docker Compose on raph |
| Read tools (MCP) | Container state and logs, UniFi client and port status, Home Assistant entity states, the monitor's state history |
| Write tools (MCP, gated) | Restart a container, roll back to the previous image, cycle a switch port, reload a Home Assistant integration. Each needs Cordon's policy **and** a person's approval through `interrupt()` |
| Approvals | Telegram buttons from the existing bot (approve, reject, reason) |
| Trigger | raph's monitor, on a state change, starts a run instead of only sending a message |

## Use cases, in order

**Rule of thumb from the blueprint, kept:** don't replace automations that already work (leak alerts, light schedules, the monitor's own alerts). The agent is for multi-step triage and correlation where fixed rules fall short.

1. **Container and update triage (first; days 1 to 14).** A container is crash-looping, unhealthy or has exited. The agent reads its state, exit code, restart count and last logs, checks whether the container or image changed recently, and classifies it by rules. The model writes a short explanation. Policy decides the proposal: roll back if a recent change broke it and a previous image exists, restart if it hung without a change, otherwise hand it to a person. Real cases: a deploy whose image was missing a file, and a migration that expected a column the old database didn't have.
2. **Host down correlation (week 3 or 4).** The monitor says a box stopped answering. The agent separates "the box is off" (no ARP, no switch port link, no DHCP lease), "the box is up but the network path is broken" (port up, Tailscale silent) and "the app is down but the box is up". Real cases: a power cut that left the server off for three days; Tailscale on the server going silent while its public site stayed up.
3. **Home Assistant anomaly (stretch).** A device goes unavailable or a sensor jumps. Correlate battery, mesh status and recent logs; offer one remediation.

## What stays out

- The family apps' data. Tools read container state and logs, never app databases.
- Anything financial. No tool touches the money features or bank sync.
- The databases themselves: never restarted or rolled back by the agent (protected in policy, in code and at the gateway).
