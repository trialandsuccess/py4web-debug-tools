"""
CLI entry point for `py4web-templates`.

    py4web-templates analyze apps/myapp/templates [page.html ...]
    py4web-templates report [--root 'apps/*/templates'] [--fail-under 80] [--keep]
    py4web-templates erase
"""

import argparse
import json
import os
import sys

from .template_check import Location, analyze_template
from .template_coverage import (
    ENV_DATA_FILE,
    build_report,
    data_file_from_env,
    erase,
    find_templates,
    load_records,
)


def _places(locations: list[Location]) -> str:
    return ", ".join(str(location) for location in locations)


def analyze(folder: str, templates: list[str]) -> int:
    """Print the variables each template reads. Returns 1 if any template fails to analyze."""
    if not templates:
        templates = sorted(os.path.relpath(file, folder) for file in find_templates([folder]))

    failed = 0
    for template in templates:
        try:
            analysis = analyze_template(template, folder)
        except Exception as error:
            # Layouts that are only meant to be extended can fail to compile standalone, so report and continue.
            print(f"{template}: could not analyse: {error}\n")
            failed += 1
            continue

        print(analysis.template)
        for name, locations in sorted(analysis.required.items()):
            print(f"  required  {name:<24} {_places(locations)}")

        for name, locations in sorted(analysis.optional.items()):
            print(f"  optional  {name:<24} {_places(locations)}")

        if not analysis.required and not analysis.optional:
            print("  (reads no variables)")

        print()

    return 1 if failed else 0


def report(args: argparse.Namespace) -> int:
    """Print the template coverage report and clear the saved data. Returns 2 if a `--fail-*` check fails."""
    records = load_records(args.data_file)
    if not records:
        print(f"No template renders recorded in {args.data_file}. Was PY4WEB_TEMPLATE_CHECK set for the app?")
        return 1

    try:
        result = build_report(records, args.root, args.omit)
    except ValueError as error:
        # a --root that matches nothing
        print(error, file=sys.stderr)
        return 1

    print(result.format(args.relative_to))
    if args.json_file:
        with open(args.json_file, "w", encoding="utf-8") as file:
            json.dump(result.as_dict(args.relative_to), file, indent=2)

    if not args.keep:
        # the next run starts fresh
        erase(args.data_file)

    if result.percent < args.fail_under:
        print(f"Template coverage {result.percent:.2f}% is below {args.fail_under:.2f}%.", file=sys.stderr)
        return 2
    elif args.fail_on_missing and result.missing:
        return 2
    else:
        return 0


DATA_FILE_HELP = (
    f"Base path for template coverage data (default: ${ENV_DATA_FILE}, or a file in the system temp folder)."
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="py4web-templates", description="Inspect py4web template variables and template coverage."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    analyze_command = commands.add_parser(
        "analyze", help="List the variables each template reads without running the app."
    )
    analyze_command.add_argument("folder", help="Path to the templates folder.")
    analyze_command.add_argument(
        "templates", nargs="*", help="Specific templates inside folder to analyze (default: all templates)."
    )

    report_command = commands.add_parser(
        "report", help="Show template coverage and any missing variables from recorded renders."
    )
    report_command.add_argument("--data-file", default=data_file_from_env(), help=DATA_FILE_HELP)
    report_command.add_argument(
        "--root",
        action="append",
        default=[],
        help=(
            "Template folder or glob to scan; can be passed multiple times. "
            "Defaults to the template folders of apps that rendered."
        ),
    )
    report_command.add_argument(
        "--omit",
        action="append",
        default=[],
        help="Glob pattern for template paths to exclude; can be passed multiple times.",
    )
    report_command.add_argument(
        "--fail-under", type=float, default=0.0, help="Exit with code 2 if template coverage is below this percentage."
    )
    report_command.add_argument(
        "--fail-on-missing", action="store_true", help="Exit with code 2 if any render had missing variables."
    )
    report_command.add_argument("--json", dest="json_file", help="Also write the report as JSON to this file.")
    report_command.add_argument("--relative-to", default=".", help="Display template paths relative to this folder.")
    report_command.add_argument(
        "--keep", action="store_true", help="Keep the template coverage data instead of deleting it after reporting."
    )

    erase_command = commands.add_parser("erase", help="Delete saved template coverage data.")
    erase_command.add_argument("--data-file", default=data_file_from_env(), help=DATA_FILE_HELP)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the `py4web-templates` CLI and return its exit code."""
    args = _parser().parse_args(argv)
    if args.command == "analyze":
        return analyze(args.folder, args.templates)

    if args.command == "erase":
        print(f"Removed {erase(args.data_file)} template coverage data file(s).")
        return 0
    else:
        return report(args)


if __name__ == "__main__":
    sys.exit(main())
