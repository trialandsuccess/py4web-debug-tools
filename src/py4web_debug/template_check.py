"""
Report template variables that the render context does not provide.

py4web renders a template with one dict, built in `Template.on_success`:
`request`, the yatl helpers and `URL`, then `context["template_inject"]` (filled by fixtures such as `Inject`),
then the controller output (after fixtures whose `on_success` ran earlier have changed it), and `__vars__`.
Renoir then adds its writer and any extension injectors, and Python adds the builtins.

This module hooks into `py4web.core.render`, so it sees that final dict whichever fixtures or Template subclasses
produced it. It compiles the template with Renoir (pulling in `extend`, `include` and `block`), finds every name the
compiled code reads but never binds, and reports the ones the dict lacks. Every branch is checked, so one render
reveals a missing name even in an `if` block that did not run.

Names a template treats as optional are not reported:
- string lookups such as `locals().get("x")`, `globals().get("x")`, `__vars__.get("x")` or `"x" in locals()`;
- names read under such a guard, e.g. `[[if "x" in locals():]][[=x]][[pass]]` or `x if locals().get("x") else y`;
- names read inside a `try` block that catches `NameError`.
"""

import ast
import builtins
import dataclasses
import logging
import os
import threading
import typing

import py4web.core
from renoir.errors import TemplateError

from .template_coverage import (
    RenderRecord,
    TemplateCoverageRecorder,
    data_file_from_env,
)

logger = logging.getLogger("py4web_debug.template_check")

AnyDict = dict[str, typing.Any]

BUILTIN_NAMES = frozenset(dir(builtins))
NAMESPACE_FUNCTIONS = frozenset({"locals", "globals", "vars"})
NAMESPACE_NAMES = frozenset({"__vars__"})
NAME_ERRORS = frozenset({"NameError", "Exception", "BaseException"})
SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclasses.dataclass(frozen=True)
class Location:
    """A place in a template source file."""

    file: str
    line: int

    def __str__(self) -> str:
        """Show the location as `file:line`, like a traceback."""
        return f"{self.file}:{self.line}"


@dataclasses.dataclass
class TemplateAnalysis:
    """The names a compiled template reads from its render context."""

    template: str
    # names read without a guard: rendering fails when one is missing
    required: dict[str, list[Location]]
    # names looked up by string or read under a presence guard
    optional: dict[str, list[Location]]
    # every source file that went into the compiled template
    files: frozenset[str]
    # a `from x import *` in the template can bind any name, so missing names cannot be told apart
    has_star_import: bool = False
    # `include`/`extend` with a filename taken from the context, so the result depends on that context
    dynamic: bool = False


@dataclasses.dataclass
class TemplateVariableReport:
    """Template variables a render context does not provide."""

    template: str
    missing: dict[str, list[Location]]
    request_path: str | None = None

    def __str__(self) -> str:
        """Describe the missing variables, one line each with the places they are read."""
        where = f" (request {self.request_path})" if self.request_path else ""
        lines = [f"Template {self.template}{where} reads variables that its render context does not provide:"]
        for name, locations in sorted(self.missing.items()):
            places = ", ".join(str(location) for location in locations[:3])
            if len(locations) > 3:
                places += f" (+{len(locations) - 3} more)"

            lines.append(f"  - {name}: {places}")

        return "\n".join(lines)


class MissingTemplateVariablesError(NameError):
    """Raised in `raise` mode when a template reads variables its render context lacks."""

    def __init__(self, report: TemplateVariableReport):
        """Keep the report, so a test can inspect which names are missing."""
        super().__init__(str(report))
        self.report = report


TemplateCheckHandler = typing.Callable[[TemplateVariableReport], None]
TemplateCheckMode = typing.Literal["log", "raise"] | TemplateCheckHandler


# ---------------------------------------------------------------------------
# AST analysis
# ---------------------------------------------------------------------------


def _is_namespace(node: ast.expr) -> bool:
    """Whether `node` is `locals()`, `globals()`, `vars()` or `__vars__` (optionally followed by `.keys()`)."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "keys"
        and not node.args
    ):
        node = node.func.value

    if isinstance(node, ast.Name):
        return node.id in NAMESPACE_NAMES
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id in NAMESPACE_FUNCTIONS and not node.args and not node.keywords
    else:
        return False


def _string(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value

    return None


def _namespace_get(node: ast.expr) -> str | None:
    """The name in `<namespace>.get("name")`, or None for any other expression."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_namespace(node.func.value)
        and node.args
    ):
        return None

    return _string(node.args[0])


