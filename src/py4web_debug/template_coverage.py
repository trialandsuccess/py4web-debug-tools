"""
Track which templates are rendered during a run and report uncovered templates.

For every checked render, the template check hook calls `record()` with the
rendered template, any layouts or partials it extends or includes, and any
missing variables. Layouts and partials count as covered once a rendered
template pulls them in, since their variables are checked against that render
context as well.

Each process appends to its own `<base>.<host>.<pid>` file so multiple worker
processes can record into the same run without locking. By default `<base>`
comes from `PY4WEB_TEMPLATE_COVERAGE_FILE`, falling back to a file in the
system temp folder:

    PY4WEB_TEMPLATE_CHECK=1 py4web run apps
    py4web-templates report
"""

import dataclasses
import fnmatch
import glob
import json
import logging
import os
import re
import socket
import tempfile
import threading
import typing

ENV_DATA_FILE = "PY4WEB_TEMPLATE_COVERAGE_FILE"
DEFAULT_DATA_FILE = os.path.join(tempfile.gettempdir(), "py4web-template-check", "renders")
TEMPLATE_EXTENSIONS = (".html", ".htm")

logger = logging.getLogger("py4web_debug.template_coverage")


@dataclasses.dataclass(frozen=True)
class RenderRecord:
    """Record of a single checked render, its dependency files, and any missing variables."""

    template: str
    files: frozenset[str]
    # (variable, file that reads it) for each variable missing from the render context
    missing: frozenset[tuple[str, str]]
    # True when template analysis failed, so variables could not be checked.
    error: bool = False

    def as_json(self) -> str:
        """Serialize the record as one JSON line."""
        return json.dumps(
            {
                "template": self.template,
                "files": sorted(self.files),
                "missing": sorted([name, source] for name, source in self.missing),
                "error": self.error,
            }
        )

    @classmethod
    def from_json(cls, line: str) -> "RenderRecord":
        """Deserialize a record written by `as_json()`."""
        data = json.loads(line)
        return cls(
            template=data["template"],
            files=frozenset(data["files"]),
            missing=frozenset((name, source) for name, source in data["missing"]),
            error=bool(data.get("error", False)),
        )


class TemplateCoverageRecorder:
    """Write each distinct render record once per process to that process's coverage file."""

    def __init__(self, data_file: str | None) -> None:
        """Write records to `<data_file>.<host>.<pid>.jsonl`, or keep them in memory only if `data_file` is None."""
        self.data_file = data_file
        self.records: set[RenderRecord] = set()
        # the records already in this process's coverage file, and which file that is
        self._written: set[RenderRecord] = set()
        self._written_to: str | None = None
        self._warned = False
        self._lock = threading.Lock()

    def process_file(self) -> str | None:
        """Return this process's coverage file path (reading the PID on each call to handle forks)."""
        if not self.data_file:
            return None

        return process_file_path(self.data_file, socket.gethostname(), os.getpid())

    def record(self, record: RenderRecord) -> None:
        """Store `record` and append it to the coverage file if that file does not have it yet."""
        with self._lock:
            self.records.add(record)
            target = self.process_file()
            if target is None:
                return

            if target != self._written_to or not os.path.exists(target):
                # a forked worker, or `report`/`erase` removed the file: the next run starts from scratch
                self._written = set()
                self._written_to = target

            if record in self._written:
                return

            try:
                os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
                with open(target, "a", encoding="utf-8") as file:
                    file.write(record.as_json() + "\n")
            except OSError as error:
                # coverage is a side channel: never let it break a page. A later render tries to write again.
                if not self._warned:
                    logger.warning("Could not write template coverage data to %s: %s", target, error)
                    self._warned = True

                return

            self._written.add(record)

    def rendered(self) -> set[str]:
        """Return the templates rendered directly by this process."""
        with self._lock:
            return {record.template for record in self.records}

    def covered(self) -> set[str]:
        """Return all template files covered by this process, including extended layouts and included partials."""
        with self._lock:
            return {file for record in self.records for file in record.files | {record.template}}


def data_file_from_env() -> str:
    """Return the coverage data base path from `PY4WEB_TEMPLATE_COVERAGE_FILE`, or the default temp path."""
    return os.environ.get(ENV_DATA_FILE) or DEFAULT_DATA_FILE


def process_file_path(data_file: str, host: str, pid: int) -> str:
    """Return the coverage file one process writes to: `<data_file>.<host>.<pid>.jsonl`."""
    return f"{data_file}.{host}.{pid}.jsonl"


