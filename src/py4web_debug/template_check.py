"""
Check rendered py4web templates for variables missing from the render context.

When py4web renders a template, `Template.on_success` builds a single render
context dict from `request`, the yatl helpers and `URL`, `context["template_inject"]`
(filled by fixtures), the controller's return dict (which fixtures such as `Inject` add to, after any
earlier fixtures' `on_success` hooks have run), and `__vars__`. Renoir then adds
its output writer and extension injectors, and Python provides the builtins.

This module wraps `py4web.core.render` so it inspects that final render context,
regardless of which fixtures or `Template` subclasses built it. Each template is
compiled with Renoir (including `extend`, `include`, and `block`), then parsed
with `ast` to find every variable read across all branches. Any required variable
missing from the render context is reported, even inside a branch that did not
execute.

Template code is followed in execution order: a name the template assigns itself only counts once every path to the
read has assigned it, so `[[count += 1]]` or a read before `[[label = ...]]` still needs the render context.

Optional reads are ignored:
- string lookups such as `locals().get("x")`, `globals().get("x")`,
  `__vars__.get("x")`, and `"x" in locals()`
- reads guarded by one of those checks, e.g. `[[if "x" in locals():]][[=x]][[pass]]`
  or `x if locals().get("x") else y`
- reads inside a `try` block that catches `NameError`
- reads of a name the template assigns on some paths only, e.g. in one `if` branch

A template whose `include` or `extend` filename is computed at render time is not analysed: evaluating it a second
time could pick another file than the render did, or repeat side effects.
"""

import ast
import builtins
import dataclasses
import logging
import os
import sys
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


@dataclasses.dataclass(frozen=True)
class Location:
    """A file and line number in a template source file."""

    file: str
    line: int
    # the absolute path of `file`, which is shown relative to the template folder
    path: str = dataclasses.field(default="", compare=False)

    def __str__(self) -> str:
        """Format as `file:line`."""
        return f"{self.file}:{self.line}"


@dataclasses.dataclass
class TemplateAnalysis:
    """Variables a compiled template reads from its render context."""

    template: str
    # Variables read without a guard; rendering fails with NameError if any are missing.
    required: dict[str, list[Location]]
    # Variables read via a string lookup or under a presence guard.
    optional: dict[str, list[Location]]
    # All source files included in the compiled template (the template, layouts, partials).
    files: frozenset[str]
    # Keys read as `__vars__["x"]`, which only holds the controller output; a missing key raises KeyError.
    output_keys: dict[str, list[Location]] = dataclasses.field(default_factory=dict)
    # True if the template contains `from x import *`, which can bind arbitrary names.
    has_star_import: bool = False


@dataclasses.dataclass
class TemplateVariableReport:
    """Missing template variables found during a render."""

    template: str
    missing: dict[str, list[Location]]
    request_path: str | None = None

    def __str__(self) -> str:
        """Format the missing variables with up to three locations each."""
        where = f" (request {self.request_path})" if self.request_path else ""
        lines = [f"Template {self.template}{where} reads variables that its render context does not provide:"]
        for name, locations in sorted(self.missing.items()):
            places = ", ".join(str(location) for location in locations[:3])
            if len(locations) > 3:
                places += f" (+{len(locations) - 3} more)"

            lines.append(f"  - {name}: {places}")

        return "\n".join(lines)


class MissingTemplateVariablesError(NameError):
    """Raised in `raise` mode when a template reads variables missing from the render context."""

    def __init__(self, report: TemplateVariableReport):
        """Store `report` on the exception so callers and tests can inspect the missing variables."""
        super().__init__(str(report))
        self.report = report


TemplateCheckHandler = typing.Callable[[TemplateVariableReport], None]
TemplateCheckMode = typing.Literal["log", "raise"] | TemplateCheckHandler


# ---------------------------------------------------------------------------
# AST analysis
# ---------------------------------------------------------------------------


def _is_namespace(node: ast.expr) -> bool:
    """Return True if `node` is `locals()`, `globals()`, `vars()`, or `__vars__` (optionally with `.keys()`)."""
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
    """Return the string key from `<namespace>.get("name")`, or None."""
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
    """Return True if `.get(name, default)` has no default or a falsy literal default."""
    if len(call.args) < 2:
        return True

    default = call.args[1]
    return isinstance(default, ast.Constant) and not default.value


