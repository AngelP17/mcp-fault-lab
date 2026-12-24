"""Run every fault scenario against a real MCP server through the chaos proxy.

    python -m fault_lab.run                      # all scenarios, both protocol modes
    python -m fault_lab.run --only http_401 stall_with_timeout
    python -m fault_lab.run --modes legacy --hang-budget 10
    python -m fault_lab.run --otlp http://localhost:4318   # also ship traces to Jaeger/Tempo

Writes report.md (human) and report.json (machine) to --out.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import socket
import sys
import time
from collections import Counter
from dataclasses import asdict
from importlib.metadata import distributions, version
from pathlib import Path
from typing import Any

import anyio
import uvicorn
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import REQUEST_TIMEOUT
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from .baseline_lock import IGNORED_DISTRIBUTIONS, environment_mismatches, parse_lock, runtime_mismatches
from .chaos_proxy import ChaosProxy
from .evidence import aggregate_runs
from .scenarios import CATALOG, Scenario
from .server import CRASH_SECRET, WRITES, build_server

EXPORTER = InMemorySpanExporter()


# --------------------------------------------------------------------------- setup


def setup_tracing(otlp: str | None) -> None:
    provider = TracerProvider(resource=Resource.create({"service.name": "mcp-fault-lab"}))
    provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
    if otlp:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp.rstrip("/") + "/v1/traces")))
    trace.set_tracer_provider(provider)
    HTTPX2ClientInstrumentor().instrument()


class LogCollector(logging.Handler):
    """Keeps WARNING+ records from the SDK so we can see errors that were logged instead of raised."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("mcp"):
            self.records.append(record)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def serve(app: Any, port: int, lifespan: str) -> uvicorn.Server:
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                         lifespan=lifespan, timeout_graceful_shutdown=1)
    server = uvicorn.Server(cfg)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    asyncio.get_running_loop().create_task(server.serve())
    for _ in range(250):
        if server.started:
            return server
        await asyncio.sleep(0.02)
    raise RuntimeError(f"server on :{port} did not start")


# --------------------------------------------------------------------------- one run


def describe_exc(e: BaseException) -> dict[str, Any]:
    d: dict[str, Any] = {"type": f"{type(e).__module__}.{type(e).__qualname__}", "message": str(e)[:400]}
    err = getattr(e, "error", None)
    if err is not None:
        d["code"] = getattr(err, "code", None)
        d["rpc_message"] = getattr(err, "message", None)
        d["data"] = getattr(err, "data", None)
    if isinstance(e, BaseExceptionGroup):
        d["group"] = [describe_exc(x) for x in e.exceptions]
    return d


def span_dict(s: ReadableSpan) -> dict[str, Any]:
    return {
        "name": s.name,
        "kind": s.kind.name,
        "status": s.status.status_code.name,
        "status_description": s.status.description,
        "trace_id": f"{s.context.trace_id:032x}",
        "span_id": f"{s.context.span_id:016x}",
        "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
        "attributes": {k: v for k, v in (s.attributes or {}).items()},
        "duration_ms": round(((s.end_time or 0) - (s.start_time or 0)) / 1e6, 1),
    }


async def call_once(client: Client, sc: Scenario, budget: float) -> dict[str, Any]:
    t0 = time.perf_counter()
    out: dict[str, Any]
    try:
        with anyio.fail_after(budget):
            res = await client.call_tool(sc.tool, sc.args, read_timeout_seconds=sc.read_timeout)
        text = " ".join(getattr(c, "text", "") for c in res.content)[:300]
        out = {"outcome": "tool_error" if res.is_error else "ok", "result_text": text}
    except TimeoutError:
        out = {"outcome": "hang"}
    except MCPError as e:
        out = {"outcome": "timeout" if e.error.code == REQUEST_TIMEOUT else "error", "exception": describe_exc(e)}
    except Exception as e:  # noqa: BLE001 - we want to see exactly what leaks out
        out = {"outcome": "error", "exception": describe_exc(e)}
    out["elapsed_s"] = round(time.perf_counter() - t0, 2)
    return out


