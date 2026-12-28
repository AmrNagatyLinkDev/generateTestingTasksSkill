#!/usr/bin/env python
"""Build a Tasks/<stem>-tasks.md testing-task sheet from a Testcases/*.md suite.

The test case count is read from the suite markdown (authoritative), the estimates are
calculated from it, and the task sheet is written out. Any Azure DevOps ID already
recorded in the target file is carried forward so a rebuild can never orphan a synced task.

When no suite exists yet, pass a UserStories/*.md file instead together with
--estimated-cases (and --estimated-positive): the sheet is then built from a projected case
count and every count is labelled "estimated" so nobody mistakes it for a measured one.
"""

import argparse
import datetime
import re
import sys
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

COMPLEXITY = {
    "simple": Decimal("0.15"),
    "average": Decimal("0.2"),
    "hard": Decimal("0.25"),
    "complex": Decimal("0.3"),
    "very-complex": Decimal("0.5"),
}

LANGUAGES = {1: Decimal("1"), 2: Decimal("1.5"), 3: Decimal("2")}
PLATFORMS = {1: Decimal("1"), 2: Decimal("1.5")}

# key -> (task name, sub activity)
#
# Every sub activity here is an exact value from the live Custom.SubActivity picklist in
# DS-OR-GAA -- sync-tasks sends it verbatim, and ADO rejects anything the picklist does not
# hold. Spelling, casing and spacing all matter; do not "tidy" these strings.
#
# Two of them are deliberate choices, not the project's most common ones: the team files its
# own retesting under "Retesting" and its compatibility work under "Responsive", but this
# skill keeps "Regression Test" and "Integration Test" so the four QC tasks stay distinct on
# the board. Confirmed 2026-09-01. Change them only if the user asks again.
TASKS = {
    "execution": ("QC | Test execution", "Smoke Test"),
    "retesting": ("QC | Retesting", "Regression Test"),
    "responsive": ("QC | Responsive testing", "Responsive"),
    "browsers": ("QC | Browsers compatibility", "Integration Test"),
}

SCOPE_TASKS = {
    "portal": ["execution", "retesting", "responsive", "browsers"],
    "backoffice": ["execution", "retesting"],
    "mobile": ["execution", "retesting"],
}

SCOPE_LABEL = {
    "portal": "Portal (front-end)",
    "backoffice": "Back office (portal administration)",
    "mobile": "Mobile app",
}

CASE_HEADING = re.compile(r"^##\s+TC-\d+-\d+\s+—\s+(.+?)\s*$")
STORY_HEADING = re.compile(r"^#\s+US-(\d+)\s*(?:—|-|–)?\s*(.*?)\s*$")
TASK_HEADING = re.compile(r"^##\s+(QC \| .+?)\s*$")
POSITIVE_ROW = re.compile(r"^\|\s*Scenario Type\s*\|\s*Positive\s*\|\s*$")
SPLIT_ROW = re.compile(r"^\|\s*Positive / Negative\s*\|\s*(\d+)\s*/\s*(\d+)\s*\|\s*$")


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def esc(text):
    return text.replace("|", r"\|")


def hours(value):
    """The recorded estimate: always rounded UP to a whole hour."""
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_CEILING)


def raw(value):
    """An unrounded intermediate, rendered without trailing zeros: 10.125, 1.5, 6."""
    text = format(Decimal(value).normalize(), "f")
    return text


def read_header_table(lines):
    """Pull the leading | Field | Value | table of a generated markdown file."""
    fields = {}
    for line in lines:
        if CASE_HEADING.match(line) or TASK_HEADING.match(line):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if len(cells) == 2 and cells[0] not in ("Field", "---"):
            fields.setdefault(cells[0], cells[1])
    return fields


