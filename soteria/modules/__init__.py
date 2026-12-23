"""Finds every module in this folder."""

import importlib
import pkgutil

from .base import Module


def load() -> dict[str, Module]:
    found = []
    for info in pkgutil.iter_modules(__path__):
        if info.name == "base":
            continue
        mod = importlib.import_module(f"{__name__}.{info.name}")
        found += [
            c() for c in vars(mod).values()
            if isinstance(c, type) and issubclass(c, Module) and c.__module__ == mod.__name__ and c.id
        ]
    found.sort(key=lambda m: (m.order, m.name))
    ids = [m.id for m in found]
    if len(ids) != len(set(ids)):
        raise RuntimeError(f"Two modules share an id: {ids}")
    return {m.id: m for m in found}
