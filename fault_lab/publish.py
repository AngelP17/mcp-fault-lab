"""Render a dated result that names the exact MCP Python SDK that was tested."""

from __future__ import annotations

from typing import Any


def render_versions(meta: dict[str, Any], lock_sha256: str | None) -> str:
    if not meta.get("mcp") or not meta.get("ran_at"):
        raise ValueError("result needs an exact MCP SDK version and date")
    if meta.get("lock_sha256") != lock_sha256:
        raise ValueError("lock hash does not match the report")
    lines = [
        "# MCP Fault Lab result",
        "",
        f"- Profile: {meta.get('profile')}",
        f"- MCP Python SDK: {meta['mcp']}",
        f"- Date: {meta['ran_at']}",
        f"- Python: {meta.get('python')}",
        f"- OpenTelemetry SDK: {meta.get('otel')}",
        f"- Reproducible: {'yes' if meta.get('reproducible') else 'no'}",
        f"- SDK scope: {meta.get('sdk_scope') or 'MCP Python SDK only'}",
        "- Cross-SDK compatibility: not claimed",
        "- Real-model adversarial evaluation: out of scope",
    ]
    if meta.get("lockfile"):
        lines.append(f"- Lockfile: {meta['lockfile']}")
    if lock_sha256:
        lines.append(f"- Lock digest: sha256:{lock_sha256}")
    lines.extend(["", "## Exact distributions", ""])
    for name, version in sorted((meta.get("distributions") or {}).items()):
        lines.append(f"- {name}=={version}")
    lines.append("")
    return "\n".join(lines)
