"""
Demo app showing how the template check behaves on different pages.

    PY4WEB_TEMPLATE_CHECK=1 py4web run examples
    py4web-templates report

Open http://127.0.0.1:8000/template_demo, click through the pages, and watch
the terminal for warnings. Afterwards, run `py4web-templates report` to see the
template coverage report.

Use `PY4WEB_TEMPLATE_CHECK=raise` to raise an error page instead of logging
warnings.
"""

import typing

from py4web import action
from py4web.core import Fixture
from py4web.utils.factories import Inject

from py4web_debug import tools

# Typical app setup: PY4WEB_TEMPLATE_CHECK controls whether the template check is active.
tools.enable(enabled=True, debugbar_enabled=False, set_env_var=False)


class AddStatic(Fixture):
    """Adds a `STATIC` path to the controller output dict."""

    def __init__(self, name: str = "STATIC") -> None:
        self.name = name

    def on_success(self, context: dict[str, typing.Any]) -> None:
        if isinstance(context["output"], dict):
            context["output"].setdefault(self.name, "/template_demo/static/")


class AddLateValue(Fixture):
    """Adds `late_value` to the output dict. Used in `fixture_order` to show a fixture running after rendering."""

    def on_success(self, context: dict[str, typing.Any]) -> None:
        if isinstance(context["output"], dict):
            context["output"]["late_value"] = "too late"


# Shared by all pages. Fixtures listed after the template run before rendering.
page_fixtures = (Inject(footer_text="Template check demo"), AddStatic())

PAGES = {
    "complete": (
        "All required variables are provided by the controller, fixtures, and the template itself. Expect no warning."
    ),
    "missing": (
        "The controller omits 'empty_message', which is only used in an else branch that does not run. "
        "Expect a warning for 'empty_message'."
    ),
    "optional": (
        "Missing variables are only read via optional lookups and guards (like locals().get() and 'in locals()'). "
        "Expect no warning."
    ),
    "fixture_order": (
        "AddLateValue is listed before the template in @action.uses, so it sets 'late_value' after rendering. "
        "Expect a warning for 'late_value'."
    ),
}


@action("index")
@action.uses("index.html", *page_fixtures)
def index() -> dict[str, typing.Any]:
    return {"title": "Template check demo", "pages": PAGES.items()}


@action("complete")
@action.uses("complete.html", Inject(greeting="Hello"), *page_fixtures)
def complete() -> dict[str, typing.Any]:
    return {"title": "Complete", "user_name": "Ada", "scores": [3, 4]}


@action("missing")
@action.uses("missing.html", *page_fixtures)
def missing() -> dict[str, typing.Any]:
    # missing.html also reads empty_message in its else branch, so the check reports it even when orders is non-empty.
    return {"title": "Missing", "orders": ["#1", "#2"]}


@action("optional")
@action.uses("optional.html", *page_fixtures)
def optional() -> dict[str, typing.Any]:
    return {"title": "Optional"}


@action("fixture_order")
@action.uses(AddLateValue(), "fixture_order.html", *page_fixtures)
def fixture_order() -> dict[str, typing.Any]:
    return {"title": "Fixture order"}
