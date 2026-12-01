import contextlib
import json
import logging
import os
import typing
from pathlib import Path

import py4web.core
import pytest
from py4web.core import Fixture, Template, action, request
from py4web.utils.factories import Inject

from src.py4web_debug.core import DebugTools
from src.py4web_debug.template_check import (
    ENV_CHECK,
    Location,
    MissingTemplateVariablesError,
    TemplateVariableReport,
    analyze_template,
    install_template_check,
    template_coverage,
    uninstall_template_check,
)
from src.py4web_debug.template_cli import main as cli_main
from src.py4web_debug.template_coverage import (
    ENV_DATA_FILE,
    RenderRecord,
    build_report,
    load_records,
)

AnyDict = dict[str, typing.Any]


@pytest.fixture(autouse=True)
def app_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> typing.Iterator[Path]:
    # Template.on_success always computes the app folder, even when the template has its own path
    monkeypatch.setenv("PY4WEB_APPS_FOLDER", str(tmp_path))
    # keep recorded renders out of the shared default location in the temp folder
    monkeypatch.setenv(ENV_DATA_FILE, str(tmp_path / ".renders"))
    request.app_name = "app"
    yield tmp_path
    uninstall_template_check()


@pytest.fixture
def reports() -> typing.Iterator[list[TemplateVariableReport]]:
    collected: list[TemplateVariableReport] = []
    install_template_check(collected.append)
    yield collected


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)


def run_action(
    root: Path,
    output: AnyDict,
    *after: Fixture,
    before: tuple[Fixture, ...] = (),
    template: str = "page.html",
    template_cls: type[Template] = Template,
) -> str:
    """Run a controller through py4web's real fixture pipeline: before..., template, after..."""

    def controller() -> AnyDict:
        return dict(output)

    wrapped = action.uses(*before, template_cls(template, path=str(root)), *after)(controller)
    return typing.cast(str, wrapped())


def missing_names(reports: list[TemplateVariableReport]) -> set[str]:
    return {name for report in reports for name in report.missing}


class AddsToOutput(Fixture):
    """Like py4web_debug's static_hash or py4web's Auth: adds a value to the output dict."""

    def __init__(self, **values: typing.Any) -> None:
        self.values = values

    def on_success(self, context: AnyDict) -> None:
        if isinstance(context["output"], dict):
            for name, value in self.values.items():
                context["output"].setdefault(name, value)


class InjectsLate(Fixture):
    """Writes `template_inject` from on_success, like a site-link helper fixture."""

    def on_success(self, context: AnyDict) -> None:
        context["template_inject"]["late_helper"] = lambda: "late"


class EditableTemplate(Template):
    """A Template subclass that adds output values and then calls super(), like a content-editable template."""

    def on_success(self, context: AnyDict) -> None:
        context["output"]["editable_flag"] = True
        super().on_success(context)


# ---------------------------------------------------------------------------
# Every way a variable reaches the template
# ---------------------------------------------------------------------------