def data_files(data_file: str) -> list[str]:
    """Return the per-process coverage files for `data_file`; other files with the same prefix are left alone."""
    folder, base = os.path.split(data_file)
    pattern = re.compile(re.escape(base) + r"\..+\.\d+\.jsonl\Z")
    try:
        names = os.listdir(folder or ".")
    except FileNotFoundError:
        return []

    return sorted(os.path.join(folder, name) for name in names if pattern.match(name))


def load_records(data_file: str) -> list[RenderRecord]:
    """Load and combine render records from every process file matching `data_file`."""
    records: list[RenderRecord] = []
    for file in data_files(data_file):
        with open(file, encoding="utf-8") as handle:
            records.extend(RenderRecord.from_json(line) for line in handle if line.strip())

    return records


def erase(data_file: str) -> int:
    """Delete all coverage files for `data_file` and return how many files were removed."""
    files = data_files(data_file)
    for file in files:
        os.remove(file)

    return len(files)


def find_templates(roots: typing.Iterable[str], omit: typing.Iterable[str] = (), strict: bool = False) -> set[str]:
    """
    Return all template files under `roots` (which may contain globs), excluding `omit` patterns.

    With `strict`, a root that matches no folder raises ValueError, so a typo cannot report 100% of nothing.
    """
    omit = list(omit)
    templates: set[str] = set()
    for pattern in roots:
        folders = [folder for folder in sorted(glob.glob(pattern)) if os.path.isdir(folder)]
        if strict and not folders:
            raise ValueError(f"Template root {pattern!r} matches no folder.")

        for root in folders:
            for directory, _, names in os.walk(root):
                for name in names:
                    if name.endswith(TEMPLATE_EXTENSIONS):
                        templates.add(os.path.realpath(os.path.join(directory, name)))

    return {template for template in templates if not any(fnmatch.fnmatch(template, item) for item in omit)}


@dataclasses.dataclass
class TemplateCoverageReport:
    """Summary of rendered, included-only, and uncovered templates for a run."""

    templates: set[str]
    rendered: set[str]
    covered: set[str]
    # Mapping of the file that reads a variable to the variables missing from its render context.
    missing: dict[str, set[str]]
    # Templates that failed analysis, so their variables were not checked.
    errors: set[str]

    @property
    def uncovered(self) -> set[str]:
        """Templates that were never rendered or pulled in via extend/include."""
        return self.templates - self.covered

    @property
    def percent(self) -> float:
        """Percentage of discovered templates that were covered."""
        if not self.templates:
            return 100.0

        return 100.0 * len(self.templates & self.covered) / len(self.templates)

    def as_dict(self, relative_to: str = ".") -> dict[str, typing.Any]:
        """Return the report as a JSON-serializable dict."""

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
        """Format the report as readable text."""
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
    """Return the nearest enclosing `templates` directory, or the file's own directory if none exists."""
    folder = os.path.dirname(template)
    while folder != os.path.dirname(folder):
        if os.path.basename(folder) == "templates":
            return folder

        folder = os.path.dirname(folder)

    return os.path.dirname(template)


def infer_roots(records: typing.Iterable[RenderRecord]) -> set[str]:
    """Infer template root directories from the rendered templates and the layouts and partials they used."""
    files = {file for record in records for file in {record.template, *record.files}}
    return {_templates_folder(os.path.realpath(file)) for file in files}


def build_report(
    records: typing.Iterable[RenderRecord],
    roots: typing.Iterable[str] = (),
    omit: typing.Iterable[str] = (),
) -> TemplateCoverageReport:
    """
    Compare recorded renders against all templates under `roots` (inferred from `records` if omitted).

    Missing variables and analysis errors are limited to the same templates, so `--root` and `--omit` scope the
    whole report.
    """
    records = list(records)
    explicit = bool(list(roots))
    templates = find_templates(list(roots) or sorted(infer_roots(records)), omit, strict=explicit)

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

        # attributed to the file that reads the variable, which may be a layout or partial
        for name, source in record.missing:
            missing.setdefault(os.path.realpath(source), set()).add(name)

    return TemplateCoverageReport(
        templates=templates,
        rendered=rendered,
        covered=covered,
        missing={source: names for source, names in missing.items() if source in templates},
        errors=errors & templates,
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
    "process_file_path",
]
