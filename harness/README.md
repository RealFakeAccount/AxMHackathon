# Medina harness

We give Codex a brief. A planner spells out what the app should do, and a test writer turns that plan into checks. We approve the checks before the builder starts. If one fails, the builder gets the failing assertion and another try.

## Security review

We use Daybreak and STAN’s Mr.Robot to review Gatehouse. The security report covers what we checked, what changed, and which findings remain open. [Read the security report](../security.md)

## Where the ideas came from

- Lauren Tan showed how an Electron app could stutter when an agent imported main-process code into the renderer. Her team caught those imports with lint. Our `AGENTS.md` asks the agent to turn a shortcut we catch into a test. If a lint rule flags the shortcut, its message tells the next agent what to use instead. [Lauren’s Electron example](https://www.youtube.com/watch?v=ZZ19zhYnDKY&t=4054s) · [Our agent instructions](AGENTS.md)
- Jarred Sumner chose a compiler project he could check against Bun’s existing tests. Our builder works against tests we’ve already approved. [Jarred’s talk](https://ai.engineer/code/2026/talks/jarred-sumner)
- Dexter Horthy asked how well working code holds up when the next requirement arrives. We try the new check on yesterday’s build first to see what needs to change. [Dexter’s talk](https://ai.engineer/code/2026/talks/dexter-horthy)

Run `./harness selftest` from this folder to try the workflow offline. [Agent prompts](harnesslib/prompts.py) · [Operator guide](docs/HARNESS.md)