def _none_default(call: ast.Call) -> bool:
    """Return True if `.get(name, default)` returns None for a missing name."""
    if len(call.args) < 2:
        return True

    default = call.args[1]
    return isinstance(default, ast.Constant) and default.value is None


Guards = tuple[frozenset[str], frozenset[str]]
NO_GUARDS: Guards = (frozenset(), frozenset())


def _guards(test: ast.expr) -> Guards:
    """Return `(when_true, when_false)` sets of variable names proven to exist by `test`."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        when_true, when_false = _guards(test.operand)
        return when_false, when_true
    elif isinstance(test, ast.NamedExpr):
        return _guards(test.value)
    elif isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        # Every operand must be truthy, so all their when_true guards hold.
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
    """Extract guards from `"x" in locals()` or `locals().get("x") is not None` comparisons."""
    if isinstance(op, (ast.In, ast.NotIn)) and (name := _string(left)) is not None and _is_namespace(right):
        if isinstance(op, ast.In):
            return frozenset({name}), frozenset()
        else:
            return frozenset(), frozenset({name})

    name = _namespace_get(left) if isinstance(left, ast.Call) else None
    is_none = isinstance(right, ast.Constant) and right.value is None
    if name is None or not is_none:
        return NO_GUARDS
    elif not (isinstance(left, ast.Call) and _none_default(left)):
        # `locals().get("x", "fallback") is not None` is also true when x is missing, so it proves nothing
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
    """Return variable names bound by an assignment target (ignoring attributes and subscripts)."""
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}


def _arguments(args: ast.arguments) -> set[str]:
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg:
        every.append(args.vararg)

    if args.kwarg:
        every.append(args.kwarg)

    return {arg.arg for arg in every}


class _Bindings(ast.NodeVisitor):
    """Collect names bound in a single scope, without descending into nested functions or classes."""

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
    """Return names declared `global` and assigned inside nested functions."""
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
    # "__vars__" for `__vars__["x"]`, which only holds the controller output; None for the whole render context
    namespace: str | None = None


@dataclasses.dataclass
class _Scope:
    bound: set[str]
    # "function" (also lambdas; their bodies run later), "class" or "comprehension"
    kind: str


def _has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )


def _annotations(args: ast.arguments, returns: ast.expr | None) -> list[ast.expr]:
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    found = [arg.annotation for arg in every if arg is not None and arg.annotation is not None]
    if returns is not None:
        found.append(returns)

    return found


class _Reads(ast.NodeVisitor):
    """
    Collect reads of names the template does not bind itself, and whether a guard covers each read.

    Module-level code is followed in execution order: a read counts as bound only when every path to it assigns
    the name first. A name assigned on just some paths (one `if` branch) is an optional read. Function bodies run
    later, so there every module-level binding counts.
    """

    def __init__(self, module_bound: set[str], always_bound: set[str], eager_annotations: bool) -> None:
        # every name bound anywhere at module level, for function bodies
        self.module_bound = module_bound
        # names that functions assign with `global`; they may be bound whenever such a function has run
        self.always_bound = always_bound
        self.eager_annotations = eager_annotations
        # module-level flow: names bound on every path so far, and on at least one path so far
        self.bound_now: set[str] = set()
        self.maybe_bound: set[str] = set()
        self.scopes: list[_Scope] = []
        self.guarded: frozenset[str] = frozenset()
        self.all_guarded = False
        self.uses: list[_Use] = []
        # String-based lookups such as `locals().get("x")`, `"x" in locals()`, and `__vars__["x"]`.
        self.lookups: list[_Use] = []

    # -- helpers ----------------------------------------------------------

    def _visit_all(self, nodes: typing.Iterable[ast.AST | None]) -> None:
        for node in nodes:
            if node is not None:
                self.visit(node)

    def _with_guards(self, extra: frozenset[str], nodes: typing.Iterable[ast.AST]) -> None:
        previous = self.guarded
        self.guarded = previous | extra
        self._visit_all(nodes)
        self.guarded = previous

    def _in_scope(self, scope: _Scope, nodes: typing.Iterable[ast.AST]) -> None:
        self.scopes.append(scope)
        self._visit_all(nodes)
        self.scopes.pop()

    def _bind(self, names: typing.Iterable[str]) -> None:
        """Mark names as assigned; only module-level code changes the flow state."""
        if self.scopes:
            return

        names = set(names)
        self.bound_now |= names
        self.maybe_bound |= names

    def _branches(self, before: set[str], branches: typing.Iterable[typing.Callable[[], None]]) -> None:
        """Run each branch from the same starting state; afterwards only names bound in all of them are bound."""
        ends = []
        for branch in branches:
            self.bound_now = set(before)
            branch()
            ends.append(self.bound_now)

        self.bound_now = set.intersection(*ends) if ends else before

    def _resolve(self, name: str) -> str:
        """Return "bound", "maybe" (bound on some paths only) or "free" for a read of `name` here."""
        for depth, scope in enumerate(reversed(self.scopes)):
            # class-level names are only visible directly in the class body, not in its methods or comprehensions
            if scope.kind == "class" and depth > 0:
                continue

            if name in scope.bound:
                return "bound"

        if name in self.always_bound:
            return "bound"
        elif any(scope.kind == "function" for scope in self.scopes):
            if name in self.module_bound:
                return "bound"
            else:
                return "free"
        elif name in self.bound_now:
            return "bound"
        elif name in self.maybe_bound:
            return "maybe"
        else:
            return "free"

    def _read(self, name: str, lineno: int) -> None:
        if name in BUILTIN_NAMES:
            return

        resolved = self._resolve(name)
        if resolved == "bound":
            return

        guarded = resolved == "maybe" or self.all_guarded or name in self.guarded
        self.uses.append(_Use(name, lineno, guarded))

    def _namespace_read(self, node: ast.Subscript) -> None:
        """Record `__vars__["x"]` or `globals()["x"]`, which fail with KeyError when the key is missing."""
        if _is_namespace(node.value) and (name := _string(node.slice)) is not None:
            namespace = "__vars__" if isinstance(node.value, ast.Name) else None
            guarded = self.all_guarded or name in self.guarded
            self.lookups.append(_Use(name, node.lineno, guarded, namespace))

    def _visit_target(self, target: ast.expr) -> None:
        """Visit an assignment target: attribute and subscript targets read their object, names get bound."""
        self.visit(target)
        self._bind(_target_names(target))

    # -- names ------------------------------------------------------------

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._read(node.id, node.lineno)

    def visit_Call(self, node: ast.Call) -> None:
        if (name := _namespace_get(node)) is not None:
            self.lookups.append(_Use(name, node.lineno, True))

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # A plain store (`__vars__["x"] = 1`) does not need the key; a load or `del` does.
        if not isinstance(node.ctx, ast.Store):
            self._namespace_read(node)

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

    # -- statements, in execution order -----------------------------------

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for target in node.targets:
            self._visit_target(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_all([node.value])
        if self.eager_annotations and not self.scopes:
            self.visit(node.annotation)

        if node.value is not None:
            self._visit_target(node.target)
        else:
            # a bare annotation binds nothing
            self.visit(node.target)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        # `x += 1` reads x before assigning it
        self.visit(node.value)
        target = node.target
        if isinstance(target, ast.Name):
            self._read(target.id, target.lineno)
        elif isinstance(target, ast.Subscript):
            self._namespace_read(target)

        self._visit_target(target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        if all(scope.kind == "comprehension" for scope in self.scopes):
            # binds in the enclosing scope; inside a comprehension it may not run at all
            names = _target_names(node.target)
            if self.scopes:
                self.maybe_bound |= names
            else:
                self._bind(names)

    def visit_Delete(self, node: ast.Delete) -> None:
        self._visit_all(node.targets)
        if not self.scopes:
            for target in node.targets:
                self.bound_now -= _target_names(target)

    def visit_Import(self, node: ast.Import) -> None:
        self._bind(alias.asname or alias.name.split(".")[0] for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._bind(alias.asname or alias.name for alias in node.names if alias.name != "*")

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        before = set(self.bound_now)
        self._visit_target(node.target)
        self._visit_all(node.body)
        self._visit_all(node.orelse)
        # the body may not run at all
        self.bound_now = before

    visit_AsyncFor = visit_For

    def visit_While(self, node: ast.While) -> None:
        when_true, _ = _guards(node.test)
        self.visit(node.test)
        before = set(self.bound_now)
        self._with_guards(when_true, node.body)
        self._visit_all(node.orelse)
        self.bound_now = before

    def visit_If(self, node: ast.If) -> None:
        when_true, when_false = _guards(node.test)
        self.visit(node.test)
        self._branches(
            set(self.bound_now),
            [lambda: self._with_guards(when_true, node.body), lambda: self._with_guards(when_false, node.orelse)],
        )

    def visit_IfExp(self, node: ast.IfExp) -> None:
        when_true, when_false = _guards(node.test)
        self.visit(node.test)
        self._with_guards(when_true, [node.body])
        self._with_guards(when_false, [node.orelse])

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        # Short-circuiting means earlier operands can guard later ones, e.g. `"x" in locals() and x`.
        proven: frozenset[str] = frozenset()
        for value in node.values:
            self._with_guards(proven, [value])
            when_true, when_false = _guards(value)
            if isinstance(node.op, ast.And):
                proven |= when_true
            else:
                proven |= when_false

    def visit_Try(self, node: ast.Try) -> None:
        # also handles `try/except*` (ast.TryStar, Python 3.11+), which has the same fields
        before = set(self.bound_now)
        previous = self.all_guarded
        if any(_catches_name_error(handler) for handler in node.handlers):
            self.all_guarded = True

        def main() -> None:
            self._visit_all(node.body)
            self.all_guarded = previous
            self._visit_all(node.orelse)

        def handler_branch(handler: ast.ExceptHandler) -> typing.Callable[[], None]:
            def run() -> None:
                # the exception can happen before anything in the body ran
                self._visit_all([handler.type])
                if handler.name:
                    self._bind([handler.name])

                self._visit_all(handler.body)

            return run

        self._branches(before, [main, *(handler_branch(handler) for handler in node.handlers)])
        self.all_guarded = previous
        self._visit_all(node.finalbody)

    def visit_TryStar(self, node: typing.Any) -> None:
        # ast.TryStar only exists on Python 3.11+, so it is not named in the signature
        self.visit_Try(node)

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._visit_target(item.optional_vars)

        self._visit_all(node.body)

    visit_AsyncWith = visit_With

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)

        def case_branch(case: ast.match_case) -> typing.Callable[[], None]:
            def run() -> None:
                self.visit(case.pattern)
                self._bind(_Bindings().collect([case.pattern]).bound)
                self._visit_all([case.guard, *case.body])

            return run

        # no case may match, so the state before the match is one of the branches
        self._branches(set(self.bound_now), [lambda: None, *(case_branch(case) for case in node.cases)])

    # -- scopes -----------------------------------------------------------

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        # defaults, decorators and (before Python 3.14) annotations are evaluated where the function is defined
        self._visit_all([*node.args.defaults, *node.args.kw_defaults])
        if isinstance(node, ast.Lambda):
            self._in_scope(_Scope(_arguments(node.args), "function"), [node.body])
            return

        self._visit_all(node.decorator_list)
        if self.eager_annotations:
            self._visit_all(_annotations(node.args, node.returns))

        bindings = _Bindings().collect(node.body)
        bound = (bindings.bound | _arguments(node.args)) - bindings.declared_global
        self._in_scope(_Scope(bound, "function"), node.body)
        self._bind([node.name])

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function
    visit_Lambda = _visit_function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_all([*node.decorator_list, *node.bases, *node.keywords])
        bindings = _Bindings().collect(node.body)
        self._in_scope(_Scope(bindings.bound - bindings.declared_global, "class"), node.body)
        self._bind([node.name])

    def _visit_comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        # The first iterable is evaluated outside the comprehension; every later part runs inside it, in order.
        self.visit(node.generators[0].iter)

        scope = _Scope(set(), "comprehension")
        self.scopes.append(scope)
        proven: frozenset[str] = frozenset()
        for index, generator in enumerate(node.generators):
            if index > 0:
                self._with_guards(proven, [generator.iter])

            self.visit(generator.target)
            scope.bound |= _target_names(generator.target)
            for condition in generator.ifs:
                # earlier filters guard later filters and the element expression
                self._with_guards(proven, [condition])
                proven |= _guards(condition)[0]

        if isinstance(node, ast.DictComp):
            self._with_guards(proven, [node.key, node.value])
        else:
            self._with_guards(proven, [node.elt])

        self.scopes.pop()

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_DictComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension


def analyze_code(code: str) -> tuple[list[_Use], list[_Use], bool]:
    """Return `(name_reads, string_lookups, has_star_import)` for compiled template code."""
    tree = ast.parse(code)
    bindings = _Bindings().collect(tree.body)
    always_bound = _globally_assigned(tree)
    # Python 3.14 evaluates annotations lazily, as does `from __future__ import annotations`
    eager_annotations = sys.version_info < (3, 14) and not _has_future_annotations(tree)

    reads = _Reads(bindings.bound | always_bound, always_bound, eager_annotations)
    reads.visit(tree)
    return reads.uses, reads.lookups, bindings.star_import


# ---------------------------------------------------------------------------
# Renoir compilation
# ---------------------------------------------------------------------------


def _engine(path: str, delimiters: str) -> typing.Any:
    """Create a fresh Renoir engine with `reload=True` to avoid stale cached templates."""
    opening, closing = delimiters.split(" ")
    return py4web.core.Renoir(path=path, delimiters=(opening, closing), reload=True)


def _display_path(file_path: str, root: str) -> str:
    relative = os.path.relpath(file_path, root)
    if relative.startswith(".."):
        return file_path

    return relative


def _compile(engine: typing.Any, filename: str, scope: AnyDict) -> tuple[str, typing.Any, str]:
    """Compile a template and its includes to Python source, returning `(code, parser, file_path)`."""
    file_path = os.path.join(*engine.preload(filename))
    source = engine.prerender(engine.load(file_path), file_path)
    parser = engine.parser_cls(
        engine, source, name=file_path, scope=scope, lexers=engine.lexers, delimiters=engine.delimiters
    )
    return parser.render(), parser, file_path


def _dependency_files(engine: typing.Any, dependencies: dict[str, tuple[str, AnyDict]]) -> set[str]:
    """Return the file paths of a template's `extend` and `include` dependencies."""
    return {os.path.join(*engine.preload(name, **params)) for name, params in dependencies.values()}