async def run_scenario(sc: Scenario, mode: str, url: str, proxy: ChaosProxy,
                       logs: LogCollector, budget: float) -> dict[str, Any]:
    run: dict[str, Any] = {"scenario": sc.id, "title": sc.title, "mode": mode, "expect": sc.expect}
    proxy.fault = None
    proxy.applied.clear()
    EXPORTER.clear()
    logs.records.clear()
    WRITES.clear()
    teardown_clean = False
    target_spans: list[dict[str, Any]] = []
    t0 = time.perf_counter()

    try:
        with anyio.move_on_after(budget * 3) as outer:
            async with Client(url, mode=mode, cache=None) as client:
                run["protocol_version"] = client.protocol_version
                with anyio.fail_after(budget):
                    await client.call_tool("echo", {"text": "warmup"})
                EXPORTER.clear()

                proxy.fault = sc.fault
                t0 = time.perf_counter()
                run.update(await call_once(client, sc, budget))
                proxy.fault = None
                run["fault_applied"] = bool(proxy.applied)
                target_spans = [span_dict(s) for s in EXPORTER.get_finished_spans()]
                run["logged_errors"] = [f"{r.name}: {r.getMessage()[:160]}" for r in logs.records]

                # Does the same session still work once the fault clears?
                rec = await call_once(client, Scenario("recovery", "recovery", "ok"), budget)
                run["recovered"] = rec["outcome"] == "ok"
                run["recovery"] = rec
            teardown_clean = True
        run["teardown_clean"] = teardown_clean and not outer.cancelled_caught
    except Exception as e:  # noqa: BLE001
        # An error escaped the `async with Client` block itself: the transport's task
        # group died and took the whole session (and the in-flight call) down with it.
        run["client_context_error"] = describe_exc(e)
        run["teardown_clean"] = True
        run.setdefault("outcome", "client_crashed")
        run.setdefault("elapsed_s", round(time.perf_counter() - t0, 2))
        run["fault_applied"] = bool(proxy.applied)
        run["recovered"] = False
        run["recovery"] = "client context already dead"
        run["logged_errors"] = [f"{r.name}: {r.getMessage()[:160]}" for r in logs.records]
        target_spans = target_spans or [span_dict(s) for s in EXPORTER.get_finished_spans()]
    proxy.fault = None
    if sc.tool == "record_write":
        # Counted after recovery and teardown, so a resend at any point in the session shows up.
        run["executions"] = len(WRITES)

    # Late-finishing spans (e.g. the server span of a stalled call) arrive after teardown.
    late = [span_dict(s) for s in EXPORTER.get_finished_spans()]
    run["spans"] = target_spans
    client_span = next((s for s in target_spans if s["kind"] == "CLIENT" and s["name"].startswith("MCP send tools/call")), None)
    run["client_span"] = client_span
    if client_span:
        tid = client_span["trace_id"]
        pool = list({s["span_id"]: s for s in target_spans + late}.values())
        run["server_span"] = next((s for s in pool if s["kind"] == "SERVER" and s["trace_id"] == tid), None)
        run["http_spans"] = [s for s in pool if s["kind"] == "CLIENT" and s["trace_id"] == tid
                             and s["name"] != client_span["name"]]
    run["checks"] = evaluate(sc, run)
    return run


# --------------------------------------------------------------------------- checks


def chk(level: str, name: str, detail: str) -> dict[str, str]:
    return {"level": level, "check": name, "detail": detail}


def _leaf(exc: dict[str, Any]) -> dict[str, Any]:
    while exc.get("group"):
        exc = exc["group"][0]
    return exc


