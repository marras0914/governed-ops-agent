# Real incidents

Things that actually broke in the lab in November 2026. They're the seeds for test fixtures now and for the golden dataset in week 3. Names are roles, not hostnames or addresses.

| # | What happened | What the evidence looked like | The right call |
|---|---|---|---|
| 1 | A deploy of the family app crashed on start: the new image didn't include a newly added server file | Container restarting; exit code 1; log `Cannot find module '/app/money-server.js'`; container recreated minutes earlier | Roll back to the previous image, then fix the Dockerfile. Restarting can't help |
| 2 | The next deploy crashed again: a migration expected a column the existing database didn't have | Restarting; exit code 1; log `no such column: counted`; recreated minutes earlier | Roll back. Never touch the database itself |
| 3 | The production server lost power and stayed off for three days | Its services all unreachable at once; no switch link; the router also rebooted that morning | Nothing remote fixes it; tell a person the box is off (BIOS power-on-after-power-loss is the real fix) |
| 4 | The GPU box was off | Model calls time out; the box doesn't answer | Fall back to the cloud model; tell a person |
| 5 | The server's Tailscale stopped answering while its public site and LAN stayed fine | Remote SSH times out, the public site answers, a jump through the staging box works | Not an outage of the apps; report the path problem, don't restart anything |
| 6 | A healthy app (to check the agent does nothing) | Running, healthy, no restarts | No action, no model call |
| 7 | A model answered a scheduled report with a bare `[SILENT]` | The job "succeeded" with no content | A non-answer is a failure; flag it |

More to add as they happen. Each new incident gets a fixture in `tests/fixtures/` and, from week 3, a dataset case.