def _falsy_default(call: ast.Call) -> bool:
    """Whether `.get(name, default)` returns something falsy when the name is absent."""
    if len(call.args) < 2:
        return True

    default = call.args[1]
    return isinstance(default, ast.Constant) and not default.value


Guards = tuple[frozenset[str], frozenset[str]]
NO_GUARDS: Guards = (frozenset(), frozenset())


def _guards(test: ast.expr) -> Guards:
    """Names a condition proves present when it is true, and when it is false."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        when_true, when_false = _guards(test.operand)
        return when_false, when_true
    elif isinstance(test, ast.NamedExpr):
        return _guards(test.value)
    elif isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        # all parts are true together, so each part's proof holds
        return frozenset().union(*(_guards(value)[0] for value in test.values)), frozenset()
    elif isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return frozenset(), frozenset().union(*(_guards(value)[1] for value in test.values))
    elif isinstance(test, ast.Call) and (name := _namespace_get(test)) is not None:
        if _falsy_default(test):
            return frozenset({name}), frozenset()
        else:
            return NO_GUARDS
    elif isinstance(test, ast.Compare) and len(test.ops) == 1:
        return _compare_guards(test.left, test.ops[0], test.comparators[0])
    else:
        return NO_GUARDS


def _compare_guards(left: ast.expr, op: ast.cmpop, right: ast.expr) -> Guards:
    """Guards from `"x" in locals()` and from `locals().get("x") is not None`."""
    if isinstance(op, (ast.In, ast.NotIn)) and (name := _string(left)) is not None and _is_namespace(right):
        if isinstance(op, ast.In):
            return frozenset({name}), frozenset()
        else:
            return frozenset(), frozenset({name})

    name = _namespace_get(left) if isinstance(left, ast.Call) else None
    is_none = isinstance(right, ast.Constant) and right.value is None
    if name is None or not is_none:
        return NO_GUARDS
    elif isinstance(op, (ast.IsNot, ast.NotEq)):
        return frozenset({name}), frozenset()
    elif isinstance(op, (ast.Is, ast.Eq)):
        return frozenset(), frozenset({name})
    else:
        return NO_GUARDS


def _catches_name_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True

    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(item, ast.Name) and item.id in NAME_ERRORS for item in types)


def _target_names(node: ast.AST) -> set[str]:
    """Names bound by an assignment target (`a`, `a, *b`, `[a, b]`); attributes and subscripts bind nothing."""
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}


def _arguments(args: ast.arguments) -> set[str]:
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg:
        every.append(args.vararg)

    if args.kwarg:
        every.append(args.kwarg)

    return {arg.arg for arg in every}


class _Bindings(ast.NodeVisitor):
    """Collect the names one scope binds, without descending into nested function or class scopes."""

    def __init__(self) -> None:
        self.bound: set[str] = set()
        self.declared_global: set[str] = set()
        self.star_import = False

    def collect(self, body: typing.Iterable[ast.AST]) -> "_Bindings":
        for node in body:
            self.visit(node)

        return self

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bound.add(node.id)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.bound.add(node.name)
        # decorators and defaults are evaluated in this scope
        for child in [*node.decorator_list, *node.args.defaults, *node.args.kw_defaults]:
            if child is not None:
                self.visit(child)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.bound.add(node.name)
        for child in [*node.decorator_list, *node.args.defaults, *node.args.kw_defaults]:
            if child is not None:
                self.visit(child)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.bound.add(node.name)
        for child in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(child)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for child in [*node.args.defaults, *node.args.kw_defaults]:
            if child is not None:
                self.visit(child)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.bound.add(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "*":
                self.star_import = True
            else:
                self.bound.add(alias.asname or alias.name)

    def visit_Global(self, node: ast.Global) -> None:
        self.declared_global.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.declared_global.update(node.names)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bound.add(node.name)

        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self.bound.add(node.name)

        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self.bound.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self.bound.add(node.rest)

        self.generic_visit(node)

    def _visit_comprehension(self, node: ast.AST) -> None:
        # comprehension targets stay local, but a walrus inside binds in this scope
        for child in ast.walk(node):
            if isinstance(child, ast.NamedExpr):
                self.bound |= _target_names(child.target)

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_DictComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension


def _globally_assigned(tree: ast.Module) -> set[str]:
    """Names that nested functions declare `global` and assign, which binds them in the template's namespace."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings = _Bindings().collect(node.body)
            names |= bindings.declared_global & bindings.bound

    return names


