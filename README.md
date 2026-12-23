# mcp-fault-lab

[![MCP regression evidence](https://github.com/AngelP17/mcp-fault-lab/actions/workflows/regression.yml/badge.svg?branch=main)](https://github.com/AngelP17/mcp-fault-lab/actions/workflows/regression.yml)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](requirements-baseline.lock)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Upstream impact:** the transport-error variants and standalone repro from this harness are posted on [modelcontextprotocol/python-sdk #3522](https://github.com/modelcontextprotocol/python-sdk/issues/3522#issuecomment-6307312577). See [Results](#results-on-mcp-230-2026-10-20).

Runs the MCP Python SDK client through real network failures with OpenTelemetry tracing on, and reports what breaks. Everything is synthetic: a toy MCP server, a fault-injecting proxy, no real data.

```
client (mcp.Client) ──> chaos proxy (fault_lab/chaos_proxy.py) ──> MCPServer (fault_lab/server.py)
          └── OTel: MCP client span ─> httpx2 span        server span (linked via _meta traceparent)
```

The proxy only faults `tools/call`, so the handshake and the recovery call in each scenario stay clean. Each scenario:

1. connects, warms up with `echo`
2. turns the fault on, makes the target call under a hang budget
3. turns the fault off, calls `echo` again on the same session (did it recover?)
4. closes the client (did teardown hang?)
5. checks the outcome against what a well-behaved client should do, plus the spans

## Run

```bash
pip install -r requirements-baseline.lock --require-hashes   # reproducible baseline, every transitive pin
python -m fault_lab.run --profile baseline --repeats 3       # fault catalog, lifecycle probes, flake rates
python -m fault_lab.run --only truncate_json --modes auto
python -m fault_lab.run --otlp http://localhost:4318          # also send traces to Jaeger / Tempo / Grafana
python repros/transport_error_kills_client.py                 # minimal standalone repro, no proxy
```

Output goes to `out/`: `report.md` (table + findings), `report.json` (every exception, span, and log line), `harness.log`.

Exit code is 1 if any FAIL check fired, so it can run in CI against new SDK releases.

## Scenarios

See `fault_lab/scenarios.py`. HTTP 401/403/404/429/500/502/503, JSON-RPC error bodies on 500, stalls with and without timeouts, slow upstream, connection drops mid SSE and mid JSON, HTML or empty bodies, tool crashes and timeouts. Add a `Scenario(...)` line to add a case; new fault kinds go in `ChaosProxy._apply`.

## Results on mcp 2.3.0 (2026-10-20)

| finding | level | status upstream |
|---|---|---|
| A transport error on one POST (connection drop mid JSON body, or server gone) escapes `async with Client` as an ExceptionGroup and kills the session | FAIL | Already reported as [python-sdk #3522](https://github.com/modelcontextprotocol/python-sdk/issues/3522) and [#3560](https://github.com/modelcontextprotocol/python-sdk/issues/3560); additional variants and repro posted on #3522. Same code on `main` @ 2af9e30. |
| Non-2xx statuses other than 404 all become `-32603 "Server returned an error response"`; 401, 403, 429, 502, 503 are indistinguishable from 500 and the HTTP status is not in the error | WARN | Known; tracked around python-sdk #2110 / #1742 (typed errors). The httpx2 OTel span does carry the real status, so traces show it even though callers can't. |
| No default request timeout: a stalled upstream blocks `call_tool` forever unless `read_timeout_seconds` is set; the cancelled call's client span ends with status UNSET | INFO | Not checked upstream yet. Probably by design for the timeout; the UNSET span is worth asking about. |
| Gateway 404 mid-call: auto mode reports `-32601 Not Found`, legacy reports `-32600 Session terminated` | INFO | Matches the code comments; mention only if it bites someone. |

Handled well: truncated SSE, HTML or empty JSON bodies, JSON-RPC error bodies on 500, timeouts, tool crashes (no internal detail leaked), session recovery after every non-transport fault.

## Rules

- Synthetic servers and data only. Never point this at production systems or paste private code into a repro.
- Before filing: re-run on `main`, search open and closed issues for the symptom, reduce to a standalone repro.
- If it's already reported, add evidence to the existing issue instead of opening a duplicate.

## Scope

The harness drives the MCP Python SDK only. It does not claim compatibility with the TypeScript SDK or any other language SDK. Real-model adversarial evaluation is out of scope for this lab.

## Regression CI

The baseline profile installs `requirements-baseline.lock`, which pins MCP 2.3.0 and every transitive distribution with hashes for CPython 3.13 on manylinux x86_64. The latest profile installs `requirements.txt` and is a floating canary, not a second lock. Each run repeats every scenario three times, records a flake rate, and publishes `versions.md` with the exact SDK version, the date, and the resolved distributions. A follow-up job compares the baseline and canary verdicts and fails on a regression or a new flake. Known session-killing transport failures in `truncate_json` are classified XFAIL; new failures fail CI, missing fault application is ERROR, and fixed known failures are XPASS. Historical October findings are not statements about current SDK behavior. See [claim-to-proof matrix](docs/CLAIMS.md).

Lifecycle probes (`cancel_inflight`, `cancel_stalled_session`, `reopen_session`) cancel an in-flight call, require the stalled ASGI request to release when the client disconnects, and check that a closed session cannot be reused while a new session can.

## Upstream research

- [SDK issue #3522: original contributed variants and standalone repro](https://github.com/modelcontextprotocol/python-sdk/issues/3522#issuecomment-6307312577).
- [Related reliability investigation: Langfuse S3 idle sockets](docs/related-research/langfuse-s3.md). Separate experiment, not an MCP SDK finding.
