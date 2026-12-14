"""Static detection of FastAPI/Flask app/router instances and route decorators.

The optional-param-default check needs to know which names in a file are
bound to a real framework app/router instance, because route handlers
registered on one (e.g. ``@app.get(...)``) use defaulted parameters as a
framework user interface rather than as an internal-API smell. Detection
has two layers:

* **Same-file instances.** A file binds a name to a framework instance by
  assigning one directly (``app = FastAPI()``), with the constructor
  resolved through the file's own ``fastapi``/``flask`` imports, aliasing
  included (``from fastapi import FastAPI as FA``, ``import fastapi as
  fa``).
* **Imported instances.** Projects often construct the app once in a
  library module and register handlers elsewhere. The scanner therefore
  indexes every scanned file that constructs an instance (``Corpus.
  framework_objects``) under every dotted module name that file could
  plausibly be imported by (``Corpus.framework_modules``), so a file doing
  ``from mylib import app`` — or ``import mylib`` and decorating with
  ``@mylib.app.get(...)`` — can verify the import against that index just
  like a same-file instance.

Resolution is deliberately shallow, matching the heuristic philosophy of
the other checks: import aliasing is understood, but assignments and
control flow are not traced, factory functions that build and return an
app/router are not recognised, and re-exports through an intermediate
module (a ``pkg/__init__.py`` that merely does ``from .impl import app``)
are not followed — a module counts only if it constructs the instance
itself. A file's importable name depends on ``sys.path``, which static
analysis cannot know, so every dotted suffix of a scanned file's location
is indexed; a false match can only leave a route handler unflagged, which
is the conservative direction.

``SourceFile`` and ``Corpus`` are imported only under ``TYPE_CHECKING`` to
avoid a circular import with :mod:`python_surveyor.scanner` (which imports
this module at top level to build its indices).
"""

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from python_surveyor.scanner import Corpus, SourceFile


# Framework classes whose instances expose route-decorator methods. Mapped
# from fully-qualified ``module.ClassName`` to the set of attribute names
# that route handlers are registered with.
FRAMEWORK_CLASSES: dict[str, frozenset[str]] = {
    "fastapi.FastAPI": frozenset(
        {
            "get",
            "post",
            "put",
            "delete",
            "patch",
            "options",
            "head",
            "trace",
            "websocket",
            "api_route",
            "route",
        }
    ),
    "fastapi.APIRouter": frozenset(
        {
            "get",
            "post",
            "put",
            "delete",
            "patch",
            "options",
            "head",
            "trace",
            "websocket",
            "api_route",
        }
    ),
    "flask.Flask": frozenset(
        {"get", "post", "put", "delete", "patch", "options", "head", "route"}
    ),
    "flask.Blueprint": frozenset(
        {"get", "post", "put", "delete", "patch", "options", "head", "route"}
    ),
}

# Every route-registration verb across the known classes. The specific
# class behind a verified instance is not distinguished when matching
# decorators: the base object is already known to be *some* framework
# instance, so a cross-class verb can only leave a route handler unflagged.
ROUTE_VERBS: frozenset[str] = frozenset(
    verb for verbs in FRAMEWORK_CLASSES.values() for verb in verbs
)


def framework_import_bindings(tree: ast.Module) -> dict[str, str]:
    """Map locally-bound names to fully-qualified ``module.Name`` for framework imports.

    Handles ``from fastapi import FastAPI``, ``from fastapi import APIRouter as
    AR``, and ``import fastapi`` / ``import fastapi as fa``. Only names that
    resolve to a known framework class (``fastapi.FastAPI`` etc.) are kept.
    """
    bindings: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module not in ("fastapi", "flask"):
                continue
            for alias in node.names:
                fq = f"{node.module}.{alias.name}"
                if fq in FRAMEWORK_CLASSES:
                    local = alias.asname if alias.asname else alias.name
                    bindings[local] = fq
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("fastapi", "flask"):
                    local = alias.asname if alias.asname else alias.name
                    bindings[local] = alias.name
    return bindings


