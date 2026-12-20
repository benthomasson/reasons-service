"""Minimal pytest stand-in: discovers and runs test functions from a module.

The sandbox has no pytest, so this drives the test files directly with the
same semantics used by the repo suite (sync test functions, parametrize via
a small re-implementation).
"""

import asyncio
import importlib
import inspect
import os
import sys
import traceback
import uuid

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/reasons.db")
sys.path.insert(0, "/tmp/fix-issue-da_ec5_y/repo")

MODULES = [
    "tests.test_mcp_read_surface",
    "tests.test_read_surface_endpoints",
    "tests.test_mcp_identity",
]

passed = 0
failed = 0
errors = []


def run_test(fn, args=()):
    global passed, failed
    try:
        result = fn(*args)
        if inspect.iscoroutine(result):
            asyncio.run(result)
        passed += 1
        return True
    except Exception:
        errors.append((fn.__name__, traceback.format_exc()))
        failed += 1
        return False


def parametrize_expand(fn):
    """Handle our simple @pytest.mark.parametrize usage."""
    marks = getattr(fn, "_parametrize", None)
    if not marks:
        return [((), {})]
    argnames, values = marks
    out = []
    for v in values:
        if isinstance(v, tuple):
            out.append((v, {}))
        else:
            out.append(((v,), {}))
    return out


class _Mark:
    def __getattr__(self, name):
        def deco(fn):
            return fn
        return deco


class _MarkMaker:
    def parametrize(self, argnames, values):
        def deco(fn):
            names = [a.strip() for a in argnames.split(",")]
            setattr(fn, "_parametrize", (names, values))
            return fn
        return deco


class _PytestMod:
    mark = _MarkMaker()

    def fixture(self, *a, **kw):
        def deco(fn):
            return fn
        return deco


# Install stubs BEFORE importing the test modules so their imports succeed.
sys.modules["pytest"] = _PytestMod()

for mod_name in MODULES:
    print(f"\n=== {mod_name} ===")
    try:
        mod = importlib.import_module(mod_name)
    except Exception:
        errors.append((mod_name, traceback.format_exc()))
        failed += 1
        continue
    for name, obj in sorted(vars(mod).items()):
        if not name.startswith("test_") or not callable(obj):
            continue
        if inspect.iscoroutinefunction(obj):
            # async tests in these files already wrap asyncio.run internally
            combos = [((), {})]
        else:
            combos = parametrize_expand(obj)
        for args, kwargs in combos:
            ok = run_test(obj, args)
            print(("PASS " if ok else "FAIL ") + name + (f" {args}" if args else ""))

print(f"\n{passed} passed, {failed} failed")
for name, tb in errors:
    print(f"\n--- {name} ---\n{tb}")
sys.exit(1 if failed else 0)