class DynamicTemplateError(ValueError):
    """Raised for an `include` or `extend` whose filename is an expression evaluated at render time."""


def analyze_template(filename: str, path: str = ".", delimiters: str = "[[ ]]") -> TemplateAnalysis:
    """
    Compile a template the way py4web does and list the variables it reads from the render context.

    `filename` is resolved against `path`, as `py4web.core.render` does. A template whose `include` or `extend`
    filename is an expression (`[[include choose_partial()]]`) raises `DynamicTemplateError`: evaluating it here
    could pick a different file than the render does, or repeat its side effects.
    """
    engine = _engine(path, delimiters)
    try:
        # no names and no builtins, so a filename expression fails instead of running
        code, parser, file_path = _compile(engine, filename, {"__builtins__": {}})
    except TemplateError as error:
        if getattr(error, "message", "") != "Invalid template filename":
            raise

        raise DynamicTemplateError(
            f"{filename}: an include or extend filename is computed at render time, so it cannot be analysed"
        ) from error

    reference = parser.content.reference()
    root = path if os.path.isdir(path) else os.path.dirname(file_path)

    def locate(lineno: int) -> Location:
        try:
            source_file, lines = reference[lineno - 1]
            source = str(source_file)
            return Location(_display_path(source, root), int(lines[0]), os.path.realpath(source))
        except (IndexError, TypeError, ValueError):
            return Location(_display_path(file_path, root), 0, os.path.realpath(file_path))

    uses, lookups, star_import = analyze_code(code)
    required: dict[str, list[Location]] = {}
    optional: dict[str, list[Location]] = {}
    output_keys: dict[str, list[Location]] = {}
    for use in [*uses, *lookups]:
        if use.name == parser.writer:
            # Skip Renoir's internal output writer, which is always injected at render time.
            continue

        if use.guarded:
            bucket = optional
        elif use.namespace == "__vars__":
            bucket = output_keys
        else:
            bucket = required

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
        output_keys=output_keys,
        has_star_import=star_import,
    )


