# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""What a run was measured under, in words, and whether two runs can be compared.

A session's ``meta`` holds its ``conditions`` (:doc:`/reference/formats` describes them), and a library
may add its own settings under ``extensions``, keyed ``<library>.settings``. What a platform does
not tell is unknown, which is no information: it never counts as a difference.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .session import Session

#: More cores than this kept busy by other programs is worth a warning.
BUSY_CORES = 1.0

#: The end of the key a library's settings are saved under.
SETTINGS_SUFFIX = ".settings"

_POWER = {"ac": "AC", "battery": "battery"}


@dataclass
class Comparability:
    """What stands between two sessions and a fair comparison."""

    #: Reasons the two may not be comparable.
    warnings: list[str] = field(default_factory=list)
    #: What a reader should know that is not such a reason: what could not be checked, and which
    #: commits are compared.
    notes: list[str] = field(default_factory=list)


def _conditions(session: Session) -> dict[str, Any]:
    return session.meta.conditions if session.meta else {}


def _object(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} s"
    if round(seconds) < 120:
        return f"{seconds:.0f} s"
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min {rest} s"


def _power_changes(conditions: dict[str, Any]) -> list[tuple[float, str]]:
    return [(at, source) for at, source in _object(conditions, "power").get("changes") or []]


def _raised_heat(conditions: dict[str, Any]) -> str | None:
    """The worst thermal level when above nominal, empty when nominal, None when unknown."""
    worst = _object(conditions, "thermal").get("worst", "unknown")
    return None if worst == "unknown" else "" if worst == "nominal" else worst


def describe(session: Session) -> str:
    """One line on what @p session was measured under."""
    conditions = _conditions(session)
    if not conditions:
        return "conditions not recorded"
    parts, unknown = [], []
    start = _object(conditions, "power").get("start", "unknown")
    if start == "unknown":
        unknown.append("power")
    else:
        parts.append(", then ".join([_POWER.get(start, start)] + [f"{_POWER.get(to, to)} after {_duration(at)}" for at, to in _power_changes(conditions)]))
    if conditions.get("low_power_mode"):
        parts.append("low power mode")
    heat = _raised_heat(conditions)
    if heat is None:
        unknown.append("heat")
    elif heat:
        parts.append(f"heat {heat}")
    other = conditions.get("other_cpu")
    if other is None:
        unknown.append("other programs' CPU use")
    else:
        parts.append(f"{other:.1f} other cores busy")
    if (length := conditions.get("duration_s")) is not None:
        parts.append(_duration(length))
    parts += [f"{name}={value}" for name, value in _object(conditions, "env").items()]
    return ", ".join(parts) + (f" (unknown: {', '.join(unknown)})" if unknown else "")


def _own_warnings(name: str, conditions: dict[str, Any], other_name: str, other: dict[str, Any]) -> list[str]:
    """What is wrong with one run, whatever the other's conditions; @p other is for reference."""
    out = []
    power = _object(conditions, "power")
    changes = _power_changes(conditions)
    if len(changes) == 1:
        at, to = changes[0]
        out.append(f"{name} went to {_POWER.get(to, to)} power during the run, after {_duration(at)}")
    elif changes:
        out.append(f"{name} changed between AC and battery power {len(changes)} times during the run")
    elif "battery" in (power.get("start"), power.get("end")):
        out.append(f"{name} ran on battery")
    if conditions.get("low_power_mode"):
        out.append(f"{name} was in low power mode")
    heat = _raised_heat(conditions)
    if heat and _raised_heat(other) == "":
        out.append(f"{name} reached heat level {heat}, and {other_name} stayed nominal")
    busy = conditions.get("other_cpu")
    if busy is not None and busy > BUSY_CORES:
        reference = other.get("other_cpu")
        against = f" ({other_name}: {reference:.1f})" if reference is not None else ""
        out.append(f"{name} shared the machine: other programs kept {busy:.1f} cores busy{against}")
    return out


def _shown(values: dict[str, Any], key: str) -> str:
    return json.dumps(values[key]) if key in values else "not set"


def _differences(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Each name whose value differs, with both values."""
    names = list(a) + [k for k in b if k not in a]
    return [f"{k} {_shown(a, k)} and {_shown(b, k)}" for k in names if k not in a or k not in b or a[k] != b[k]]


def _clients(session: Session) -> dict[str, dict[str, Any]]:
    return {c.get("name", ""): c for c in session.meta.clients} if session.meta else {}


def _commit(client: dict[str, Any]) -> str:
    commit = client.get("git_commit") or ""
    return commit[:9] + (" with local changes" if client.get("git_dirty") else "") if commit else ""


def _settings(session: Session) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in session.extensions.items() if k.endswith(SETTINGS_SUFFIX) and isinstance(v, dict)}


def comparability(a: Session, b: Session) -> Comparability:
    """Why the times of @p a and @p b may not be comparable."""
    out = Comparability()
    ca, cb = _conditions(a), _conditions(b)
    out.warnings += _own_warnings("A", ca, "B", cb) + _own_warnings("B", cb, "A", ca)
    if missing := [name for name, conditions in (("A", ca), ("B", cb)) if not conditions]:
        out.notes.append(f"The conditions of {' and '.join(missing)} are unknown: recorded by a Waggle that did not save them.")

    if a.meta and b.meta and a.meta.hostname and b.meta.hostname and a.meta.hostname != b.meta.hostname:
        out.warnings.append(f"The machines differ: {a.meta.hostname} and {b.meta.hostname}")
    cores_a, cores_b = _object(ca, "cores"), _object(cb, "cores")
    for kind in ("logical", "performance", "efficiency"):
        na, nb = cores_a.get(kind), cores_b.get(kind)
        if na is not None and nb is not None and na != nb:
            out.warnings.append(f"The number of {kind} cores differs: {na} and {nb}")
    # An absent variable was not set, but only where the conditions list them.
    if isinstance(ca.get("env"), dict) and isinstance(cb.get("env"), dict):
        out.warnings += [f"Thread settings differ: {d}" for d in _differences(ca["env"], cb["env"])]

    clients_a, clients_b = _clients(a), _clients(b)
    for name in [n for n in clients_a if n in clients_b]:
        ours, theirs = clients_a[name], clients_b[name]
        types = ours.get("build_type"), theirs.get("build_type")
        if all(types) and types[0] != types[1]:
            out.warnings.append(f"The build type of {name} differs: {types[0]} and {types[1]}")
        commits = _commit(ours), _commit(theirs)
        if all(commits) and commits[0] != commits[1]:
            out.notes.append(f"Commits of {name}: {commits[0]} and {commits[1]}")

    settings_a, settings_b = _settings(a), _settings(b)
    for key in sorted(settings_a.keys() | settings_b.keys()):
        if key not in settings_a or key not in settings_b:
            out.notes.append(f"{key} was recorded in {'A' if key in settings_a else 'B'} only, so it is not compared.")
        elif differing := _differences(settings_a[key], settings_b[key]):
            out.warnings.append(f"{key} differs: {'; '.join(differing)}")
    return out
