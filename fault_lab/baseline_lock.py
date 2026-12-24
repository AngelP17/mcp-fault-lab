"""Read and check the reproducible baseline lockfile."""

from __future__ import annotations

import platform
import re
import sys
from importlib.metadata import distributions

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

LOCK_RUNTIME = ("CPython 3.13", "Linux", "x86_64")
LOCK_GLIBC = (2, 28)
IGNORED_DISTRIBUTIONS = {"pip", "setuptools", "wheel", "pkg-resources", "uv"}


def parse_direct_requirements(text: str) -> dict[str, SpecifierSet]:
    found: dict[str, SpecifierSet] = {}
    for line in text.splitlines():
        body = line.split("#", 1)[0].strip()
        if not body or body.startswith("-"):
            continue
        requirement = Requirement(body)
        found[canonicalize_name(requirement.name)] = requirement.specifier
    return found


def _logical_lines(text: str) -> list[str]:
    logical: list[str] = []
    buffer: list[str] = []
    for line in text.splitlines():
        if line.rstrip().endswith("\\"):
            buffer.append(line.rstrip()[:-1])
            continue
        buffer.append(line)
        logical.append(" ".join(part.strip() for part in buffer))
        buffer = []
    if buffer:
        logical.append(" ".join(part.strip() for part in buffer))
    return logical


def parse_lock(text: str) -> dict[str, dict[str, object]]:
    pinned: dict[str, dict[str, object]] = {}
    for raw in _logical_lines(text):
        body = raw.split("#", 1)[0].strip()
        if not body:
            continue
        parts = body.split()
        requirement = parts[0]
        hashes: list[str] = []
        for part in parts[1:]:
            if not part.startswith("--hash="):
                raise ValueError(f"unexpected lock token {part}")
            hashes.append(part.split("=", 1)[1])
        if "==" not in requirement or re.search(r"(>=|<=|~=|!=|>|<)", requirement):
            raise ValueError(f"lock entry is not an exact pin: {requirement}")
        name, version = requirement.split("==", 1)
        name = canonicalize_name(re.sub(r"\[.*\]", "", name))
        if name in pinned:
            raise ValueError(f"duplicate pin {name}")
        if not hashes or any(not item.startswith("sha256:") for item in hashes):
            raise ValueError(f"{name} is missing sha256 hashes")
        pinned[name] = {"version": version, "hashes": hashes}
    if not pinned:
        raise ValueError("lockfile has no pins")
    return pinned


def runtime_mismatches() -> list[str]:
    """The lock was resolved for one interpreter and platform. Pinned versions elsewhere are other builds."""
    running = (f"{platform.python_implementation()} {sys.version_info.major}.{sys.version_info.minor}",
               platform.system(), platform.machine())
    problems = [f"running on {got}, the lock is for {want}" for got, want in zip(running, LOCK_RUNTIME) if got != want]
    libc, version = platform.libc_ver()
    if running[1] == "Linux" and (libc != "glibc" or tuple(map(int, version.split(".")[:2])) < LOCK_GLIBC):
        problems.append(f"running on {f'{libc} {version}'.strip() or 'an unknown libc'}, "
                        f"the lock is for glibc {'.'.join(map(str, LOCK_GLIBC))} or newer")
    return problems


def environment_mismatches(pinned: dict[str, dict[str, object]]) -> list[str]:
    installed: dict[str, str] = {}
    for dist in distributions():
        name = canonicalize_name(dist.metadata["Name"])
        if name in IGNORED_DISTRIBUTIONS:
            continue
        installed[name] = dist.version
    problems: list[str] = []
    for name, item in sorted(pinned.items()):
        locked = str(item["version"])
        if name not in installed:
            problems.append(f"missing {name}=={locked}")
        elif installed[name] != locked:
            problems.append(f"{name} installed {installed[name]} != lock {locked}")
    for name, version in sorted(installed.items()):
        if name not in pinned:
            problems.append(f"unlocked extra {name}=={version}")
    return problems
