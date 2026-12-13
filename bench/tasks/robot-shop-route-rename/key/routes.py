"""The Flask routes of payment/payment.py, read from the source."""

import ast
from pathlib import Path


def routes():
    """route path -> (methods, names of the functions the handler calls)."""
    tree = ast.parse(Path("payment/payment.py").read_text())
    found = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for d in fn.decorator_list:
            if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route" and d.args:
                methods = [e.value for k in d.keywords if k.arg == "methods" for e in k.value.elts]
                calls = {getattr(c.func, "id", "") for c in ast.walk(fn) if isinstance(c, ast.Call)}
                found[d.args[0].value] = (methods, calls)
    return found
