"""Legacy imports backed by bookfeeds or the bundled contract snapshot."""

import importlib
import sys

try:
    import bookfeeds
except ModuleNotFoundError as exc:
    if exc.name != "bookfeeds":
        raise
    bookfeeds = None

if getattr(bookfeeds, "CONTRACT_VERSION", None) == 1 and getattr(bookfeeds, "CONTRACT_REVISION", 0) >= 2:
    for _name in (
        "betcris", "digests", "evidence", "fees", "kalshi", "novig", "pacing", "polymarket_us", "prophetx", "transport",
    ):
        _module = importlib.import_module(f"bookfeeds.{_name}")
        sys.modules[f"{__name__}.{_name}"] = _module
        globals()[_name] = _module
