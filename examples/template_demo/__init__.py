"""
Demo app for the template check: one page per case.

    PY4WEB_TEMPLATE_CHECK=1 py4web run examples   # open http://127.0.0.1:8000/template_demo, watch the terminal
    py4web-templates report                        # afterwards

PY4WEB_TEMPLATE_CHECK=raise turns the logged warnings into error pages.
"""

import typing

from py4web import action
from py4web.core import Fixture
from py4web.utils.factories import Inject

from py4web_debug import tools

# like an app's bootstrap: the template check itself is switched on by PY4WEB_TEMPLATE_CHECK
tools.enable(enabled=True, debugbar_enabled=False, set_env_var=False)


class AddStatic(Fixture):
    """Adds `STATIC` to the controller output, like a static-files fixture."""

    def __init__(self, name: str = "STATIC") -> None:
        self.name = name

    def on_success(self, context: dict[str, typing.Any]) -> None:
        if isinstance(context["output"], dict):
            context["output"].setdefault(self.name, "/template_demo/static/")


class AddLateValue(Fixture):
    """Adds `late_value`, but is listed before the template, so it only runs after rendering."""

    def on_success(self, context: dict[str, typing.Any]) -> None:
        if isinstance(context["output"], dict):
            context["output"]["late_value"] = "too late"


# shared by every page; fixtures listed after the template run before it renders
page_fixtures = (Inject(footer_text="Template check demo"), AddStatic())

PAGES = {
    "complete": "everything provided: no warning",
    "missing": "forgets `empty_message` in a branch that does not run: warning",
    "optional": "only optional variables: no warning",
    "fixture_order": "a fixture listed before the template: warning for `late_value`",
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
    # the template also reads `empty_message` when there are no orders; the check reports it right away
    return {"title": "Missing", "orders": ["#1", "#2"]}


@action("optional")
@action.uses("optional.html", *page_fixtures)
def optional() -> dict[str, typing.Any]:
    return {"title": "Optional"}


@action("fixture_order")
@action.uses(AddLateValue(), "fixture_order.html", *page_fixtures)
def fixture_order() -> dict[str, typing.Any]:
    return {"title": "Fixture order"}
