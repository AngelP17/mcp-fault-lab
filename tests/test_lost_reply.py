import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx2

from fault_lab import run as lab
from fault_lab.chaos_proxy import ChaosProxy, Fault
from fault_lab.scenarios import SCENARIOS
from fault_lab.server import WRITES, build_server
from scripts.classify_report import classify

LOST_REPLY = next(sc for sc in SCENARIOS if sc.id == "lost_reply")
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "record_write", "arguments": {}}}


@asynccontextmanager
async def served(upstream_app, lifespan="on"):
    upstream, port = lab.free_port(), lab.free_port()
    server = await lab.serve(upstream_app, upstream, lifespan)
    proxy = ChaosProxy(f"http://127.0.0.1:{upstream}")
    gateway = await lab.serve(proxy, port, "off")
    try:
        yield proxy, f"http://127.0.0.1:{port}/mcp"
    finally:
        gateway.should_exit = True
        server.should_exit = True
        await proxy.aclose()
        await asyncio.sleep(0.3)


def failed(checks):
    return [c["check"] for c in checks if c["level"] == "FAIL"]


class ProxyTests(unittest.TestCase):
    def test_upstream_finishes_before_the_reply_is_dropped(self):
        finished = []

        async def upstream(scope, receive, send):
            await receive()
            body = b'{"jsonrpc":"2.0","id":1,"result":{}}'
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body, "more_body": False})
            finished.append(body)

        async def body():
            async with served(upstream, "off") as (proxy, url), httpx2.AsyncClient() as client:
                proxy.fault = Fault("lost_reply")
                received = b""
                with self.assertRaises(httpx2.RemoteProtocolError):
                    async with client.stream("POST", url, json=CALL) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.headers["content-type"], "application/json")
                        async for chunk in response.aiter_raw():
                            received += chunk
                self.assertEqual(received, b"")
                self.assertEqual(len(finished), 1)

        asyncio.run(asyncio.wait_for(body(), 10))


class ExecutionCountTests(unittest.TestCase):
    def run_lab(self, mode):
        async def body():
            async with served(build_server().streamable_http_app()) as (proxy, url):
                return await lab.run_scenario(LOST_REPLY, mode, url, proxy, lab.LogCollector(), budget=6)

        return asyncio.run(asyncio.wait_for(body(), 30))

    def test_the_write_runs_although_the_caller_never_gets_the_reply(self):
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                WRITES.append("left over from an earlier run")
                run = self.run_lab(mode)
                self.assertTrue(run["fault_applied"])
                self.assertNotEqual(run["outcome"], "ok")
                self.assertEqual(run["executions"], 1)

    def test_a_caller_that_retries_blindly_is_caught_writing_twice(self):
        real_call = lab.call_once

        async def retry_once(client, sc, budget):
            out = await real_call(client, sc, budget)
            return await real_call(client, sc, budget) if out["outcome"] == "error" else out

        with mock.patch.object(lab, "call_once", retry_once):
            run = self.run_lab("legacy")
        self.assertEqual(run["executions"], 2)
        self.assertIn("duplicate_execution", failed(run["checks"]))


class CheckTests(unittest.TestCase):
    def evaluate(self, **changes):
        run = {"outcome": "error", "fault_applied": True, "executions": 1, "recovered": True, "teardown_clean": True}
        return failed(lab.evaluate(LOST_REPLY, run | changes))

    def test_one_execution_is_not_a_failure(self):
        self.assertEqual(self.evaluate(), [])

    def test_a_write_that_never_ran_is_a_harness_problem(self):
        self.assertEqual(self.evaluate(executions=0), ["fault_not_applied"])

    def test_a_duplicate_is_reported_even_when_the_client_also_crashed(self):
        crash = {"type": "httpx2.RemoteProtocolError", "message": "peer closed connection"}
        self.assertEqual(self.evaluate(executions=2, client_context_error=crash),
                         ["duplicate_execution", "transport_error_kills_client"])


class ClassificationTests(unittest.TestCase):
    def verdict(self, mode, *checks, scenario="lost_reply"):
        return classify({"scenario": scenario, "mode": mode, "outcome": "error",
                         "checks": [{"level": "FAIL", "check": c} for c in checks]})

    def test_the_known_crash_is_expected_in_auto_mode_only(self):
        self.assertEqual(self.verdict("auto", "transport_error_kills_client"), "XFAIL")
        self.assertEqual(self.verdict("legacy", "transport_error_kills_client"), "FAIL")
        self.assertEqual(self.verdict("auto"), "XPASS")
        self.assertEqual(self.verdict("legacy"), "PASS")

    def test_a_duplicate_write_is_never_hidden_by_the_known_crash(self):
        self.assertEqual(self.verdict("auto", "transport_error_kills_client", "duplicate_execution"), "FAIL")

    def test_truncate_json_stays_known_in_both_modes(self):
        for mode in ("auto", "legacy"):
            self.assertEqual(self.verdict(mode, "transport_error_kills_client", scenario="truncate_json"), "XFAIL")


class ReportTests(unittest.TestCase):
    def lost(self, **changes):
        return {"scenario": "lost_reply", "mode": "legacy", "expect": "error", "outcome": "error", "executions": 1,
                "exception": {"type": "MCPError", "code": -32000, "rpc_message": "stream ended", "data": None},
                "checks": []} | changes

    def answered(self, code):
        return {"scenario": "http_500_jsonrpc_body", "mode": "legacy", "expect": "error", "outcome": "error",
                "exception": {"type": "MCPError", "code": code, "rpc_message": "overload", "data": None}, "checks": []}

    def test_an_error_shared_with_an_answered_failure_is_named(self):
        row, = lab.lost_reply_rows([self.lost(), self.lost(), self.answered(-32000)])
        self.assertEqual((row["runs"], row["executions"]), (2, 1))
        self.assertEqual(row["caller_saw"], "MCPError code=-32000 'stream ended'")
        self.assertEqual(row["same_as_answered_failure"], ["http_500_jsonrpc_body"])

    def test_a_distinct_error_is_not_flagged(self):
        row, = lab.lost_reply_rows([self.lost(), self.answered(-32603)])
        self.assertEqual(row["same_as_answered_failure"], [])

    def test_nothing_to_compare_with_is_not_reported_as_distinct(self):
        row, = lab.lost_reply_rows([self.lost()])
        self.assertIsNone(row["same_as_answered_failure"])

    def test_an_escaped_transport_error_is_described_by_its_cause(self):
        cause = {"type": "httpx2.RemoteProtocolError", "message": "peer closed connection"}
        crash = {"type": "builtins.ExceptionGroup", "message": "unhandled errors", "group": [cause]}
        run = self.lost(outcome="client_crashed", client_context_error=crash)
        del run["exception"]
        row, = lab.lost_reply_rows([run, self.answered(-32000)])
        self.assertEqual(row["caller_saw"], "httpx2.RemoteProtocolError 'peer closed connection', escaped the client")
        self.assertEqual(row["same_as_answered_failure"], [])

    def test_the_count_and_the_comparison_are_in_the_written_report(self):
        meta = {"mcp": "0", "otel": "0", "python": "0", "ran_at": "now"}
        with tempfile.TemporaryDirectory() as tmp:
            lab.write_report(Path(tmp), [self.lost(), self.answered(-32000)], [], meta)
            text = (Path(tmp) / "report.md").read_text()
        self.assertIn("| lost_reply | legacy | 1 | 1 | MCPError code=-32000 'stream ended' | http_500_jsonrpc_body |", text)


if __name__ == "__main__":
    unittest.main()