@dataclasses.dataclass
class _Use:
    name: str
    lineno: int
    guarded: bool


class _Reads(ast.NodeVisitor):
    """Collect reads of names that no enclosing scope binds, and whether a guard covers them."""

    def __init__(self, module_bound: set[str]) -> None:
        self.module_bound = module_bound
        self.local_scopes: list[set[str]] = []
        self.guarded: frozenset[str] = frozenset()
        self.all_guarded = False
        self.uses: list[_Use] = []
        # names looked up by string: `locals().get("x")`, `"x" in locals()`, `__vars__["x"]`
        self.lookups: list[_Use] = []

    # -- helpers ----------------------------------------------------------

    def _with_guards(self, extra: frozenset[str], nodes: typing.Iterable[ast.AST]) -> None:
        previous = self.guarded
        self.guarded = previous | extra
        for node in nodes:
            self.visit(node)

        self.guarded = previous

    def _in_scope(self, bound: set[str], nodes: typing.Iterable[ast.AST]) -> None:
        self.local_scopes.append(bound)
        for node in nodes:
            self.visit(node)

        self.local_scopes.pop()

    def _is_local(self, name: str) -> bool:
        return any(name in scope for scope in self.local_scopes)

    # -- names ------------------------------------------------------------

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return

        name = node.id
        if name in self.module_bound or name in BUILTIN_NAMES or self._is_local(name):
            return

        self.uses.append(_Use(name, node.lineno, self.all_guarded or name in self.guarded))

    def visit_Call(self, node: ast.Call) -> None:
        if (name := _namespace_get(node)) is not None:
            self.lookups.append(_Use(name, node.lineno, True))

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # `__vars__["x"]` and `globals()["x"]` fail when the name is absent, so they count as required reads
        if _is_namespace(node.value) and (name := _string(node.slice)) is not None:
            self.lookups.append(_Use(name, node.lineno, self.all_guarded or name in self.guarded))

        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        if (
            len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and (name := _string(node.left)) is not None
            and _is_namespace(node.comparators[0])
        ):
            self.lookups.append(_Use(name, node.lineno, True))

        self.generic_visit(node)

    # -- guards -----------------------------------------------------------

    def visit_If(self, node: ast.If) -> None:
        when_true, when_false = _guards(node.test)
        self.visit(node.test)
        self._with_guards(when_true, node.body)
        self._with_guards(when_false, node.orelse)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        when_true, when_false = _guards(node.test)
        self.visit(node.test)
        self._with_guards(when_true, [node.body])
        self._with_guards(when_false, [node.orelse])

    def visit_While(self, node: ast.While) -> None:
        when_true, _ = _guards(node.test)
        self.visit(node.test)
        self._with_guards(when_true, node.body)
        for child in node.orelse:
            self.visit(child)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        # `"x" in locals() and x`: each operand only runs when the ones before it allowed it
        proven: frozenset[str] = frozenset()
        for value in node.values:
            self._with_guards(proven, [value])
            when_true, when_false = _guards(value)
            if isinstance(node.op, ast.And):
                proven |= when_true
            else:
                proven |= when_false

    def visit_Try(self, node: ast.Try) -> None:
        if any(_catches_name_error(handler) for handler in node.handlers):
            previous = self.all_guarded
            self.all_guarded = True
            for child in node.body:
                self.visit(child)

            self.all_guarded = previous
        else:
            for child in node.body:
                self.visit(child)

        for after in [*node.handlers, *node.orelse, *node.finalbody]:
            self.visit(after)

    # -- scopes -----------------------------------------------------------

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        for child in [*node.args.defaults, *node.args.kw_defaults]:
            if child is not None:
                self.visit(child)

        if isinstance(node, ast.Lambda):
            self._in_scope(_arguments(node.args), [node.body])
            return

        for decorator in node.decorator_list:
            self.visit(decorator)

        bindings = _Bindings().collect(node.body)
        bound = (bindings.bound | _arguments(node.args)) - bindings.declared_global
        self._in_scope(bound, node.body)

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function
    visit_Lambda = _visit_function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for child in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(child)

        bindings = _Bindings().collect(node.body)
        self._in_scope(bindings.bound - bindings.declared_global, node.body)

    def _visit_comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        bound: set[str] = set()
        for generator in node.generators:
            bound |= _target_names(generator.target)

        # the filters (`if ...`) guard the element expression
        proven: frozenset[str] = frozenset()
        for generator in node.generators:
            for condition in generator.ifs:
                proven |= _guards(condition)[0]

        self.local_scopes.append(bound)
        for generator in node.generators:
            self.visit(generator.iter)
            for condition in generator.ifs:
                self.visit(condition)

        if isinstance(node, ast.DictComp):
            self._with_guards(proven, [node.key, node.value])
        else:
            self._with_guards(proven, [node.elt])

        self.local_scopes.pop()

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_DictComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension


