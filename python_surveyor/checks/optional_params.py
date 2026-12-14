"""``optional-param-default`` check.

Finds any ``FunctionDef``/``AsyncFunctionDef`` with at least one defaulted
positional or keyword-only parameter (``*args``/``**kwargs`` names are not
"parameters" for this purpose). The signature (justifying comment + ``def``
line, with non-defaulted leading params elided) is attached as an excerpt,
and a note reports the defaulted parameter names.

**Framework route handlers are excluded.** FastAPI/Flask route handlers use
defaulted params as a user interface (query parameters, headers, etc.) and
are invoked by the framework rather than by application code, so the smell
this check looks for doesn't apply. A handler is recognised only when its
decorator (e.g. ``@app.get(...)``, ``@router.post(...)``, ``@lib.app.get(
...)``) is a call on a name that is statically traced to an actual
``fastapi.FastAPI`` / ``fastapi.APIRouter`` / ``flask.Flask`` /
``flask.Blueprint`` instance — either constructed in the file itself
(``name = Ctor()`` with the constructor resolved via that file's imports)
or constructed in another scanned module and imported here (``from mylib
import app``, ``import mylib``, relative imports; aliasing understood).
Assignments and control flow are not traced, and factory functions and
re-exports are not recognised — see :mod:`python_surveyor.frameworks` for
exactly what is resolved (this matches the heuristic, not exhaustive,
philosophy of the other checks).
"""

import ast
from typing import TYPE_CHECKING

from python_surveyor.checks._util import justifying_comment
from python_surveyor.frameworks import is_route_decorator, router_bindings
from python_surveyor.model import Finding, SourceExcerpt

if TYPE_CHECKING:
    from python_surveyor.scanner import Corpus, SourceFile


def _defaulted_param_names(
    func: "ast.FunctionDef | ast.AsyncFunctionDef",
) -> list[str]:
    """Return the names of positional and keyword-only params that have defaults."""
    args = func.args
    names: list[str] = []
    positional_defaults = len(args.defaults)
    for i, arg in enumerate(args.args):
        if i >= len(args.args) - positional_defaults:
            names.append(arg.arg)
    for idx, default in enumerate(args.kw_defaults):
        if default is not None:
            names.append(args.kwonlyargs[idx].arg)
    return names


def _first_defaulted_line(
    func: "ast.FunctionDef | ast.AsyncFunctionDef",
) -> int:
    """Return the source line of the first defaulted parameter.

    Non-defaulted positional params before the first default are elided
    from the excerpt, so the reader sees only the params that matter.
    """
    args = func.args
    positional_defaults = len(args.defaults)
    first_defaulted_idx = len(args.args) - positional_defaults
    if positional_defaults > 0:
        return args.args[first_defaulted_idx].lineno
    for idx, default in enumerate(args.kw_defaults):
        if default is not None:
            return args.kwonlyargs[idx].lineno
    return func.lineno


def _signature_end_line(
    node: "ast.FunctionDef | ast.AsyncFunctionDef",
) -> int:
    """Return the last line of the ``def`` signature (the ``:`` line)."""
    if not node.body:
        return node.lineno
    first_body = node.body[0]
    return max(node.lineno, first_body.lineno - 1)


def run(source: "SourceFile", corpus: "Corpus") -> list[Finding]:
    """Find functions with defaulted params and attach signature context."""
    bindings = router_bindings(source, corpus)
    findings: list[Finding] = []
    for node in ast.walk(source.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if bindings and any(
            is_route_decorator(deco, bindings) for deco in node.decorator_list
        ):
            continue
        defaulted = _defaulted_param_names(node)
        if not defaulted:
            continue
        jc = justifying_comment(source, node.lineno)
        jc_start = jc[0].start_line if jc else None
        sig_start = _first_defaulted_line(node)
        start = jc_start if jc_start is not None else sig_start
        end = _signature_end_line(node)
        findings.append(
            Finding(
                check_id="optional-param-default",
                path=source.path,
                line=node.lineno,
                column=node.col_offset,
                excerpts=(
                    SourceExcerpt(
                        path=source.path,
                        start_line=start,
                        end_line=end,
                    ),
                ),
                notes=(f"Defaulted params: {', '.join(defaulted)}",),
            )
        )
    return findings
