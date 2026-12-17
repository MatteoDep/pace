"""Source registry: the built-in sources and those registered under the `pace.sources` entry-point.

A plugin's pyproject.toml declares:

    [project.entry-points."pace.sources"]
    myapp = "myapp.source:MyAppSource"

Failures are logged (visible with `--verbose`), never raised.
"""

import re
from importlib import import_module
from importlib.metadata import entry_points

from pace.envelope import log
from pace.sync.source import Source

ENTRY_POINT = "pace.sources"
BUILTIN: dict[str, str] = {"mywhoosh": "pace.sync.mywhoosh:MyWhooshSource"}  # resolved lazily
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_RESERVED = ("tmp",)  # sync/tmp is the temp dir


def _instance(obj: object) -> Source:
    return obj() if isinstance(obj, type) else obj  # type: ignore[return-value]


def _load_builtin(spec: str) -> object:
    module, _, attr = spec.partition(":")
    return getattr(import_module(module), attr)


def _accept(found: dict[str, Source], name: str, obj: object, origin: str) -> None:
    try:
        source = _instance(obj)
    except Exception as err:
        log(f"pace: sync source {name!r} ({origin}) failed to start: {type(err).__name__}")
        return
    if not _NAME.match(name) or name in _RESERVED:
        log(f"pace: sync source {name!r} ({origin}) skipped: invalid name")
    elif getattr(source, "name", None) != name:
        log(f"pace: sync source {name!r} ({origin}) skipped: its name is {getattr(source, 'name', None)!r}")
    elif name in found:
        log(f"pace: sync source {name!r} ({origin}) skipped: the name is taken")
    else:
        found[name] = source


def available() -> dict[str, Source]:
    """Built-ins first, then entry points (a built-in wins a clash); instances keyed by name."""
    found: dict[str, Source] = {}
    for name, spec in BUILTIN.items():
        try:
            obj = _load_builtin(spec)
        except Exception as err:
            log(f"pace: sync source {name!r} failed to load: {type(err).__name__}: {err}")
            continue
        _accept(found, name, obj, "built-in")
    for ep in entry_points(group=ENTRY_POINT):
        try:
            obj = ep.load()
        except Exception as err:
            log(f"pace: sync source {ep.name!r} failed to load: {type(err).__name__}: {err}")
            continue
        _accept(found, ep.name, obj, "entry point")
    return found


def is_builtin(name: str) -> bool:
    return name in BUILTIN