def analyze_code(code: str) -> tuple[list[_Use], list[_Use], bool]:
    """Find the context reads in compiled template code: (name reads, string lookups, has star import)."""
    tree = ast.parse(code)
    bindings = _Bindings().collect(tree.body)
    module_bound = bindings.bound | _globally_assigned(tree)

    reads = _Reads(module_bound)
    reads.visit(tree)
    return reads.uses, reads.lookups, bindings.star_import


# ---------------------------------------------------------------------------
# Renoir compilation
# ---------------------------------------------------------------------------


def _engine(path: str, delimiters: str) -> typing.Any:
    """A fresh engine configured like py4web's own, so nothing comes from a stale cache."""
    opening, closing = delimiters.split(" ")
    return py4web.core.Renoir(path=path, delimiters=(opening, closing), reload=True)


def _display_path(file_path: str, root: str) -> str:
    relative = os.path.relpath(file_path, root)
    if relative.startswith(".."):
        return file_path

    return relative


def _compile(engine: typing.Any, filename: str, scope: AnyDict) -> tuple[str, typing.Any, str]:
    """Compile a template with all its includes into Python source: (code, parser, file path)."""
    file_path = os.path.join(*engine.preload(filename))
    source = engine.prerender(engine.load(file_path), file_path)
    parser = engine.parser_cls(
        engine, source, name=file_path, scope=scope, lexers=engine.lexers, delimiters=engine.delimiters
    )
    return parser.render(), parser, file_path


def _dependency_files(engine: typing.Any, dependencies: dict[str, tuple[str, AnyDict]]) -> set[str]:
    """The files of a template's includes and extends, to notice when one of them changes."""
    return {os.path.join(*engine.preload(name, **params)) for name, params in dependencies.values()}


def analyze_template(
    filename: str,
    path: str = ".",
    delimiters: str = "[[ ]]",
    context: AnyDict | None = None,
) -> TemplateAnalysis:
    """
    Compile a template the way py4web does and list the names it reads from its context.

    `context` is only needed for templates that take an `include` or `extend` filename from a variable.
    """
    engine = _engine(path, delimiters)
    dynamic = False
    try:
        # an empty scope fails only when an include or extend filename needs a context variable
        code, parser, file_path = _compile(engine, filename, {})
    except TemplateError as error:
        if context is None or getattr(error, "message", "") != "Invalid template filename":
            raise

        dynamic = True
        code, parser, file_path = _compile(_engine(path, delimiters), filename, dict(context))

    reference = parser.content.reference()
    root = path if os.path.isdir(path) else os.path.dirname(file_path)

    def locate(lineno: int) -> Location:
        try:
            source_file, lines = reference[lineno - 1]
            return Location(_display_path(str(source_file), root), int(lines[0]))
        except (IndexError, TypeError, ValueError):
            return Location(_display_path(file_path, root), 0)

    uses, lookups, star_import = analyze_code(code)
    required: dict[str, list[Location]] = {}
    optional: dict[str, list[Location]] = {}
    for use in [*uses, *lookups]:
        if use.name == parser.writer:
            # Renoir's own output writer, which it adds to every render
            continue

        bucket = optional if use.guarded else required
        locations = bucket.setdefault(use.name, [])
        location = locate(use.lineno)
        if location not in locations:
            locations.append(location)

    files = {file_path} | {str(source_file) for source_file, _ in reference if os.path.isfile(str(source_file))}
    files |= _dependency_files(engine, parser.dependencies)

    return TemplateAnalysis(
        template=_display_path(file_path, root),
        required=required,
        optional={name: places for name, places in optional.items() if name not in required},
        files=frozenset(files),
        has_star_import=star_import,
        dynamic=dynamic,
    )


