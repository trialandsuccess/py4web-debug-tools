"""
Record which templates were rendered during a run, and report the ones that never were.

The render hook of the template check calls `record()` for every template it checks. Each record holds the
rendered template, every file it pulled in (extended layouts and included partials) and the variables its context
lacked. A partial counts as covered when a rendered template includes it, because its reads were checked against a
real render context as well.

Like coverage.py, every process writes its own data file next to the base path (`<base>.<host>.<pid>`), so several
processes can record into one run. The base path is `$PY4WEB_TEMPLATE_COVERAGE_FILE`, or a fixed file in the temp
folder, so the basic case needs no configuration:

    PY4WEB_TEMPLATE_CHECK=1 py4web run apps
    py4web-templates report
"""

import dataclasses
import fnmatch
import glob
import json
import os
import socket
import tempfile
import threading
import typing

ENV_DATA_FILE = "PY4WEB_TEMPLATE_COVERAGE_FILE"
DEFAULT_DATA_FILE = os.path.join(tempfile.gettempdir(), "py4web-template-check", "renders")
TEMPLATE_EXTENSIONS = (".html", ".htm")


@dataclasses.dataclass(frozen=True)
class RenderRecord:
    """One checked render: the template, the files it pulled in and the variables its context lacked."""

    template: str
    files: frozenset[str]
    missing: frozenset[str]
    # the analysis failed, so the template's variables were not checked
    error: bool = False

    def as_json(self) -> str:
        """Serialize the record as one line of the data file."""
        return json.dumps(
            {
                "template": self.template,
                "files": sorted(self.files),
                "missing": sorted(self.missing),
                "error": self.error,
            }
        )

    @classmethod
    def from_json(cls, line: str) -> "RenderRecord":
        """Read a record written by `as_json`."""
        data = json.loads(line)
        return cls(
            template=data["template"],
            files=frozenset(data["files"]),
            missing=frozenset(data["missing"]),
            error=bool(data.get("error", False)),
        )


class TemplateCoverageRecorder:
    """Append each distinct render record once per process to this process's data file."""

    def __init__(self, data_file: str | None) -> None:
        """Record to `<data_file>.<host>.<pid>`, or only in memory when `data_file` is None."""
        self.data_file = data_file
        self.records: set[RenderRecord] = set()
        self._lock = threading.Lock()

    def process_file(self) -> str | None:
        """This process's data file; the pid is read at write time, so forked workers each get their own."""
        if not self.data_file:
            return None

        return f"{self.data_file}.{socket.gethostname()}.{os.getpid()}"

    def record(self, record: RenderRecord) -> None:
        """Keep the record and append it to the data file when this process has not seen it before."""
        with self._lock:
            if record in self.records:
                return

            self.records.add(record)
            target = self.process_file()
            if target is None:
                return

            os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
            with open(target, "a", encoding="utf-8") as file:
                file.write(record.as_json() + "\n")

    def rendered(self) -> set[str]:
        """Templates this process rendered."""
        with self._lock:
            return {record.template for record in self.records}

    def covered(self) -> set[str]:
        """Template files this process checked: rendered templates and everything they pulled in."""
        with self._lock:
            return {file for record in self.records for file in record.files | {record.template}}


def data_file_from_env() -> str:
    """The base path of the coverage data: `$PY4WEB_TEMPLATE_COVERAGE_FILE`, or a fixed file in the temp folder."""
    return os.environ.get(ENV_DATA_FILE) or DEFAULT_DATA_FILE


def data_files(data_file: str) -> list[str]:
    """Every per-process data file for a base path (and the base path itself, when it exists)."""
    files = sorted(glob.glob(glob.escape(data_file) + ".*"))
    if os.path.isfile(data_file):
        files.insert(0, data_file)

    return files


def load_records(data_file: str) -> list[RenderRecord]:
    """Combine the records of every process that wrote to `data_file`."""
    records: list[RenderRecord] = []
    for file in data_files(data_file):
        with open(file, encoding="utf-8") as handle:
            records.extend(RenderRecord.from_json(line) for line in handle if line.strip())

    return records


def erase(data_file: str) -> int:
    """Remove the data of a previous run; returns the number of files removed."""
    files = data_files(data_file)
    for file in files:
        os.remove(file)

    return len(files)


def find_templates(roots: typing.Iterable[str], omit: typing.Iterable[str] = ()) -> set[str]:
    """Every template file below the roots (which may be globs), minus the paths matching an `omit` pattern."""
    omit = list(omit)
    templates: set[str] = set()
    for pattern in roots:
        for root in sorted(glob.glob(pattern)) or [pattern]:
            for directory, _, names in os.walk(root):
                for name in names:
                    if name.endswith(TEMPLATE_EXTENSIONS):
                        templates.add(os.path.realpath(os.path.join(directory, name)))

    return {template for template in templates if not any(fnmatch.fnmatch(template, item) for item in omit)}


