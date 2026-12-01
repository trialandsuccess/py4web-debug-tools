"""
The `py4web-templates` command.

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
    """Print the variables each template reads; returns 1 when a template could not be analysed."""
    if not templates:
        templates = sorted(os.path.relpath(file, folder) for file in find_templates([folder]))

    failed = 0
    for template in templates:
        try:
            analysis = analyze_template(template, folder)
        except Exception as error:
            # layouts that are only ever extended cannot be compiled on their own, so this is reported, not raised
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
    """Print the template coverage report and clear its data; returns 2 when a `--fail-*` threshold is not met."""
    records = load_records(args.data_file)
    if not records:
        print(f"No template renders recorded in {args.data_file}. Was PY4WEB_TEMPLATE_CHECK set for the app?")
        return 1

    result = build_report(records, args.root, args.omit)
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


DATA_FILE_HELP = f"Default: ${ENV_DATA_FILE}, or a fixed file in the temp folder."


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="py4web-templates", description="Check py4web templates.")
    commands = parser.add_subparsers(dest="command", required=True)

    analyze_command = commands.add_parser("analyze", help="List the variables templates read, without rendering.")
    analyze_command.add_argument("folder", help="The template folder (what `path` is for py4web's Template).")
    analyze_command.add_argument("templates", nargs="*", help="Templates inside the folder; default: all of them.")

    report_command = commands.add_parser("report", help="Report templates that were never rendered.")
    report_command.add_argument("--data-file", default=data_file_from_env(), help=DATA_FILE_HELP)
    report_command.add_argument(
        "--root",
        action="append",
        default=[],
        help="Template folder (or glob) to measure; repeatable. Default: the folders of the apps that rendered.",
    )
    report_command.add_argument("--omit", action="append", default=[], help="Path pattern to leave out; repeatable.")
    report_command.add_argument("--fail-under", type=float, default=0.0, help="Exit 2 when coverage is below this.")
    report_command.add_argument(
        "--fail-on-missing", action="store_true", help="Exit 2 when a render lacked a template variable."
    )
    report_command.add_argument("--json", dest="json_file", help="Also write the report as JSON to this file.")
    report_command.add_argument("--relative-to", default=".", help="Show paths relative to this folder.")
    report_command.add_argument("--keep", action="store_true", help="Keep the recorded data instead of clearing it.")

    erase_command = commands.add_parser("erase", help="Remove the coverage data of a previous run.")
    erase_command.add_argument("--data-file", default=data_file_from_env(), help=DATA_FILE_HELP)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run `py4web-templates`; returns the exit code."""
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
