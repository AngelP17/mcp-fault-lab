# Claim-to-proof matrix

Scope is the MCP Python SDK (`mcp` on PyPI) and this synthetic harness. The lab uses Python, the MCP SDK, OpenTelemetry and HTTP, and the upstream evidence is a python-sdk issue. Cross-SDK compatibility is not claimed. Real-model adversarial evaluation is a later tranche; `fault_lab/agent_security.py` stays a synthetic dispatcher reference.

| Claim | Evidence |
|---|---|
| HTTP faults, stalls, dropped connections and malformed payloads | fault_lab/scenarios.py and chaos_proxy.py |
| Same-session recovery and teardown observations | fault_lab/run.py; generated report.json |
| Cancellation, resource cleanup, and session lifecycle boundaries | fault_lab/lifecycle.py; chaos proxy releases a stall when the client disconnects; tests/test_lifecycle.py. On MCP 2.3.0, auto mode releases the stalled request cycles; legacy mode cancellation leaves that session's HTTP cycles until process shutdown and is recorded as WARN `session_resources_linger`, not as a second transport-defect claim |
| Session-killing transport defect | repros/transport_error_kills_client.py; [upstream issue](https://github.com/modelcontextprotocol/python-sdk/issues/3522) |
| A tool call whose reply is lost ran exactly once; what the caller gets instead, per mode (mcp 2.3.0 and 2.4.1, 2026-12-24) | `lost_reply` in fault_lab/scenarios.py; executions counted by the server in fault_lab/server.py; "Lost replies" in the generated report.md; tests/test_lost_reply.py, including a caller that retries and is caught writing twice |
| Allowlist dispatcher rejects 10 hostile or malformed proposals and accepts 2 valid ones | `python -m fault_lab.agent_security`; `.github/workflows/agent-security.yml`. Synthetic dispatcher, no model, not an SDK result |
| Trace capture | generated report.json spans |
| Versioned regression classification | scripts/classify_report.py; tests/test_classify_report.py |
| Repeated runs report flake rates | `--repeats`; fault_lab/evidence.py; tests/test_evidence.py |
| Reproducible baseline pins every transitive dependency | requirements-baseline.lock (CPython 3.13, manylinux x86_64); scripts/check_baseline_lock.py |
| Dated results name the exact SDK version | report `meta.mcp`, `meta.ran_at`, `meta.distributions`; scripts/publish_versions.py |
| Results are compared across those exact versions | scripts/compare_reports.py and the `compare` CI job |

The baseline profile installs the lockfile with hashes. The latest profile is a floating canary: its published version list is exact for that run and is not a second lock. The last CI outcome quoted in the README is the scheduled run of 2026-12-21 (mcp 2.3.0 against 2.4.0). The `lost_reply` table comes from local runs of both profiles on 2026-12-24 (mcp 2.3.0 and 2.4.1). The checked-in October 2026 sample remains a dated historical report. All data and servers are synthetic.