def evaluate(sc: Scenario, r: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    oc = r.get("outcome")
    exc = r.get("exception") or {}

    if r.get("lifecycle_timeout"):
        out.append(chk("FAIL", "lifecycle_timeout", str(r["lifecycle_timeout"])))
        return out

    if r.get("resource_leak"):
        out.append(chk("FAIL", "resource_leak", str(r["resource_leak"])))
    if r.get("resource_warning"):
        out.append(chk("WARN", "session_resources_linger", str(r["resource_warning"])))

    if sc.fault is not None and not r.get("fault_applied"):
        out.append(chk("FAIL", "fault_not_applied", "harness problem: proxy never saw the tools/call"))

    if sc.fault is not None and sc.fault.kind == "lost_reply" and r.get("fault_applied"):
        n = r.get("executions", 0)
        if n == 0:
            out.append(chk("FAIL", "fault_not_applied", "harness problem: the write never ran, so no reply was lost"))
        elif n > 1:
            out.append(chk("FAIL", "duplicate_execution",
                           f"one call_tool ran the write {n} times: the call was resent after its reply was lost"))

    if sc.lifecycle and not r.get("closed_session_rejected", False):
        out.append(chk("FAIL", "closed_session_still_usable",
                       "the client session stayed usable after the context manager exited"))

    if r.get("client_context_error"):
        leaf = _leaf(r["client_context_error"])
        out.append(chk("FAIL", "transport_error_kills_client",
                       f"a fault on ONE request escaped `async with Client` as {leaf['type']}: {leaf['message'][:160]} "
                       f"(the call itself ended as {oc!r}); the whole session is gone instead of that call failing"))
        return out

    if oc == "hang":
        lvl = "INFO" if sc.expect == "hang_info" else "FAIL"
        swallowed = " SDK logged an error but never raised it to the caller." if r.get("logged_errors") else ""
        out.append(chk(lvl, "caller_hangs", f"call blocked for the full hang budget ({r['elapsed_s']}s).{swallowed}"))
    elif sc.expect != "hang_info" and oc != sc.expect:
        out.append(chk("FAIL", "unexpected_outcome", f"expected {sc.expect}, got {oc}: {exc or r.get('result_text')}"))

    if sc.expect == "timeout" and oc == "timeout" and sc.read_timeout and r["elapsed_s"] > sc.read_timeout * 2:
        out.append(chk("WARN", "slow_timeout", f"timeout fired at {r['elapsed_s']}s for a {sc.read_timeout}s budget"))

    if sc.http_status and oc == "error":
        blob = json.dumps(exc, default=str)
        if str(sc.http_status) not in blob:
            out.append(chk("WARN", "http_status_lost",
                           f"caller sees code={exc.get('code')} message={exc.get('rpc_message') or exc.get('message')!r}; "
                           f"HTTP {sc.http_status} is not in the exception message or data"))

    if sc.fault and sc.fault.kind == "http_jsonrpc" and oc == "error":
        if "synthetic upstream overload" not in json.dumps(exc, default=str):
            out.append(chk("WARN", "jsonrpc_body_dropped", "server's JSON-RPC error body was replaced by a generic error"))

    if sc.id == "tool_crash" and CRASH_SECRET in (r.get("result_text") or "") + json.dumps(exc, default=str):
        out.append(chk("FAIL", "crash_detail_leaked", "internal exception text reached the client"))

    cs = r.get("client_span")
    if oc in ("error", "timeout", "hang"):
        if cs is None:
            out.append(chk("WARN", "no_client_span", "no finished CLIENT span for the failed tools/call"))
        elif cs["status"] != "ERROR":
            out.append(chk("WARN", "client_span_not_error",
                           f"client span status is {cs['status']} although the call failed ({oc})"))
    if oc == "tool_error" and cs and cs["status"] == "ERROR":
        out.append(chk("INFO", "tool_error_marks_client_span", "client span ERROR for an is_error result"))

    if cs and sc.fault and sc.fault.kind in ("http", "http_jsonrpc"):
        codes = [s["attributes"].get("http.response.status_code") or s["attributes"].get("http.status_code")
                 for s in r.get("http_spans") or []]
        if not r.get("http_spans"):
            out.append(chk("WARN", "http_span_not_linked", "no HTTP client span in the same trace as the MCP span"))
        elif sc.http_status not in codes:
            out.append(chk("INFO", "http_span_status", f"HTTP span status codes in trace: {codes}"))

    if not r.get("recovered", False):
        level = "FAIL" if sc.lifecycle else "WARN"
        detail = (f"session boundary failed: {r.get('recovery')}" if sc.lifecycle
                  else f"same session failed after the fault cleared: {r.get('recovery')}")
        out.append(chk(level, "session_not_recovered", detail))
    if not r.get("teardown_clean"):
        level = "FAIL" if sc.lifecycle else "WARN"
        out.append(chk(level, "teardown_hang", "closing the client did not finish within the budget"))
    return out


def cross_checks(runs: list[dict[str, Any]]) -> list[dict[str, str]]:
    out = []
    for mode in sorted({r["mode"] for r in runs}):
        by = {r["scenario"]: r for r in runs if r["mode"] == mode}

        def sig(sid: str) -> tuple | None:
            e = (by.get(sid) or {}).get("exception") or {}
            return (e.get("type"), e.get("code"), e.get("rpc_message")) if e else None

        base = sig("http_500")
        same = [s for s in ("http_401", "http_403", "http_429", "http_502", "http_503") if base and sig(s) == base]
        if same:
            out.append(chk("WARN", f"indistinguishable_http_errors[{mode}]",
                           f"{', '.join(same)} surface exactly like http_500 {base}: a caller cannot tell "
                           "auth failure or rate limiting apart from a server crash"))
    return out


def lost_reply_rows(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What ran on the server versus what the caller was told, per mode.

    `same_as_answered_failure` lists the scenarios where the gateway or server did answer
    with an error and the caller got the same exception type, code and data. Message text
    is left out: it is wording, not something a retry policy can rely on. None means no
    answered failure was in this run, so nothing was compared.
    """
    kinds = {s.id: s.fault.kind for s in CATALOG if s.fault}

    def seen(r: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        escaped = r.get("client_context_error")
        return bool(escaped), _leaf(escaped or r.get("exception") or {})

    def signature(r: dict[str, Any]) -> tuple[Any, ...]:
        escaped, e = seen(r)
        return (escaped, e.get("type"), e.get("code"), json.dumps(e.get("data"), default=str))

    def describe(r: dict[str, Any]) -> str:
        escaped, e = seen(r)
        if not e:
            return str(r.get("outcome"))
        code = f" code={e['code']}" if "code" in e else ""
        return f"{e['type']}{code} {e.get('rpc_message') or e['message']!r}{', escaped the client' if escaped else ''}"

    counts: Counter[tuple[Any, ...]] = Counter()
    first: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r in runs:
        if kinds.get(r["scenario"]) == "lost_reply":
            key = (r["scenario"], r["mode"], r.get("executions"), describe(r))
            counts[key] += 1
            first.setdefault(key, r)
    rows = []
    for key, n in counts.items():
        scenario, mode, executions, caller_saw = key
        answered = [r for r in runs if r["mode"] == mode and kinds.get(r["scenario"]) in ("http", "http_jsonrpc")]
        same = sorted({r["scenario"] for r in answered if signature(r) == signature(first[key])})
        rows.append({"scenario": scenario, "mode": mode, "runs": n, "executions": executions,
                     "caller_saw": caller_saw, "same_as_answered_failure": same if answered else None})
    return rows


# --------------------------------------------------------------------------- report


LEVEL_ICON = {"FAIL": "❌", "WARN": "⚠️", "INFO": "ℹ️"}


def write_report(out_dir: Path, runs: list[dict[str, Any]], cross: list[dict[str, str]], meta: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    lost = lost_reply_rows(runs)
    (out_dir / "report.json").write_text(json.dumps({"meta": meta, "cross_checks": cross, "lost_replies": lost,
                                                     "runs": runs}, indent=2, default=str))
    L = [f"# MCP fault lab report", "",
         f"mcp {meta['mcp']} · opentelemetry-sdk {meta['otel']} · Python {meta['python']} · {meta['ran_at']}", "",
         "| scenario | mode | expect | got | time | recovered | flags |", "|---|---|---|---|---|---|---|"]
    for r in runs:
        flags = " ".join(f"{LEVEL_ICON[c['level']]}{c['check']}" for c in r["checks"]) or "✅"
        L.append(f"| {r['scenario']} | {r['mode']} | {r['expect']} | {r.get('outcome')} | {r.get('elapsed_s')}s "
                 f"| {'yes' if r.get('recovered') else 'NO'} | {flags} |")
    flakes = [row for row in aggregate_runs(runs, lambda run: "PASS") if row["flake_rate"]]
    L += ["", "## Flake rates", ""]
    if not flakes:
        L.append(f"No outcome, FAIL-check, recovery or teardown disagreement across {meta.get('repeats', 1)} repeat(s).")
    for row in flakes:
        L.append(f"- **{row['scenario']}** mode={row['mode']}: flake rate {row['flake_rate']:.3f} "
                 f"over {row['repeats']} repeats, outcomes {row['outcomes']}")
    if lost:
        L += ["", "## Lost replies", "",
              "The tool finished on the server and the connection dropped before its reply. The last column lists "
              "scenarios where the gateway or server answered with an error and the caller got the same exception "
              "type, code and data.", "",
              "| scenario | mode | runs | times the write ran | caller saw | same as an answered failure |",
              "|---|---|---|---|---|---|"]
        for row in lost:
            same = row["same_as_answered_failure"]
            L.append(f"| {row['scenario']} | {row['mode']} | {row['runs']} | {row['executions']} | {row['caller_saw']} "
                     f"| {'not compared' if same is None else ', '.join(same) or 'none'} |")
    L += ["", "## Findings", ""]
    items = [(c, None) for c in cross] + [(c, r) for r in runs for c in r["checks"] if c["level"] != "INFO"]
    if not items:
        L.append("Nothing beyond INFO. The SDK handled every scenario the way the catalog expects.")
    for c, r in items:
        where = f" ({r['scenario']}, mode={r['mode']})" if r else ""
        L.append(f"- **{c['level']} {c['check']}**{where}: {c['detail']}")
        if r:
            L.append(f"  - repro: `python -m fault_lab.run --only {r['scenario']} --modes {r['mode']}`")
    L += ["", "## Before filing anything", "",
          "1. Re-run against SDK `main` (`pip install -e path/to/python-sdk`) to make sure it is not already fixed.",
          "2. Search open AND closed issues/PRs for the symptom, not just the title.",
          "3. Reduce to a standalone repro (no proxy if possible) and include versions.",
          "4. Propose a fix shape and offer to PR it; do not open a PR before a maintainer agrees on the shape.", ""]
    (out_dir / "report.md").write_text("\n".join(L))


# --------------------------------------------------------------------------- main


async def amain(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=out_dir / "harness.log", filemode="w", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logs = LogCollector()
    logging.getLogger().addHandler(logs)
    setup_tracing(args.otlp)

    if args.repeats < 1:
        print("--repeats must be >= 1", file=sys.stderr)
        return 2
    chosen = [s for s in CATALOG if not args.only or s.id in args.only]
    if args.only and len(chosen) != len(args.only):
        known = {s.id for s in CATALOG}
        print(f"unknown scenario(s): {sorted(set(args.only) - known)}", file=sys.stderr)
        return 2

    up_port, px_port = free_port(), free_port()
    mcp_server = build_server()
    up = await serve(mcp_server.streamable_http_app(), up_port, "on")
    proxy = ChaosProxy(f"http://127.0.0.1:{up_port}")
    px = await serve(proxy, px_port, "off")
    url = f"http://127.0.0.1:{px_port}/mcp"

    from .lifecycle import run_lifecycle

    runs = []
    try:
        for repeat in range(args.repeats):
            for mode in args.modes:
                for sc in chosen:
                    if sc.lifecycle:
                        r = await run_lifecycle(sc, mode, url, proxy, args.hang_budget)
                    else:
                        r = await run_scenario(sc, mode, url, proxy, logs, args.hang_budget)
                    r["repeat"] = repeat
                    worst = max((c["level"] for c in r["checks"]), key=["INFO", "WARN", "FAIL"].index, default="ok")
                    print(f"{mode:7} {sc.id:26} repeat={repeat} expect={sc.expect:10} got={r.get('outcome'):10} "
                          f"{r.get('elapsed_s')}s  {worst}", flush=True)
                    runs.append(r)
    finally:
        for s in (px, up):
            s.should_exit = True
        await proxy.aclose()
        await asyncio.sleep(0.3)

    cross = cross_checks(runs)
    lock_path = Path("requirements-baseline.lock")
    reproducible = args.profile == "baseline" and matches_lock(lock_path)
    meta = {"mcp": version("mcp"), "otel": version("opentelemetry-sdk"),
            "python": sys.version.split()[0], "ran_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "commit": os.environ.get("GITHUB_SHA", "local-unrecorded"),
            "modes": args.modes, "hang_budget_s": args.hang_budget, "repeats": args.repeats,
            "profile": args.profile, "sdk_scope": "MCP Python SDK only", "cross_sdk": False,
            "reproducible": reproducible,
            "lockfile": lock_path.as_posix() if reproducible else None,
            "lock_sha256": hashlib.sha256(lock_path.read_bytes()).hexdigest() if reproducible else None,
            "distributions": _installed_distributions(),
            "scenarios": [asdict(s) for s in chosen]}
    write_report(out_dir, runs, cross, meta)
    fails = sum(c["level"] == "FAIL" for r in runs for c in r["checks"])
    warns = sum(c["level"] == "WARN" for r in runs for c in r["checks"]) + len(cross)
    print(f"\n{len(runs)} runs, {fails} FAIL, {warns} WARN -> {out_dir / 'report.md'}")
    return 1 if fails else 0


def matches_lock(lock_path: Path) -> bool:
    """True only when the interpreter and installed distributions are the locked ones, whatever --profile says."""
    if not lock_path.is_file():
        return False
    problems = runtime_mismatches() + environment_mismatches(parse_lock(lock_path.read_text()))
    if problems:
        print(f"not reproducible, the environment differs from {lock_path}: {'; '.join(problems[:5])}", file=sys.stderr)
    return not problems


def _installed_distributions() -> dict[str, str]:
    from packaging.utils import canonicalize_name

    found = {}
    for dist in distributions():
        name = canonicalize_name(dist.metadata["Name"])
        if name not in IGNORED_DISTRIBUTIONS:
            found[name] = dist.version
    return dict(sorted(found.items()))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", nargs="*", help="scenario ids to run (default: all)")
    p.add_argument("--modes", nargs="*", default=["auto", "legacy"],
                   help="Client protocol modes: auto (modern, 2026-07-28 when available) and/or legacy")
    p.add_argument("--hang-budget", type=float, default=6.0, help="seconds before a call counts as hung")
    p.add_argument("--repeats", type=int, default=1, help="run each scenario this many times and report flake rates")
    p.add_argument("--profile", default=os.environ.get("FAULT_LAB_PROFILE", "unspecified"),
                   help="baseline uses the lockfile and is the reproducible claim; latest is a floating canary")
    p.add_argument("--out", default="out", help="output directory")
    p.add_argument("--otlp", default=None, help="OTLP/HTTP endpoint, e.g. http://localhost:4318")
    sys.exit(asyncio.run(amain(p.parse_args())))


if __name__ == "__main__":
    main()