def test_names_from_every_source_are_recognised(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    write(
        app_folder,
        {
            "page.html": (
                "[[=from_controller]] [[=injected]] [[=STATIC]] [[=late_helper()]] [[=editable_flag]]\n"
                "[[=request.method]] [[=URL('x')]] [[=A('link')]] [[=XML('<b>')]] [[=__vars__]]\n"
                "[[=len([1])]] [[=sorted([2, 1])]]\n"
            )
        },
    )

    html = run_action(
        app_folder,
        {"from_controller": "c"},
        Inject(injected="i"),
        AddsToOutput(STATIC="s"),
        InjectsLate(),
        template_cls=EditableTemplate,
    )

    assert "c i s late True" in html
    assert reports == []


def test_missing_controller_variable_is_reported_with_location(
    app_folder: Path, reports: list[TemplateVariableReport]
) -> None:
    write(app_folder, {"page.html": "<p>[[=present]]</p>\n[[if present == 'never':]]\n[[=absent]]\n[[pass]]\n"})

    run_action(app_folder, {"present": "yes"})

    assert len(reports) == 1
    assert reports[0].template == "page.html"
    # the branch did not run, yet the name is still found
    assert reports[0].missing == {"absent": [Location("page.html", 3)]}


def test_fixture_that_runs_after_rendering_does_not_count(
    app_folder: Path, reports: list[TemplateVariableReport]
) -> None:
    # on_success runs in reverse order, so a fixture listed before the template only adds its value after rendering
    write(app_folder, {"page.html": "[[if False:]][[=STATIC]][[pass]]"})

    run_action(app_folder, {}, before=(AddsToOutput(STATIC="s"),))

    assert missing_names(reports) == {"STATIC"}


def test_template_subclass_that_bypasses_nothing_is_still_checked(
    app_folder: Path, reports: list[TemplateVariableReport]
) -> None:
    write(app_folder, {"page.html": "[[if False:]][[=nowhere]][[pass]]"})

    run_action(app_folder, {}, template_cls=EditableTemplate)

    assert missing_names(reports) == {"nowhere"}


# ---------------------------------------------------------------------------
# Names the template binds itself
# ---------------------------------------------------------------------------


def test_template_bindings_are_not_reported(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    write(
        app_folder,
        {
            "page.html": """\
[[assigned = 1]][[=assigned]]
[[first, *rest = [1, 2]]][[=first]][[=rest]]
[[for item in [1]:]][[=item]][[pass]]
[[def helper(arg, *args, kw=1, **kwargs):]][[local = arg]][[return local, args, kw, kwargs]][[=helper(1)]]
[[=(lambda x: x)(1)]]
[[=[value for value in range(2) if value]]]
[[={key: val for key, val in {}.items()}]]
[[import json]][[=json.dumps(1)]]
[[from os import path as os_path]][[=os_path.sep]]
[[import contextlib]][[with contextlib.nullcontext(5) as managed:]][[=managed]][[pass]]
[[try:]][[raise ValueError()]][[except ValueError as error:]][[=error]][[pass]]
[[if (walrused := 3):]][[=walrused]][[pass]]
[[=[(caught := v) for v in [1]]]][[=caught]]
[[def sets_global():]][[global from_function]][[from_function = 1]][[return]][[sets_global()]][[=from_function]]
[[class Thing:]][[attr = 1]][[pass]][[=Thing.attr]]
[[match {"a": 1}:]][[case {"a": matched, **others}:]][[=matched]][[=others]]
[[case [captured, *starred]:]][[=captured]][[=starred]][[pass]]
"""
        },
    )

    run_action(app_folder, {})

    assert reports == []


def test_function_locals_do_not_hide_missing_globals(app_folder: Path) -> None:
    write(
        app_folder,
        {"page.html": "[[def show(local):]][[return local, from_context]][[if False:]][[=show(1)]][[pass]]"},
    )

    analysis = analyze_template("page.html", str(app_folder))

    assert set(analysis.required) == {"from_context"}


# ---------------------------------------------------------------------------
# Optional names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template",
    [
        "[[=locals().get('maybe')]]",
        "[[=globals().get('maybe', '')]]",
        "[[=__vars__.get('maybe')]]",
        "[[if 'maybe' in locals():]][[=maybe]][[pass]]",
        "[[if 'maybe' in globals().keys():]][[=maybe]][[pass]]",
        "[[if 'maybe' in __vars__:]][[=maybe]][[pass]]",
        "[[if 'maybe' not in locals():]]none[[else:]][[=maybe]][[pass]]",
        "[[if not 'maybe' in locals():]]none[[else:]][[=maybe]][[pass]]",
        "[[if locals().get('maybe'):]][[=maybe.name]][[pass]]",
        "[[if locals().get('maybe') is not None:]][[=maybe]][[pass]]",
        "[[if globals().get('maybe') and True:]][[=maybe]][[pass]]",
        "[[=maybe.gid if locals().get('maybe') else 'new']]",
        "[[='maybe' in locals() and maybe]]",
        "[[='maybe' not in locals() or maybe]]",
        "[[=[maybe for _ in [1] if 'maybe' in locals()]]]",
        "[[while 'maybe' in locals():]][[=maybe]][[break]]",
        "[[try:]][[=maybe]][[except NameError:]]none[[pass]]",
        "[[try:]][[=maybe]][[except (KeyError, NameError):]]none[[pass]]",
        "[[try:]][[=maybe]][[except:]]none[[pass]]",
    ],
)
def test_optional_names_are_not_reported(
    app_folder: Path, reports: list[TemplateVariableReport], template: str
) -> None:
    write(app_folder, {"page.html": template})

    run_action(app_folder, {})

    assert reports == []
    assert "maybe" in analyze_template("page.html", str(app_folder)).optional


@pytest.mark.parametrize(
    "template",
    [
        # a truthy default does not prove the name exists
        "[[if globals().get('maybe', True):]][[=maybe]][[pass]]",
        # `or` proves nothing about its operands in the body
        "[[if 'maybe' in locals() or True:]][[=maybe]][[pass]]",
        # the guard covers the other branch
        "[[if 'maybe' in locals():]]yes[[else:]][[=maybe]][[pass]]",
        # a guard on a different name
        "[[if 'other' in locals():]][[=maybe]][[pass]]",
        # catching something other than NameError
        "[[try:]][[=maybe]][[except KeyError:]]none[[pass]]",
        # subscripting the namespace fails just like a plain read
        "[[if False:]][[=__vars__['maybe']]][[pass]]",
    ],
)
def test_unguarded_reads_are_reported(app_folder: Path, reports: list[TemplateVariableReport], template: str) -> None:
    write(app_folder, {"page.html": template})

    # the reads that do run fail in the real render as well
    with contextlib.suppress(NameError, KeyError):
        run_action(app_folder, {})

    assert missing_names(reports) == {"maybe"}


# ---------------------------------------------------------------------------
# extend, include and block
# ---------------------------------------------------------------------------


def test_extend_include_and_block_are_followed(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    templates = app_folder / "templates"
    write(
        templates,
        {
            "layout.html": "<title>[[=page_title]]</title>[[block content]][[end]][[include 'parts/footer.html']]",
            "parts/footer.html": "<footer>\n[[if False:]][[=footer_text]][[pass]]\n</footer>",
            "../shared/menu.html": "[[if False:]][[=menu_items]][[pass]]",
            "page.html": (
                "[[extend 'layout.html']]\n[[block content]]\n[[=body]]\n[[include '../shared/menu.html']]\n[[end]]\n"
            ),
        },
    )

    run_action(templates, {"page_title": "t", "body": "b"})

    assert len(reports) == 1
    assert reports[0].missing == {
        "footer_text": [Location("parts/footer.html", 2)],
        # outside the template folder, so shown with its full path
        "menu_items": [Location(str(app_folder / "shared/menu.html"), 1)],
    }


def test_dynamic_include_uses_the_render_context(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    write(
        app_folder,
        {
            "page.html": "[[include partial]]",
            "partial.html": "[[if False:]][[=from_partial]][[pass]]",
        },
    )

    run_action(app_folder, {"partial": "partial.html"})

    assert missing_names(reports) == {"from_partial"}


def test_changed_include_is_analysed_again(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    write(app_folder, {"page.html": "[[include 'part.html']]", "part.html": "fine"})
    run_action(app_folder, {})

    part = app_folder / "part.html"
    part.write_text("[[if False:]][[=new_name]][[pass]]")
    stat = part.stat()
    os.utime(part, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    run_action(app_folder, {})

    assert missing_names(reports) == {"new_name"}


# ---------------------------------------------------------------------------
# Modes and installation
# ---------------------------------------------------------------------------


def test_raise_mode_raises_before_rendering(app_folder: Path) -> None:
    write(app_folder, {"page.html": "[[if False:]][[=absent]][[pass]]"})
    install_template_check("raise")

    with pytest.raises(MissingTemplateVariablesError) as raised:
        run_action(app_folder, {})

    assert "absent: page.html:1" in str(raised.value)
    assert set(raised.value.report.missing) == {"absent"}


def test_log_mode_logs_a_warning(app_folder: Path, caplog: pytest.LogCaptureFixture) -> None:
    write(app_folder, {"page.html": "[[if False:]][[=absent]][[pass]]"})
    install_template_check("log")

    with caplog.at_level(logging.WARNING, logger="py4web_debug.template_check"):
        run_action(app_folder, {})

    assert "absent: page.html:1" in caplog.text


def test_broken_template_is_left_to_py4web(app_folder: Path, reports: list[TemplateVariableReport]) -> None:
    write(app_folder, {"page.html": "[[include 'does_not_exist.html']]"})

    with pytest.raises(Exception, match="Unable to open included view file"):
        run_action(app_folder, {})

    assert reports == []


def test_uninstall_restores_py4web_render() -> None:
    original = py4web.core.render
    install_template_check("log")
    install_template_check("raise")

    assert py4web.core.render is not original

    uninstall_template_check()

    assert py4web.core.render is original


def test_enable_installs_and_disable_removes_the_check() -> None:
    original = py4web.core.render
    tools = DebugTools()

    tools.enable(
        enabled=True,
        errorpage_enabled=False,
        debugbar_enabled=False,
        set_env_var=False,
        template_check="raise",
    )
    assert py4web.core.render is not original

    tools.enable(enabled=False, set_env_var=False)
    assert py4web.core.render is original


def test_environment_turns_the_check_on_without_code_changes(app_folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # how a test container switches it on: the app's own tools.enable() call stays as it is
    write(app_folder, {"page.html": "[[if False:]][[=absent]][[pass]]"})
    data_file = app_folder / ".template_coverage"
    monkeypatch.setenv(ENV_CHECK, "raise")
    monkeypatch.setenv(ENV_DATA_FILE, str(data_file))

    DebugTools().enable(enabled=False, set_env_var=False)

    with pytest.raises(MissingTemplateVariablesError):
        run_action(app_folder, {})

    assert [record.template for record in load_records(str(data_file))] == [str(app_folder / "page.html")]


@pytest.mark.parametrize("value", ["", "0", "off", "False"])
def test_environment_values_that_leave_the_check_off(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    original = py4web.core.render
    monkeypatch.setenv(ENV_CHECK, value)

    DebugTools().enable(enabled=True, errorpage_enabled=False, debugbar_enabled=False, set_env_var=False)

    assert py4web.core.render is original


def test_explicit_argument_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    original = py4web.core.render
    monkeypatch.setenv(ENV_CHECK, "raise")

    DebugTools().enable(
        enabled=True, errorpage_enabled=False, debugbar_enabled=False, set_env_var=False, template_check=False
    )

    assert py4web.core.render is original


def test_invalid_environment_value_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_CHECK, "loud")

    with pytest.raises(ValueError, match="PY4WEB_TEMPLATE_CHECK='loud' is not valid"):
        DebugTools().enable(enabled=False, set_env_var=False)


# ---------------------------------------------------------------------------
# Template coverage
# ---------------------------------------------------------------------------


def coverage_templates(root: Path) -> None:
    write(
        root,
        {
            "layout.html": "[[block content]][[end]][[include 'parts/footer.html']]",
            "parts/footer.html": "footer",
            "page.html": "[[extend 'layout.html']][[block content]][[=body]][[end]]",
            "gap.html": "[[if False:]][[=absent]][[pass]]",
            "never.html": "never rendered",
            "parts/unused.html": "never included",
        },
    )


def test_coverage_records_rendered_and_included_templates(app_folder: Path) -> None:
    coverage_templates(app_folder)
    data_file = app_folder / "cov" / ".template_coverage"
    install_template_check(lambda _: None, coverage_file=str(data_file))

    run_action(app_folder, {"body": "b"})
    run_action(app_folder, {"body": "again"})
    run_action(app_folder, {}, template="gap.html")

    report = build_report(load_records(str(data_file)), [str(app_folder)])
    names = report.as_dict(relative_to=str(app_folder))

    assert names["rendered"] == ["gap.html", "page.html"]
    assert names["included_only"] == ["layout.html", "parts/footer.html"]
    assert names["uncovered"] == ["never.html", "parts/unused.html"]
    assert names["missing_variables"] == {"gap.html": ["absent"]}
    assert report.percent == pytest.approx(100 * 4 / 6)
    # every distinct render is written once per process
    assert len(load_records(str(data_file))) == 2
    assert template_coverage().rendered() == {str(app_folder / "page.html"), str(app_folder / "gap.html")}


def test_coverage_combines_processes_and_marks_failed_analysis(app_folder: Path) -> None:
    coverage_templates(app_folder)
    data_file = app_folder / ".template_coverage"
    other_process = Path(f"{data_file}.otherhost.123")
    other_process.write_text(RenderRecord(str(app_folder / "never.html"), frozenset(), frozenset()).as_json() + "\n")
    write(app_folder, {"broken.html": "[[include 'missing.html']]"})
    install_template_check(lambda _: None, coverage_file=str(data_file))

    with pytest.raises(Exception, match="Unable to open included view file"):
        run_action(app_folder, {}, template="broken.html")

    report = build_report(load_records(str(data_file)), [str(app_folder)], omit=["*/parts/*"])
    names = report.as_dict(relative_to=str(app_folder))

    assert names["rendered"] == ["broken.html", "never.html"]
    assert names["errors"] == ["broken.html"]
    assert names["uncovered"] == ["gap.html", "layout.html", "page.html"]


def test_coverage_file_from_environment(app_folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coverage_templates(app_folder)
    data_file = app_folder / ".from_env"
    monkeypatch.setenv(ENV_DATA_FILE, str(data_file))
    install_template_check(lambda _: None)

    run_action(app_folder, {"body": "b"})

    assert [record.template for record in load_records(str(data_file))] == [str(app_folder / "page.html")]


def test_coverage_command_reports_and_fails_under_threshold(
    app_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    coverage_templates(app_folder)
    data_file = app_folder / ".template_coverage"
    json_file = app_folder / "template_coverage.json"
    install_template_check(lambda _: None, coverage_file=str(data_file))
    run_action(app_folder, {}, template="gap.html")

    args = ["--data-file", str(data_file), "--root", str(app_folder), "--relative-to", str(app_folder)]
    passing = cli_main(["report", *args, "--keep", "--json", str(json_file)])
    failing = cli_main(["report", *args, "--keep", "--fail-under", "50"])
    missing = cli_main(["report", *args, "--fail-on-missing"])
    output = capsys.readouterr().out

    assert (passing, failing, missing) == (0, 2, 2)
    assert "  - never.html" in output
    assert "  - gap.html: absent" in output
    assert "Template coverage: 1/6 templates (16.67%), 1 rendered directly" in output
    assert json.loads(json_file.read_text())["num_covered"] == 1
    # the last report ran without --keep, so the next run starts fresh
    assert load_records(str(data_file)) == []


def test_basic_case_needs_no_configuration(
    app_folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # PY4WEB_TEMPLATE_CHECK=1 py4web run ... ; py4web-templates report
    templates = app_folder / "app" / "templates"
    coverage_templates(templates)
    monkeypatch.setenv(ENV_CHECK, "1")
    DebugTools().enable(enabled=False, set_env_var=False)

    run_action(templates, {"body": "b"})
    exit_code = cli_main(["report", "--relative-to", str(templates)])
    output = capsys.readouterr().out

    assert exit_code == 0
    # the folders to measure come from the renders, so the app's other templates count too
    assert "Templates never rendered (3):\n  - gap.html\n  - never.html\n  - parts/unused.html" in output
    assert "Template coverage: 3/6 templates (50.00%), 1 rendered directly" in output
    assert cli_main(["report"]) == 1
    assert "No template renders recorded" in capsys.readouterr().out


def test_analyze_command_lists_required_and_optional_names(capsys: pytest.CaptureFixture[str]) -> None:
    templates = Path(__file__).parent.parent / "examples" / "template_demo" / "templates"

    exit_code = cli_main(["analyze", str(templates), "missing.html", "optional.html", "never.html"])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "  required  empty_message            missing.html:7" in output
    assert "  required  footer_text              parts/footer.html:1" in output
    assert "  optional  notice                   optional.html:4" in output
    assert "never.html\n  (reads no variables)" in output


def test_analyze_command_reports_templates_it_cannot_compile(
    app_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(app_folder, {"good.html": "[[=x]]", "broken.html": "[[if True:]]no pass"})

    exit_code = cli_main(["analyze", str(app_folder)])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "broken.html: could not analyse" in output
    assert "  required  x" in output
