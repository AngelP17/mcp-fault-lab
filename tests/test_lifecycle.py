import asyncio
import unittest

import httpx2

from fault_lab.chaos_proxy import ChaosProxy, Fault
from fault_lab.lifecycle import asgi_request_cycles, run_lifecycle
from fault_lab.run import evaluate, free_port, serve
from fault_lab.scenarios import LIFECYCLE
from fault_lab.server import build_server


def _by_id(scenario_id):
    return next(sc for sc in LIFECYCLE if sc.id == scenario_id)


class LifecycleDeadlineTests(unittest.TestCase):
    def test_expired_probe_is_one_failed_check(self):
        scenario = _by_id("reopen_session")
        checks = evaluate(scenario, {
            "outcome": "hang",
            "lifecycle_timeout": "lifecycle probe exceeded 18.0s",
            "recovered": False,
            "teardown_clean": False,
            "closed_session_rejected": False,
            "fault_applied": False,
        })
        self.assertEqual([item["check"] for item in checks if item["level"] == "FAIL"], ["lifecycle_timeout"])

    def test_probe_returns_when_the_deadline_expires(self):
        async def body():
            upstream = free_port()
            proxy_port = free_port()
            server = await serve(build_server().streamable_http_app(), upstream, "on")
            proxy = ChaosProxy(f"http://127.0.0.1:{upstream}")
            gateway = await serve(proxy, proxy_port, "off")
            url = f"http://127.0.0.1:{proxy_port}/mcp"
            try:
                run = await run_lifecycle(_by_id("reopen_session"), "auto", url, proxy, budget=6, deadline=0.001)
                failed = [item["check"] for item in run["checks"] if item["level"] == "FAIL"]
                self.assertEqual(failed, ["lifecycle_timeout"])
                self.assertLess(run["elapsed_s"], 5)
            finally:
                gateway.should_exit = True
                server.should_exit = True
                await proxy.aclose()

        asyncio.run(asyncio.wait_for(body(), 8))


class ProxyCleanupTests(unittest.TestCase):
    def test_proxy_close_is_idempotent(self):
        async def body():
            proxy = ChaosProxy("http://127.0.0.1:9")
            client = proxy.client()
            self.assertFalse(client.is_closed)
            await proxy.aclose()
            self.assertTrue(client.is_closed)
            await proxy.aclose()
            self.assertTrue(client.is_closed)

        asyncio.run(body())

    def test_stalled_request_releases_its_asgi_task_when_the_client_disconnects(self):
        async def body():
            proxy = ChaosProxy("http://127.0.0.1:9")
            proxy.fault = Fault("stall")
            port = free_port()
            server = await serve(proxy, port, "off")
            client = httpx2.AsyncClient(timeout=None)
            try:
                async def post():
                    await client.post(
                        f"http://127.0.0.1:{port}/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {}}},
                    )

                task = asyncio.create_task(post())
                for _ in range(50):
                    if proxy.applied:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(proxy.applied)
                self.assertGreaterEqual(len(asgi_request_cycles()), 1)
                task.cancel()
                await client.aclose()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                for _ in range(40):
                    if not asgi_request_cycles():
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(asgi_request_cycles(), [])
            finally:
                server.should_exit = True
                await proxy.aclose()

        asyncio.run(asyncio.wait_for(body(), 10))


class SessionLifecycleTests(unittest.TestCase):
    def test_cancellation_cleanup_and_session_boundaries(self):
        async def body():
            upstream = free_port()
            proxy_port = free_port()
            server = await serve(build_server().streamable_http_app(), upstream, "on")
            proxy = ChaosProxy(f"http://127.0.0.1:{upstream}")
            gateway = await serve(proxy, proxy_port, "off")
            url = f"http://127.0.0.1:{proxy_port}/mcp"
            try:
                for mode in ("auto", "legacy"):
                    for scenario_id in ("cancel_inflight", "cancel_stalled_session", "reopen_session"):
                        run = await run_lifecycle(_by_id(scenario_id), mode, url, proxy, budget=6)
                        failed = [c for c in run["checks"] if c["level"] == "FAIL"]
                        self.assertEqual(
                            failed,
                            [],
                            f"{scenario_id} {mode}: {run.get('outcome')} {failed} leak={run.get('resource_leak')}",
                        )
                        self.assertEqual(run["outcome"], run["expect"])
                        self.assertTrue(run["recovered"])
                        self.assertTrue(run["teardown_clean"])
                        self.assertFalse(run.get("resource_leak"))
                        self.assertTrue(run["closed_session_rejected"])
            finally:
                gateway.should_exit = True
                server.should_exit = True
                await proxy.aclose()
                await asyncio.sleep(0.3)

        asyncio.run(asyncio.wait_for(body(), 30))
