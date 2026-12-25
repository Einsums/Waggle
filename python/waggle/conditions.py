# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""What a run was measured under, in words, and whether two runs, or sets of them, can be compared.

A session's ``meta`` holds its ``conditions`` (:doc:`/reference/formats` describes them), and a library
may add its own settings under ``extensions``, keyed ``<library>.settings``. What a platform does
not tell is unknown, which is no information: it never counts as a difference.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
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
    """What stands between two runs, or sets of runs, and a fair comparison."""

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


def ran_on_battery(session: Session) -> bool:
    """Whether @p session's program is known to have run on battery power at any time."""
    return _power_problem(_conditions(session)) is not None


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


@dataclass
class _Side:
    """One side of a comparison: a run, or a set of them."""

    name: str
    runs: list[Session]

    def who(self, indices: list[int]) -> str:
        """The runs at @p indices, as the start of a sentence."""
        if len(self.runs) == 1:
            return self.name
        if len(indices) == len(self.runs):
            return f"All {len(indices)} runs of {self.name}"
        numbers = [str(i + 1) for i in indices]
        listed = " and ".join(filter(None, [", ".join(numbers[:-1]), numbers[-1]]))
        return f"{'Runs' if len(indices) > 1 else 'Run'} {listed} of {self.name}"


def _power_problem(conditions: dict[str, Any]) -> tuple[str, str] | None:
    """What was wrong with a run's power: as several runs can share it, and with its particulars."""
    power = _object(conditions, "power")
    changes = _power_changes(conditions)
    if len(changes) == 1:
        at, to = changes[0]
        text = f"went to {_POWER.get(to, to)} power during the run"
        return text, f"{text}, after {_duration(at)}"
    if changes:
        text = "changed between AC and battery power"
        return f"{text} during the run", f"{text} {len(changes)} times during the run"
    if "battery" in (power.get("start"), power.get("end")):
        return ("ran on battery",) * 2
    return None


def _own_warnings(side: _Side, other: _Side) -> list[str]:
    """What is wrong with one side's runs, whatever the other's settings."""
    out: list[str] = []
    conditions = [_conditions(run) for run in side.runs]
    others = [_conditions(run) for run in other.runs]

    problems: dict[str, list[tuple[int, str]]] = {}
    for i, c in enumerate(conditions):
        if found := _power_problem(c):
            problems.setdefault(found[0], []).append((i, found[1]))
    for text, runs in problems.items():
        out.append(f"{side.who([i for i, _ in runs])} {runs[0][1] if len(runs) == 1 else text}")

    if saving := [i for i, c in enumerate(conditions) if c.get("low_power_mode")]:
        out.append(f"{side.who(saving)} ran in low power mode")

    heat = [_raised_heat(c) for c in conditions]
    if (hot := [i for i, level in enumerate(heat) if level]) and "" in heat + [_raised_heat(c) for c in others]:
        levels = " or ".join(dict.fromkeys(heat[i] for i in hot))
        cool = f"{other.name} stayed nominal" if len(side.runs) == len(other.runs) == 1 else "other runs stayed nominal"
        out.append(f"{side.who(hot)} reached heat level {levels}, and {cool}")

    busy = [c.get("other_cpu") for c in conditions]
    if shared := [i for i, cores in enumerate(busy) if cores is not None and cores > BUSY_CORES]:
        most = "up to " if len(shared) > 1 else ""
        reference = [c["other_cpu"] for c in others if c.get("other_cpu") is not None]
        against = f" ({other.name}: {'up to ' if len(reference) > 1 else ''}{max(reference):.1f})" if reference else ""
        out.append(f"{side.who(shared)} shared the machine: other programs kept {most}{max(busy[i] for i in shared):.1f} cores busy{against}")
    return out