# ---------------------------------------------------------------------------
# Context comparison
# ---------------------------------------------------------------------------


def available_names(context: AnyDict, path: str = ".", delimiters: str = "[[ ]]") -> set[str]:
    """Return all names available to a template for `context`, including Renoir injectors and builtins."""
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
    """Return the required template variables missing from `context`; `__vars__` keys are shown as `__vars__["x"]`."""
    if analysis.has_star_import:
        return {}

    available = available_names(context, path, delimiters)
    missing = {name: places for name, places in analysis.required.items() if name not in available}

    # py4web's __vars__ is the controller output only, without what fixtures inject
    output = context.get("__vars__")
    if isinstance(output, dict):
        for key, places in analysis.output_keys.items():
            if key not in output:
                missing[f'__vars__["{key}"]'] = places

    return missing


class _AnalysisCache:
    """Cache template analyses until any of their source files change on disk."""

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

    def get(self, filename: str, path: str, delimiters: str) -> TemplateAnalysis:
        key = (filename, path, delimiters)
        with self._lock:
            entry = self._entries.get(key)

        if entry and self._mtimes(entry[1]) == entry[1]:
            return entry[0]

        analysis = analyze_template(filename, path, delimiters)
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
    # the filename is resolved against `path` inside the engine, exactly as py4web's render does
    analysis = _cache.get(filename, path, delimiters)
    missing = missing_variables(analysis, context, path, delimiters)
    return analysis, missing