# ---------------------------------------------------------------------------
# Context comparison
# ---------------------------------------------------------------------------


def available_names(context: AnyDict, path: str = ".", delimiters: str = "[[ ]]") -> set[str]:
    """Every name a template can read when rendered with `context`, including what Renoir adds."""
    engine = _engine(path, delimiters)
    probe = dict(context)
    probe["__writer__"] = None
    engine.inject(probe)

    names = set(probe) | BUILTIN_NAMES
    custom_builtins = context.get("__builtins__")
    if isinstance(custom_builtins, dict):
        names |= set(custom_builtins)

    return names


def missing_variables(
    analysis: TemplateAnalysis,
    context: AnyDict,
    path: str = ".",
    delimiters: str = "[[ ]]",
) -> dict[str, list[Location]]:
    """The required template names that `context` does not provide."""
    if analysis.has_star_import:
        return {}

    available = available_names(context, path, delimiters)
    return {name: places for name, places in analysis.required.items() if name not in available}


class _AnalysisCache:
    """Analyses per template, kept until one of the template's source files changes."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], tuple[TemplateAnalysis, dict[str, int]]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _mtimes(files: typing.Iterable[str]) -> dict[str, int]:
        mtimes = {}
        for file in files:
            try:
                mtimes[file] = os.stat(file).st_mtime_ns
            except OSError:
                mtimes[file] = -1

        return mtimes

    def get(self, filename: str, path: str, delimiters: str, context: AnyDict) -> TemplateAnalysis:
        key = (filename, path, delimiters)
        with self._lock:
            entry = self._entries.get(key)

        if entry and self._mtimes(entry[1]) == entry[1]:
            return entry[0]

        analysis = analyze_template(filename, path, delimiters, context)
        if not analysis.dynamic:
            with self._lock:
                self._entries[key] = (analysis, self._mtimes(analysis.files))

        return analysis

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_cache = _AnalysisCache()


# ---------------------------------------------------------------------------
# The render hook
# ---------------------------------------------------------------------------


def _log(report: TemplateVariableReport) -> None:
    logger.warning(str(report))


def _raise(report: TemplateVariableReport) -> None:
    raise MissingTemplateVariablesError(report)


def _resolve_handler(mode: TemplateCheckMode) -> TemplateCheckHandler:
    if mode == "log":
        return _log
    elif mode == "raise":
        return _raise
    elif callable(mode):
        return mode
    else:
        raise ValueError(f"Unknown template check mode {mode!r}; use 'log', 'raise' or a callable.")


def _request_path() -> str | None:
    try:
        return str(py4web.core.request.path)
    except Exception:
        return None


def _check(
    filename: str, context: AnyDict, path: str, delimiters: str
) -> tuple[TemplateAnalysis, dict[str, list[Location]]]:
    analysis = _cache.get(os.path.join(path, filename), path, delimiters, context)
    missing = missing_variables(analysis, context, path, delimiters)
    return analysis, missing


def check_render(
    filename: str,
    context: AnyDict,
    path: str = ".",
    delimiters: str = "[[ ]]",
) -> TemplateVariableReport | None:
    """Compare a template with the context it is about to be rendered with; None when nothing is missing."""
    analysis, missing = _check(filename, context, path, delimiters)
    if not missing:
        return None

    return TemplateVariableReport(template=analysis.template, missing=missing, request_path=_request_path())


class _RenderHook:
    """Wraps `py4web.core.render`, which `Template.on_success` calls with the final context."""

    def __init__(self) -> None:
        self.original: typing.Callable[..., str] | None = None
        self.handler: TemplateCheckHandler = _log
        self.recorder = TemplateCoverageRecorder(None)

    def render(
        self,
        content: str | None = None,
        filename: str | None = None,
        path: str = ".",
        context: AnyDict | None = None,
        delimiters: str = "[[ ]]",
        **kwargs: typing.Any,
    ) -> str:
        if self.original is None:  # pragma: no cover - only reachable after an unusual uninstall race
            raise RuntimeError("template check render hook called while not installed")

        if content is None and filename and context is not None:
            self.check(filename, context, path, delimiters)

        return self.original(
            content=content, filename=filename, path=path, context=context, delimiters=delimiters, **kwargs
        )

    def check(self, filename: str, context: AnyDict, path: str, delimiters: str) -> None:
        """Check one render, record it for template coverage and pass a report to the handler."""
        file_path = os.path.realpath(os.path.join(path, filename))
        try:
            analysis, missing = _check(filename, context, path, delimiters)
        except Exception:
            # the check must never break a page; py4web's own render reports real template errors
            logger.debug("Could not check template %s", filename, exc_info=True)
            self.recorder.record(RenderRecord(file_path, frozenset(), frozenset(), error=True))
            return

        files = frozenset(os.path.realpath(file) for file in analysis.files)
        self.recorder.record(RenderRecord(file_path, files - {file_path}, frozenset(missing)))
        if missing:
            self.handler(TemplateVariableReport(analysis.template, missing, request_path=_request_path()))

    def install(self, mode: TemplateCheckMode, coverage_file: str | None = None) -> None:
        self.handler = _resolve_handler(mode)
        self.recorder = TemplateCoverageRecorder(coverage_file or data_file_from_env())
        if self.original is None:
            self.original = py4web.core.render
            # swapping a module's function at runtime: setattr, because the checkers pin the attribute to the original
            setattr(py4web.core, "render", self.render)

    def uninstall(self) -> None:
        if self.original is not None:
            setattr(py4web.core, "render", self.original)
            self.original = None

        _cache.clear()

    @property
    def installed(self) -> bool:
        return self.original is not None


_hook = _RenderHook()


ENV_CHECK = "PY4WEB_TEMPLATE_CHECK"
OFF_VALUES = frozenset({"", "0", "off", "false", "no"})
ON_VALUES = frozenset({"1", "on", "true", "yes", "log"})


def template_check_from_env() -> typing.Literal["log", "raise"] | None:
    """The mode in `PY4WEB_TEMPLATE_CHECK`: "1" or "log" logs, "raise" raises; None when it is unset or off."""
    value = os.environ.get(ENV_CHECK, "").strip().lower()
    if value in OFF_VALUES:
        return None
    elif value in ON_VALUES:
        return "log"
    elif value == "raise":
        return "raise"
    else:
        raise ValueError(f"{ENV_CHECK}={value!r} is not valid; use '1' (or 'log'), 'raise' or leave it unset.")


def install_template_check(mode: TemplateCheckMode = "log", coverage_file: str | None = None) -> None:
    """
    Check every template render for variables its context lacks.

    `mode` is "log" (a warning on the `py4web_debug.template_check` logger), "raise"
    (`MissingTemplateVariablesError`, useful in tests) or a callable that receives the `TemplateVariableReport`.

    `coverage_file` (default: `$PY4WEB_TEMPLATE_COVERAGE_FILE`, or a fixed file in the temp folder) is the base path
    of the template coverage data; each process appends the templates it rendered to `<coverage_file>.<host>.<pid>`.
    """
    _hook.install(mode, coverage_file)


def template_coverage() -> TemplateCoverageRecorder:
    """The renders this process recorded since the template check was installed."""
    return _hook.recorder


def uninstall_template_check() -> None:
    """Stop checking template renders."""
    _hook.uninstall()


__all__ = [
    "Location",
    "MissingTemplateVariablesError",
    "TemplateAnalysis",
    "TemplateCheckMode",
    "TemplateVariableReport",
    "analyze_template",
    "available_names",
    "check_render",
    "install_template_check",
    "missing_variables",
    "template_check_from_env",
    "template_coverage",
    "uninstall_template_check",
]
