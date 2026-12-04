"""Cancellation, resource cleanup, and session-boundary probes.

These exercise the MCP Python SDK client. They do not claim behavior for any
other language SDK.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import anyio
from mcp import Client

from .chaos_proxy import ChaosProxy, Fault
from .scenarios import Scenario

CANCEL_BUDGET_S = 1.5
RELEASE_GRACE_S = 2.0


def asgi_request_cycles() -> list[asyncio.Task]:
    found = []
    for task in asyncio.all_tasks():
        if task.done():
            continue
        coro = task.get_coro()
        if getattr(coro, "__qualname__", "") == "RequestResponseCycle.run_asgi":
            found.append(task)
    return found


def _is_cancelled(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.CancelledError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(_is_cancelled(item) for item in exc.exceptions)
    return False


async def _closed_session_rejected(url: str, mode: str) -> bool:
    client = Client(url, mode=mode, cache=None)
    await client.__aenter__()
    try:
        await client.call_tool("echo", {"text": "boundary"})
    finally:
        await client.__aexit__(None, None, None)
    try:
        client.session  # noqa: B018 - the property is the boundary under test
        rejected = False
    except RuntimeError:
        rejected = True
    await asyncio.wait_for(client.__aexit__(None, None, None), 3)
    return rejected


async def _new_session_ok(url: str, mode: str) -> bool:
    try:
        async with Client(url, mode=mode, cache=None) as client:
            result = await asyncio.wait_for(client.call_tool("echo", {"text": "reopen"}), 5)
        return not result.is_error
    except Exception:
        return False


async def _cancel_inflight(run: dict[str, Any], mode: str, url: str, budget: float) -> None:
    from .run import call_once, describe_exc
    from .scenarios import Scenario as Case

    async with Client(url, mode=mode, cache=None) as client:
        await client.call_tool("echo", {"text": "warmup"})
        task = asyncio.create_task(client.call_tool("sleep", {"seconds": 1}))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
            run["outcome"] = "ok"
        except BaseException as exc:  # noqa: BLE001 - cancellation is BaseException
            if not _is_cancelled(exc):
                run["exception"] = describe_exc(exc)
            run["outcome"] = "cancelled" if _is_cancelled(exc) else "error"
        recovery = await call_once(client, Case("recovery", "recovery", "ok"), budget)
        run["recovered"] = recovery["outcome"] == "ok"
        run["recovery"] = recovery
    run["teardown_clean"] = True


async def _cancel_stalled(run: dict[str, Any], mode: str, url: str, proxy: ChaosProxy) -> None:
    proxy.fault = None
    proxy.applied.clear()
    cancelled = False
    try:
        with anyio.move_on_after(CANCEL_BUDGET_S) as scope:
            async with Client(url, mode=mode, cache=None) as client:
                await client.call_tool("echo", {"text": "warmup"})
                proxy.fault = Fault("stall")
                await client.call_tool("echo", {"text": "stuck"})
        cancelled = bool(scope.cancelled_caught)
    finally:
        proxy.fault = None
    run["fault_applied"] = bool(proxy.applied)
    run["outcome"] = "cancelled" if cancelled else "hang"
    run["teardown_clean"] = cancelled
    run["recovered"] = await _new_session_ok(url, mode)
    run["recovery"] = "new session after cancelled stall" if run["recovered"] else "new session failed"


async def _reopen(run: dict[str, Any], mode: str, url: str) -> None:
    async with Client(url, mode=mode, cache=None) as client:
        result = await client.call_tool("echo", {"text": "first"})
    run["outcome"] = "ok" if not result.is_error else "tool_error"
    run["teardown_clean"] = True
    run["recovered"] = await _new_session_ok(url, mode)
    run["recovery"] = "second session" if run["recovered"] else "second session failed"


async def _execute_lifecycle(
    scenario: Scenario,
    mode: str,
    url: str,
    proxy: ChaosProxy | None,
    budget: float,
    run: dict[str, Any],
    before_ids: set[int],
) -> None:
    if scenario.lifecycle == "cancel_inflight":
        await _cancel_inflight(run, mode, url, budget)
    elif scenario.lifecycle == "cancel_stalled_session":
        if proxy is None:
            raise RuntimeError("cancel_stalled_session requires the chaos proxy")
        await _cancel_stalled(run, mode, url, proxy)
    elif scenario.lifecycle == "reopen_session":
        await _reopen(run, mode, url)
    else:
        raise ValueError(f"unknown lifecycle {scenario.lifecycle}")
    # cancel_inflight leaves the upstream tool running until it returns; that
    # server work is not this proxy's stalled request. Stall and reopen must
    # release every request cycle the harness still owns.
    if scenario.lifecycle in {"cancel_stalled_session", "reopen_session"}:
        grace_deadline = time.perf_counter() + RELEASE_GRACE_S

        def lingering() -> list[asyncio.Task]:
            return [task for task in asgi_request_cycles() if id(task) not in before_ids]

        while lingering() and time.perf_counter() < grace_deadline:
            await asyncio.sleep(0.05)
        leaked = lingering()
        if leaked:
            detail = f"{len(leaked)} ASGI request cycle(s) still running after the client released the session"
            # Legacy cancellation currently leaves the session sockets open.
            # Auto mode is required to release them; legacy is reported and compared.
            if mode == "legacy" and scenario.lifecycle == "cancel_stalled_session":
                run["resource_warning"] = detail
            else:
                run["resource_leak"] = detail
    run["closed_session_rejected"] = await _closed_session_rejected(url, mode)


async def run_lifecycle(
    scenario: Scenario,
    mode: str,
    url: str,
    proxy: ChaosProxy | None,
    budget: float,
    deadline: float | None = None,
) -> dict[str, Any]:
    from .run import describe_exc, evaluate

    run: dict[str, Any] = {
        "scenario": scenario.id,
        "title": scenario.title,
        "mode": mode,
        "expect": scenario.expect,
        "fault_applied": False,
        "resource_leak": False,
        "closed_session_rejected": False,
        "spans": [],
    }
    before_ids = {id(task) for task in asgi_request_cycles()}
    started = time.perf_counter()
    limit = budget * 3 if deadline is None else deadline
    probe = asyncio.create_task(_execute_lifecycle(scenario, mode, url, proxy, budget, run, before_ids))
    done, _pending = await asyncio.wait({probe}, timeout=limit)
    if probe not in done:
        probe.cancel()
        await asyncio.wait({probe}, timeout=1.0)
        if probe.done():
            try:
                probe.exception()
            except asyncio.CancelledError:
                pass
        run["outcome"] = "hang"
        run["lifecycle_timeout"] = f"lifecycle probe exceeded {limit:.1f}s"
        run["recovered"] = False
        run["teardown_clean"] = False
    else:
        exc = probe.exception()
        if exc is not None:
            run["client_context_error"] = describe_exc(exc)
            run.setdefault("outcome", "client_crashed")
            run.setdefault("recovered", False)
            run.setdefault("teardown_clean", False)
    run["elapsed_s"] = round(time.perf_counter() - started, 2)
    run["checks"] = evaluate(scenario, run)
    return run