def parse_suite(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    header = read_header_table(lines)
    count = sum(1 for line in lines if CASE_HEADING.match(line))
    if not count:
        die(f"no test cases found in {path} — expected '## TC-<story>-NNN — <title>' headings")

    story_id = header.get("User Story ID")
    if not story_id or not story_id.isdigit():
        die(f"could not read a numeric 'User Story ID' from {path}")

    declared = header.get("Test Cases")
    if declared and declared.isdigit() and int(declared) != count:
        print(
            f"warning: header says 'Test Cases | {declared}' but {count} TC- sections were found; "
            f"using the counted {count}"
        )

    positive = sum(1 for line in lines if POSITIVE_ROW.match(line))
    for line in lines:
        split = SPLIT_ROW.match(line)
        if split and int(split.group(1)) != positive:
            print(
                f"warning: header says 'Positive / Negative | {split.group(1)} / {split.group(2)}' but "
                f"{positive} Positive cases were found; using the counted {positive}"
            )
            break

    return {
        "story_id": story_id,
        "story_title": header.get("User Story Title", ""),
        "project": header.get("Project", ""),
        "language": header.get("Language", ""),
        "count": count,
        "positive": positive,
    }


def parse_story(path, count, positive):
    """Story metadata for a sheet built without a suite: counts come from the caller."""
    lines = path.read_text(encoding="utf-8").splitlines()
    header = read_header_table(lines)

    story_id, title = "", ""
    for line in lines:
        heading = STORY_HEADING.match(line)
        if heading:
            story_id, title = heading.group(1), heading.group(2)
            break
    story_id = story_id or header.get("ID", "")
    if not story_id.isdigit():
        die(
            f"could not read a numeric story ID from {path} — expected a '# US-<id> — <title>' "
            "heading or an '| ID | <id> |' header row"
        )

    return {
        "story_id": story_id,
        "story_title": title or header.get("Title", ""),
        "project": header.get("Project", ""),
        "language": "",
        "count": count,
        "positive": positive,
    }


def parse_existing_ids(path):
    """task name -> recorded Azure DevOps ID, for every task already in the target file."""
    if not path.exists():
        return {}
    ids, current = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        heading = TASK_HEADING.match(line)
        if heading:
            current = heading.group(1).replace("\\|", "|")
            continue
        if current and line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 2 and cells[0] == "Azure DevOps ID" and cells[1]:
                ids[current] = cells[1]
    return ids


def estimates(count, positive, factor, lang, platform):
    """key -> unrounded hours. Intermediates stay exact; only the recorded figure is rounded up.

    Execution and Retesting are priced off the whole suite; Responsive and Browsers
    compatibility off the Positive cases only.
    """
    base = Decimal(count) * factor
    positive_base = Decimal(positive) * factor
    execution = base * lang * platform
    return {
        "execution": execution,
        "retesting": execution * Decimal("0.2"),
        "responsive": positive_base * Decimal("4") * Decimal("0.75") * lang,
        "browsers": positive_base * Decimal("3") * Decimal("0.5") * lang,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("testcases", help="path to the Testcases/*.md suite")
    ap.add_argument("out", help="path to write, e.g. Tasks/<stem>-tasks.md")
    ap.add_argument("--complexity", required=True, choices=sorted(COMPLEXITY))
    ap.add_argument("--languages", type=int, default=2, choices=sorted(LANGUAGES))
    ap.add_argument(
        "--platforms", type=int, choices=sorted(PLATFORMS),
        help="mobile stories only: 2 = Android and iPhone (x1.5). Defaults to 2 when --scope mobile.",
    )
    ap.add_argument(
        "--estimated-cases", type=int,
        help="no suite yet: projected total case count. The first argument is then a "
             "UserStories/*.md file and every count on the sheet is labelled estimated.",
    )
    ap.add_argument(
        "--estimated-positive", type=int,
        help="projected Positive case count, required with --estimated-cases whenever "
             "Responsive testing or Browsers compatibility is in the task set.",
    )
    ap.add_argument(
        "--estimate-basis", default="",
        help="one line on how the projected count was derived, recorded in the sheet.",
    )
    ap.add_argument(
        "--assignee", required=True,
        help="who the tasks go to. Required: the skill asks the user every run, so a "
             "sheet can never be written against a silently defaulted owner.",
    )
    ap.add_argument("--scope", default="portal", choices=sorted(SCOPE_TASKS))
    ap.add_argument("--skip", default="", help="comma-separated task keys to drop, e.g. browsers")
    ap.add_argument("--generated", help="YYYY-MM-DD stamp (defaults to today)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    ap.add_argument("--force", action="store_true", help="allow dropping a task that has a synced ID")
    args = ap.parse_args()

    suite_path, out_path = Path(args.testcases), Path(args.out)
    if not suite_path.is_file():
        die(f"source file not found: {suite_path}")

    has_cases = any(
        CASE_HEADING.match(line)
        for line in suite_path.read_text(encoding="utf-8").splitlines()
    )
    estimated = args.estimated_cases is not None
    if has_cases and estimated:
        die(
            f"{suite_path} is a real test case suite — drop --estimated-cases and let the "
            "counted cases drive the estimate; a measured count always beats a projected one"
        )
    if not has_cases and not estimated:
        die(
            f"no test cases found in {suite_path} — expected '## TC-<story>-NNN — <title>' "
            "headings. If the story has no suite yet, pass the UserStories/*.md file with "
            "--estimated-cases N (and --estimated-positive Np) instead"
        )
    if estimated:
        if args.estimated_cases < 1:
            die("--estimated-cases must be at least 1")
        positive_estimate = args.estimated_positive
        if positive_estimate is not None and not 0 <= positive_estimate <= args.estimated_cases:
            die(
                f"--estimated-positive {positive_estimate} must be between 0 and "
                f"--estimated-cases {args.estimated_cases}"
            )

    if args.scope == "mobile":
        platform_count = 2 if args.platforms is None else args.platforms
    else:
        if args.platforms not in (None, 1):
            die("--platforms applies to --scope mobile only; a web story has no platform multiplier")
        platform_count = 1

    if estimated:
        suite = parse_story(suite_path, args.estimated_cases, positive_estimate or 0)
    else:
        suite = parse_suite(suite_path)
    factor = COMPLEXITY[args.complexity]
    lang = LANGUAGES[args.languages]
    platform = PLATFORMS[platform_count]

    keys = list(SCOPE_TASKS[args.scope])
    skipped = [k.strip() for k in args.skip.split(",") if k.strip()]
    for key in skipped:
        if key not in TASKS:
            die(f"--skip: unknown task key '{key}' (valid: {', '.join(TASKS)})")
    keys = [k for k in keys if k not in skipped]
    if not keys:
        die("every task was skipped — nothing to write")
    if "execution" in skipped and "retesting" in keys:
        die("--skip execution leaves Retesting with no execution estimate to derive from")

    if estimated and positive_estimate is None and ("responsive" in keys or "browsers" in keys):
        die(
            "Responsive testing and Browsers compatibility are priced from the Positive cases "
            "only — pass --estimated-positive Np, or drop those two tasks with "
            "--skip responsive,browsers"
        )
    if not suite["positive"] and ("responsive" in keys or "browsers" in keys):
        die(
            f"{suite_path} has no Positive test cases, which Responsive testing and Browsers "
            "compatibility are priced from — regenerate the suite or drop those two tasks"
        )

    values = estimates(suite["count"], suite["positive"], factor, lang, platform)
    lang_label = {1: "single language", 2: "2 languages", 3: "3 languages"}[args.languages]
    platform_label = {1: "single platform", 2: "2 platforms, Android and iPhone"}[platform_count]

    n, p, f = suite["count"], suite["positive"], factor
    est = "estimated " if estimated else ""
    platform_part = f" × {platform} ({platform_label})" if platform_count > 1 else ""
    formulas = {
        "execution": f"{n} {est}test cases × {f} h ({args.complexity}) × {lang} ({lang_label}){platform_part}",
        "retesting": f"Test execution estimate {raw(values['execution'])} h × 0.2",
        "responsive": f"{p} {est}positive test cases × {f} h ({args.complexity}) × 4 × 0.75 × {lang} ({lang_label})",
        "browsers": f"{p} {est}positive test cases × {f} h ({args.complexity}) × 3 × 0.5 × {lang} ({lang_label})",
    }
    calcs = {
        key: f"{formulas[key]} = {raw(values[key])} h, rounded up to {hours(values[key])} h"
        for key in TASKS
    }

    existing = parse_existing_ids(out_path)
    dropped_synced = [
        name for key, (name, _) in TASKS.items()
        if key not in keys and existing.get(name)
    ]
    if dropped_synced and not args.force:
        die(
            "these tasks already carry an Azure DevOps ID but are not in the requested task set: "
            + "; ".join(f"{n} (#{existing[n]})" for n in dropped_synced)
            + " — rerun with --force only after confirming with the user"
        )

    total = sum(hours(values[k]) for k in keys)
    generated = args.generated or datetime.date.today().isoformat()

    if estimated:
        print(f"warning: no test case suite — {n} test cases ({p} Positive) ESTIMATED from {suite_path}")
        print("         re-run this builder after generate-testcases to replace the projection")
    else:
        print(f"{suite['count']} test cases ({suite['positive']} Positive) from {suite_path}")
    print(f"  {SCOPE_LABEL[args.scope]} — complexity {args.complexity} ({factor} h) × {lang} ({lang_label})"
          + (f" × {platform} ({platform_label})" if platform_count > 1 else ""))
    for key in keys:
        name = TASKS[key][0]
        carried = f"  [ADO #{existing[name]} carried forward]" if existing.get(name) else ""
        print(f"  {hours(values[key]):>4} h  {name}  — {calcs[key]}{carried}")
    print(f"  {total:>4} h  TOTAL ({len(keys)} tasks)")
    if args.dry_run:
        print("dry run — nothing written")
        return

    parts = [
        f"# Testing Tasks — US-{suite['story_id']} {suite['story_title']}".rstrip(),
        "",
        "| Field | Value |",
        "|---|---|",
        f"| User Story ID | {suite['story_id']} |",
        f"| User Story Title | {esc(suite['story_title'])} |",
        f"| Project | {esc(suite['project'])} |",
        f"| Test Cases Source | {suite_path.as_posix()}"
        + (" (user story — no test case suite yet) |" if estimated else " |"),
        f"| Test Case Count | {suite['count']}{' (estimated)' if estimated else ''} |",
        f"| Positive Test Cases | {suite['positive']}{' (estimated)' if estimated else ''} |",
        f"| Test Case Language | {esc(suite['language']) if suite['language'] else 'n/a (suite not written yet)'} |",
        f"| Story Type | {SCOPE_LABEL[args.scope]} |",
        f"| Complexity | {args.complexity} ({factor} h per test case) |",
        f"| Portal Languages | {args.languages} (×{lang}) |",
    ]
    if args.scope == "mobile":
        parts.append(f"| Platforms | {platform_count} (×{platform}) |")
    parts += [
        f"| Tasks | {len(keys)} |",
        f"| Total Original Estimate | {total} h |",
        f"| Generated | {generated} |",
    ]
    if estimated:
        parts.append(f"| Case Count Basis | {esc(args.estimate_basis) or 'Estimated from the user story'} |")
    parts.append("")
    if estimated:
        parts += [
            "> **Estimated case count — no test case suite existed when this sheet was written.**",
            "> The hours below are projected from an estimated "
            f"{suite['count']} test cases ({suite['positive']} Positive), not from a counted suite.",
            "> Run `generate-testcases` for this story, then re-run this builder to replace the",
            "> projection with the real counts before the estimates are committed to a sprint.",
            "",
        ]

    for key in keys:
        name, sub_activity = TASKS[key]
        parts += [
            "---",
            "",
            f"## {name}",
            "",
            "| Field | Value |",
            "|---|---|",
            f"| User Story ID | {suite['story_id']} |",
            "| Work Item Type | Task |",
            f"| Task Name | {esc(name)} |",
            f"| Assigned To | {esc(args.assignee)} |",
            "| Activity | Testing |",
            f"| Sub Activity | {sub_activity} |",
            f"| Original Estimate (hours) | {hours(values[key])} |",
            f"| Calculation | {esc(calcs[key])} |",
            "| State | New |",
            f"| Azure DevOps ID | {existing.get(name, '')} |",
            "",
        ]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(parts).rstrip() + "\n", encoding="utf-8")
    print(f"Wrote {out_path}")
    for name, ado_id in existing.items():
        if name in [TASKS[k][0] for k in keys]:
            print(f"  carried forward Azure DevOps ID {ado_id} for {name}")


if __name__ == "__main__":
    main()