def check_render(
    filename: str,
    context: AnyDict,
    path: str = ".",
    delimiters: str = "[[ ]]",
) -> TemplateVariableReport | None:
    """Check a template against `context` and return a report, or None if nothing is missing."""
    analysis, missing = _check(filename, context, path, delimiters)
    if not missing:
        return None

    return TemplateVariableReport(template=analysis.template, missing=missing, request_path=_request_path())


class _RenderHook:
    """Wraps `py4web.core.render` so each render is checked against the final render context."""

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

        if content is None and filename:
            # py4web renders a missing context as an empty one
            self.check(filename, context or {}, path, delimiters)

        return self.original(
            content=content, filename=filename, path=path, context=context, delimiters=delimiters, **kwargs
        )

    def check(self, filename: str, context: AnyDict, path: str, delimiters: str) -> None:
        """Analyze one render, record it for template coverage, and pass any missing variables to the handler."""
        file_path = os.path.realpath(os.path.join(path, filename))
        try:
            analysis, missing = _check(filename, context, path, delimiters)
        except Exception:
            # Never break rendering on analysis errors; let py4web report real template errors itself.
            logger.debug("Could not check template %s", filename, exc_info=True)
            self.recorder.record(RenderRecord(file_path, frozenset(), frozenset(), error=True))
            return

        files = frozenset(os.path.realpath(file) for file in analysis.files)
        # each missing name with the files that read it, so a report can attribute it to the right partial
        sources = frozenset(
            (name, location.path or file_path) for name, locations in missing.items() for location in locations
        )
        self.recorder.record(RenderRecord(file_path, files - {file_path}, sources))
        if missing:
            self.handler(TemplateVariableReport(analysis.template, missing, request_path=_request_path()))

    def install(self, mode: TemplateCheckMode, coverage_file: str | None = None) -> None:
        self.handler = _resolve_handler(mode)
        self.recorder = TemplateCoverageRecorder(coverage_file or data_file_from_env())
        if self.original is None:
            self.original = py4web.core.render
            # Use setattr because static type checkers reject direct reassignment of imported functions.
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
    """Return the mode from `PY4WEB_TEMPLATE_CHECK` ("log" or "raise"), or None if unset or disabled."""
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
    Install the render hook to check templates for missing variables.

    `mode` can be `"log"` (log warnings on `py4web_debug.template_check`),
    `"raise"` (raise `MissingTemplateVariablesError`), or a callable taking a
    `TemplateVariableReport`.

    `coverage_file` sets the base path for template coverage data (defaults to
    `PY4WEB_TEMPLATE_COVERAGE_FILE`, or a file in the system temp folder). Each
    process appends to `<coverage_file>.<host>.<pid>`.
    """
    _hook.install(mode, coverage_file)


def template_coverage() -> TemplateCoverageRecorder:
    """Return the active `TemplateCoverageRecorder` for this process."""
    return _hook.recorder


def uninstall_template_check() -> None:
    """Remove the render hook and stop checking template renders."""
    _hook.uninstall()


__all__ = [
    "DynamicTemplateError",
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
