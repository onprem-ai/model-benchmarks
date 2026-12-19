# Instructions for agents

## The primary user of what we build here is an agent

Every app and tool in this repository is built for an agent first and for humans second:

- **MCP first.** Everything an app can do is a typed MCP tool before it is a button. The human UI is a
  second client of the same service layer, never the place where a capability lives alone.
- **Better than SSH.** Build each tool so that an agent would rather use it than log into the machine:
  one call for the whole picture, waiting for a change instead of sleep-polling, logs, files and live
  output of a job readable through the tool, and a quick real check before anything expensive starts.
- **Typed and documented.** Named parameters with descriptions, defaults and limits, and a typed
  result (output schema). No opaque `body: dict`. Server instructions describe the usual workflow.
- **Compact answers.** Summaries and counts by default; details on request (limit, offset, a single
  item). Things are referenced by name where a name is unique (models, benchmarks, `latest` run), not
  only by id.
- **Errors name the next step.** A refusal says what is wrong and what to call or change next.
- **Secrets never come back.** Keys go in, they are never returned by any tool.

## bench-app

`app/` runs the accuracy index against any OpenAI-compatible API (see `app/README.md`). Its MCP server
is at `http://127.0.0.1:8400/mcp/` once the stack runs; `.mcp.json` in the repository root registers it
for agents working here. Start with the tool `overview`.

New features go into `app/src/bench_app/service.py`, then as a tool into `tools.py`, then, if a human
needs it, into the REST API (`api.py`) and the dashboard.

## Human UIs

Every human UI follows `docs/ui-style.md` (frameless compartments, one large number per fact, actions on
hover, frozen name column in wide tables). Render a page and look at it before it ships.