def resolve_call_qualname(func: ast.expr, bindings: dict[str, str]) -> "str | None":
    """Resolve the called function to a fully-qualified name, or ``None``.

    Handles bare ``FastAPI()`` (``Name`` resolved via bindings) and dotted
    ``fastapi.FastAPI()`` / ``fa.FastAPI()`` (``Attribute`` whose value is a
    module-alias name in bindings).
    """
    if isinstance(func, ast.Name):
        return bindings.get(func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        module_alias = bindings.get(func.value.id)
        if module_alias is not None:
            return f"{module_alias}.{func.attr}"
    return None


def framework_object_names(tree: ast.Module) -> set[str]:
    """Return names of variables bound to real FastAPI/Flask app/router instances.

    Only direct ``name = Ctor(...)`` assignments at any depth are tracked.
    Factory functions that build and return an app/router are not recognised
    — see the module docstring for the rationale.
    """
    bindings = framework_import_bindings(tree)
    if not bindings:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                continue
            target = node.targets[0]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
            value = node.value
        if not isinstance(target, ast.Name) or value is None:
            continue
        if not isinstance(value, ast.Call):
            continue
        fq = resolve_call_qualname(value.func, bindings)
        if fq is not None and fq in FRAMEWORK_CLASSES:
            names.add(target.id)
    return names


def importable_module_names(path: Path) -> tuple[str, ...]:
    """Return every dotted module name that ``path`` could be imported by.

    Which name a file is importable under depends on which directories are
    on ``sys.path`` at runtime, which static analysis cannot know, so every
    dotted suffix of the file's location is returned (``pkg/lib.py`` ->
    ``("lib", "pkg.lib")``; a ``pkg/__init__.py`` is indexed as ``pkg``).
    Components that cannot appear in an import statement (filesystem
    roots, ``-``-containing directory names) are dropped — no import could
    reach the file through them.
    """
    components = [part for part in path.with_suffix("").parts if part.isidentifier()]
    if components and components[-1] == "__init__":
        components.pop()
    return tuple(".".join(components[i:]) for i in range(len(components)))


def _relative_candidates(
    path: Path,
    level: int,
    parts: tuple[str, ...],
) -> tuple[Path, ...]:
    """Candidate file paths for a module imported relatively from ``path``.

    ``level`` is the number of leading dots of the ``from`` statement (1 =
    the package containing ``path``); ``parts`` are the dotted module
    components after the dots, empty for ``from . import x``. Both the
    plain-module and package-``__init__`` forms are returned; callers keep
    only candidates present in the corpus.
    """
    directory = path.parent
    for _ in range(level - 1):
        directory = directory.parent
    if not parts:
        return (directory / "__init__.py",)
    for part in parts[:-1]:
        directory = directory / part
    return (directory / f"{parts[-1]}.py", directory / parts[-1] / "__init__.py")


@dataclass(frozen=True)
class RouterBindings:
    """Framework app/router names visible in one file, for decorator matching.

    ``objects`` holds plain names a route decorator can sit on directly
    (``@app.get(...)``): instances constructed in the file itself plus
    instances imported from another scanned module. ``chains`` holds dotted
    bases reachable through an imported module (``lib.app`` for
    ``@lib.app.get(...)`` after ``import lib`` or ``from pkg import lib``).
    """

    objects: frozenset[str]
    chains: frozenset[str]

    def __bool__(self) -> bool:
        """True when any framework app/router name is visible at all."""
        return bool(self.objects or self.chains)


def router_bindings(source: "SourceFile", corpus: "Corpus") -> RouterBindings:
    """Collect every name in ``source`` bound to a framework app/router.

    Same-file constructor assignments plus imports of instances constructed
    in another scanned module. All import forms and aliasing are understood
    (``from mylib import app as application``, ``import mylib as m``,
    relative imports); assignments and control flow are not traced.
    """
    objects: set[str] = set(framework_object_names(source.tree))
    chains: set[str] = set()
    for node in ast.walk(source.tree):
        if isinstance(node, ast.ImportFrom):
            _absorb_import_from(node, source.path, corpus, objects, chains)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                module = alias.name if alias.asname else alias.name.split(".")[0]
                chains |= _chains_for_module(local, module, corpus)
    return RouterBindings(objects=frozenset(objects), chains=frozenset(chains))


def _absorb_import_from(
    node: ast.ImportFrom,
    path: Path,
    corpus: "Corpus",
    objects: set[str],
    chains: set[str],
) -> None:
    """Fold one ``from ... import ...`` into the visible router bindings.

    Each imported name is considered in both roles it could play: a
    framework instance constructed in the imported module (usable directly
    as ``@name.get(...)``) or a submodule constructing one (usable as
    ``@name.<instance>.get(...)``). The two roles produce different
    decorator shapes, so both can safely be recorded when the import is
    ambiguous.
    """
    module_parts = tuple(node.module.split(".")) if node.module else ()
    if node.level > 0:
        module_paths = _indexed_relative_paths(path, node.level, module_parts, corpus)
    else:
        module_paths = corpus.framework_modules.get(node.module or "", frozenset())
    module_objects: set[str] = set()
    for module_path in module_paths:
        module_objects |= corpus.framework_objects[module_path]
    for alias in node.names:
        if alias.name == "*":
            objects |= module_objects
            continue
        local = alias.asname or alias.name
        if alias.name in module_objects:
            objects.add(local)
        if node.level > 0:
            sub_paths = _indexed_relative_paths(
                path, node.level, module_parts + (alias.name,), corpus
            )
            for sub_path in sub_paths:
                chains.update(
                    f"{local}.{instance}"
                    for instance in corpus.framework_objects[sub_path]
                )
        elif node.module:
            chains |= _chains_for_module(local, f"{node.module}.{alias.name}", corpus)


def _indexed_relative_paths(
    path: Path,
    level: int,
    parts: tuple[str, ...],
    corpus: "Corpus",
) -> tuple[Path, ...]:
    """Relative-import candidates that exist in the corpus's framework index."""
    return tuple(
        candidate
        for candidate in _relative_candidates(path, level, parts)
        if candidate in corpus.framework_objects
    )


def _chains_for_module(local: str, module: str, corpus: "Corpus") -> set[str]:
    """Dotted decorator bases reaching framework instances through a module.

    ``module`` is the dotted name an import bound to the local name
    ``local``. Every indexed module equal to it or nested below it
    contributes ``local[.<submodule>].<instance>`` for each instance it
    constructs (``import mylib`` and ``from pkg import lib`` both arrive
    here).
    """
    chains: set[str] = set()
    for name, module_paths in corpus.framework_modules.items():
        if name != module and not name.startswith(f"{module}."):
            continue
        suffix = name[len(module) :]
        for module_path in module_paths:
            for instance in corpus.framework_objects.get(module_path, frozenset()):
                chains.add(f"{local}{suffix}.{instance}")
    return chains


def _dotted_base(expr: ast.expr) -> "str | None":
    """Return the dotted name of a pure ``a.b.c`` attribute chain, or ``None``."""
    parts: list[str] = []
    node = expr
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    parts.reverse()
    return ".".join(parts)


def is_route_decorator(deco: ast.expr, bindings: RouterBindings) -> bool:
    """True if ``deco`` is a ``@<router>.<verb>(...)`` call on a known router.

    ``<router>`` must be a name (or dotted chain, e.g. ``lib.app`` after
    ``import lib``) bound to a verified framework app/router instance, and
    ``<verb>`` must be a route-registration method (e.g. ``get``, ``post``,
    ``route``).
    """
    if not isinstance(deco, ast.Call):
        return False
    func = deco.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in ROUTE_VERBS:
        return False
    if isinstance(func.value, ast.Name):
        return func.value.id in bindings.objects
    base = _dotted_base(func.value)
    return base is not None and base in bindings.chains
