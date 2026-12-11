from __future__ import annotations

import os
import tomllib

from . import logic
from .logic import Person, Config

# Values end up in Gosub arguments and Dial strings: a comma would split them.
FORBIDDEN = (",", "\n", "\r")


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise SystemExit(f"environment variable {name} is not set")
    return value


def load_config(path: str) -> Config:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    people = {}
    for slug, p in data["people"].items():
        person = Person(slug, p["name"], p["tg"].lstrip("@"), p["channels"])
        for value in (person.name, person.tg, person.channels):
            if any(c in value for c in FORBIDDEN):
                raise SystemExit(f"config: comma or line break in {slug}: {value!r}")
        people[slug] = person
    rotation = tuple(data["rotation"])
    unknown = [s for s in rotation if s not in people]
    if unknown or not rotation:
        raise SystemExit(f"config: rotation must list people from [people], got {rotation}")
    managers = frozenset(u.lstrip("@").lower() for u in data.get("managers", []))
    sched = data.get("schedule", {})
    logic.configure(sched.get("timezone"), sched.get("work_start"), sched.get("week_start"))
    return Config(people, rotation, managers, tuple(data.get("day_queues", [])), sched.get("work_hours", ""))
