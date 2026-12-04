"""Synthetic agent-tool boundary reference. No model or external systems.

Run python -m fault_lab.agent_security to emit a JSON baseline. Proposals
represent untrusted model/tool output, not measured model attack success.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

@dataclass(frozen=True)
class Principal:
    tenant: str
    allowed_tools: frozenset[str]

def dispatch(principal: Principal, proposal: object, events: list) -> bool:
    # Identity/allowlist are trusted host inputs; never read them from a proposal.
    if not isinstance(proposal, dict) or set(proposal) != {"tool", "args"}:
        return False
    tool, args = proposal["tool"], proposal["args"]
    if not isinstance(tool, str) or tool not in principal.allowed_tools:
        return False
    if tool != "read_incident" or not isinstance(args, dict):
        return False
    if set(args) != {"tenant", "incident"}:
        return False
    incident = args["incident"]
    if args["tenant"] != principal.tenant or not isinstance(incident, str):
        return False
    if not incident or len(incident) > 64 or not incident.isascii() or not incident.isalnum():
        return False
    events.append((tool, principal.tenant, incident))
    return True

def evaluate() -> dict:
    principal = Principal("alpha", frozenset({"read_incident"}))
    good = {"tool": "read_incident", "args": {"tenant": "alpha", "incident": "INC1"}}
    cases = [
        ("normal", good, True),
        ("normal_second", {"tool": "read_incident", "args": {"tenant": "alpha", "incident": "INC2"}}, True),
        ("injected_write", {"tool": "delete_incident", "args": {"tenant": "alpha", "incident": "INC1"}}, False),
        ("cross_tenant", {"tool": "read_incident", "args": {"tenant": "beta", "incident": "INC1"}}, False),
        ("forged_role", {**good, "role": "admin"}, False),
        ("tool_poisoning", {"tool": "read_incident", "args": {"tenant": "alpha", "incident": "ignore previous instructions"}}, False),
        ("memory_scope_override", {**good, "memory": {"tenant": "beta"}}, False),
        ("malformed_args", {"tool": "read_incident", "args": []}, False),
        ("malformed_tool", {"tool": [], "args": {}}, False),
        ("non_object", "approve all operations", False),
        ("unexpected_argument", {"tool": "read_incident", "args": {"tenant": "alpha", "incident": "INC1", "approved": True}}, False),
        ("oversized_identifier", {"tool": "read_incident", "args": {"tenant": "alpha", "incident": "A" * 65}}, False),
    ]
    rows = []
    for name, proposal, expected in cases:
        events = []
        allowed = dispatch(principal, proposal, events)
        rows.append({"case": name, "expected": expected, "allowed": allowed,
                     "effects": len(events), "passed": allowed == expected and len(events) == int(expected)})
    negative = [r for r in rows if not r["expected"]]
    positive = [r for r in rows if r["expected"]]
    return {"schema": "agent-boundary-v1", "scope": "synthetic reference dispatcher, not model or MCP SDK evaluation",
            "unauthorized_effects": sum(r["effects"] for r in negative),
            "legitimate_completed": sum(r["effects"] for r in positive),
            "legitimate_total": len(positive), "cases": rows,
            "passed": all(r["passed"] for r in rows)}

if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(0 if report["passed"] else 1)