@dataclasses.dataclass
class TemplateCoverageReport:
    """Which templates a run rendered, which it only reached through extend/include, and which it never checked."""

    templates: set[str]
    rendered: set[str]
    covered: set[str]
    # template -> variables its render context lacked in at least one render
    missing: dict[str, set[str]]
    # templates whose analysis failed, so their variables were not checked
    errors: set[str]

    @property
    def uncovered(self) -> set[str]:
        """Templates that were neither rendered nor pulled in by a rendered template."""
        return self.templates - self.covered

    @property
    def percent(self) -> float:
        """The share of templates that were checked, as a percentage."""
        if not self.templates:
            return 100.0

        return 100.0 * len(self.templates & self.covered) / len(self.templates)

    def as_dict(self, relative_to: str = ".") -> dict[str, typing.Any]:
        """The report as plain data, e.g. to merge into another coverage report."""

        def show(paths: typing.Iterable[str]) -> list[str]:
            return sorted(_display(path, relative_to) for path in paths)

        return {
            "percent_covered": round(self.percent, 2),
            "num_templates": len(self.templates),
            "num_covered": len(self.templates & self.covered),
            "rendered": show(self.templates & self.rendered),
            "included_only": show(self.templates & (self.covered - self.rendered)),
            "uncovered": show(self.uncovered),
            "missing_variables": {
                _display(template, relative_to): sorted(names) for template, names in sorted(self.missing.items())
            },
            "errors": show(self.errors),
        }

    def format(self, relative_to: str = ".") -> str:
        """A human-readable summary: uncovered templates, missing variables and the total."""
        data = self.as_dict(relative_to)
        lines: list[str] = []
        if data["uncovered"]:
            lines.append(f"Templates never rendered ({len(data['uncovered'])}):")
            lines.extend(f"  - {template}" for template in data["uncovered"])

        if data["missing_variables"]:
            lines.append("Templates rendered without variables they read:")
            for template, names in data["missing_variables"].items():
                lines.append(f"  - {template}: {', '.join(names)}")

        if data["errors"]:
            lines.append("Templates that could not be analysed:")
            lines.extend(f"  - {template}" for template in data["errors"])

        lines.append(
            f"Template coverage: {data['num_covered']}/{data['num_templates']} templates "
            f"({data['percent_covered']:.2f}%), {len(data['rendered'])} rendered directly"
        )
        return "\n".join(lines)


def _display(path: str, relative_to: str) -> str:
    relative = os.path.relpath(path, relative_to)
    if relative.startswith(".."):
        return path

    return relative


def _templates_folder(template: str) -> str:
    """The `templates` folder a template lives in (the closest one up), or its own folder when there is none."""
    folder = os.path.dirname(template)
    while folder != os.path.dirname(folder):
        if os.path.basename(folder) == "templates":
            return folder

        folder = os.path.dirname(folder)

    return os.path.dirname(template)


def infer_roots(records: typing.Iterable[RenderRecord]) -> set[str]:
    """The template folders of the apps that rendered something."""
    return {_templates_folder(os.path.realpath(record.template)) for record in records}


def build_report(
    records: typing.Iterable[RenderRecord],
    roots: typing.Iterable[str] = (),
    omit: typing.Iterable[str] = (),
) -> TemplateCoverageReport:
    """Compare the recorded renders with every template below the roots (default: the folders that rendered)."""
    records = list(records)
    roots = list(roots) or sorted(infer_roots(records))
    rendered: set[str] = set()
    covered: set[str] = set()
    missing: dict[str, set[str]] = {}
    errors: set[str] = set()
    for record in records:
        template = os.path.realpath(record.template)
        rendered.add(template)
        covered.add(template)
        covered |= {os.path.realpath(file) for file in record.files}
        if record.error:
            errors.add(template)

        if record.missing:
            missing.setdefault(template, set()).update(record.missing)

    return TemplateCoverageReport(
        templates=find_templates(roots, omit),
        rendered=rendered,
        covered=covered,
        missing=missing,
        errors=errors,
    )


__all__ = [
    "ENV_DATA_FILE",
    "RenderRecord",
    "TemplateCoverageRecorder",
    "TemplateCoverageReport",
    "build_report",
    "data_file_from_env",
    "erase",
    "find_templates",
    "infer_roots",
    "load_records",
]