def _distinct(values: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


def _difference(a: Iterable[Any], b: Iterable[Any]) -> str | None:
    """The values on each side where they are not all the same, in words; those known are given."""
    a, b = _distinct(a), _distinct(b)
    if len(_distinct([*a, *b])) < 2:
        return None
    if len(a) == len(b) == 1:
        return f"{a[0]} and {b[0]}"
    return " and ".join(f"{', '.join(map(str, values)) or 'unknown'} ({name})" for name, values in (("A", a), ("B", b)))


def _differences(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> list[str]:
    """Each name whose value is not the same in every one of the objects, with the values."""

    def shown(objects: list[dict[str, Any]], name: str) -> list[_Value]:
        return [_Value(o.get(name), name in o) for o in objects]

    names = dict.fromkeys(name for o in (*a, *b) for name in o)
    return [f"{name} {found}" for name in names if (found := _difference(shown(a, name), shown(b, name)))]


@dataclass(frozen=True)
class _Value:
    """A setting's value, compared as a value and shown as JSON."""

    value: Any
    is_set: bool

    def __str__(self) -> str:
        return json.dumps(self.value) if self.is_set else "not set"


def _clients(session: Session) -> dict[str, dict[str, Any]]:
    return {c.get("name", ""): c for c in session.meta.clients} if session.meta else {}


def _commit(client: dict[str, Any]) -> str:
    commit = client.get("git_commit") or ""
    return commit[:9] + (" with local changes" if client.get("git_dirty") else "") if commit else ""


def _settings(runs: list[Session], key: str) -> list[dict[str, Any]]:
    return [run.extensions[key] for run in runs if isinstance(run.extensions.get(key), dict)]


def comparability(runs_a: list[Session], runs_b: list[Session]) -> Comparability:
    """Why the times of two runs, or of two sets of runs, may not be comparable."""
    out = Comparability()
    a, b = _Side("A", runs_a), _Side("B", runs_b)
    out.warnings += _own_warnings(a, b) + _own_warnings(b, a)
    missing = [side.who(gone) for side in (a, b) if (gone := [i for i, run in enumerate(side.runs) if not _conditions(run)])]
    if missing:
        listed = " and ".join([missing[0], *(m if len(m) == 1 else m[0].lower() + m[1:] for m in missing[1:])])
        out.notes.append(f"Conditions not recorded, by a Waggle from before it saved them: {listed}.")

    def differ(what: str, value: Callable[[Session], Any]) -> None:
        """Warn when @p value, where known, is not the same in every run."""
        sides = ([v for run in side.runs if (v := value(run)) not in (None, "")] for side in (a, b))
        if found := _difference(*sides):
            out.warnings.append(f"{what}: {found}")

    differ("The machines differ", lambda run: run.meta.hostname if run.meta else None)
    for kind in ("logical", "performance", "efficiency"):
        differ(f"The number of {kind} cores differs", lambda run, kind=kind: _object(_conditions(run), "cores").get(kind))
    # An absent variable was not set, but only where the conditions list them.
    env_a, env_b = ([c["env"] for run in side.runs if isinstance((c := _conditions(run)).get("env"), dict)] for side in (a, b))
    if env_a and env_b:
        out.warnings += [f"Thread settings differ: {d}" for d in _differences(env_a, env_b)]

    known_a, known_b = (dict.fromkeys(name for run in side.runs for name in _clients(run)) for side in (a, b))
    for name in [n for n in known_a if n in known_b]:
        differ(f"The build type of {name} differs", lambda run, name=name: _clients(run).get(name, {}).get("build_type"))
        commits = [_distinct(c for run in side.runs if (c := _commit(_clients(run).get(name, {})))) for side in (a, b)]
        # Comparing two commits is the usual purpose, but one side of several is a file that
        # already held other runs.
        for side, found in zip((a, b), commits):
            if len(found) > 1:
                out.warnings.append(f"The runs of {side.name} are of different commits of {name}: {', '.join(found)}")
        if all(len(found) == 1 for found in commits) and commits[0] != commits[1]:
            out.notes.append(f"Commits of {name}: {commits[0][0]} and {commits[1][0]}")

    for key in sorted({k for run in (*runs_a, *runs_b) for k, v in run.extensions.items() if k.endswith(SETTINGS_SUFFIX) and isinstance(v, dict)}):
        settings_a, settings_b = _settings(runs_a, key), _settings(runs_b, key)
        if not settings_a or not settings_b:
            out.notes.append(f"{key} was recorded in {'A' if settings_a else 'B'} only, so it is not compared.")
        elif differing := _differences(settings_a, settings_b):
            out.warnings.append(f"{key} differs: {'; '.join(differing)}")
    return out


def order_of_runs(runs_a: list[Session], runs_b: list[Session]) -> str | None:
    """Which side ran first, ``"A"`` or ``"B"``, if all its runs started before any of the other's;
    empty when they were interleaved, None where a start time is unknown."""
    starts_a, starts_b = ([run.meta.start_time if run.meta else "" for run in side] for side in (runs_a, runs_b))
    if not all((*starts_a, *starts_b)):
        return None
    return "A" if max(starts_a) < min(starts_b) else "B" if max(starts_b) < min(starts_a) else ""
