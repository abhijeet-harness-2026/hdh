#!/usr/bin/env python3
"""Build the HDH Contribution Graph artifact page from the template + data.

This is the one step of the dashboard pipeline that previously existed only
as an ad-hoc command run inline each refresh -- never saved as a script. It
does exactly what that command did: read page.html (the master template,
containing the literal placeholder `const DATA = __DATA_JSON__;`), substitute
the current dashboard_data.json in as a JSON literal, and write the result as
a standalone, self-contained HTML page you can open directly in a browser.

The three files this pipeline is built from, all expected in the same
directory as this script by default:
  - page.html            the template (structure, CSS, and all render JS --
                          this is where you'd change layout, charts, colors,
                          or the "Doc Eng" section logic)
  - dashboard_data.json  the data produced by refresh_data.py (contributors,
                          commits, PR/CR breakdowns, calendar, etc.)
  - refresh_data.py      produces dashboard_data.json from `git log` against
                          origin/main -- run this first if you want fresh data
  - validate_data.py     run against dashboard_data.json before trusting it
                          (self-consistency checks -- see its own docstring)

Usage:
    python3 build_page.py
        (reads ./page.html + ./dashboard_data.json, writes ./page_final.html)

    python3 build_page.py --template page.html --data dashboard_data.json --out page_final.html
        (explicit paths, same defaults)

After building, open page_final.html directly in a browser to see exactly
what the published artifact renders -- no server, no build tools needed,
it's a single self-contained file.
"""
import argparse
import json
import sys
from pathlib import Path

PLACEHOLDER = "__DATA_JSON__"


def build(template_path: Path, data_path: Path, out_path: Path) -> None:
    if not template_path.exists():
        sys.exit(f"error: template not found: {template_path}")
    if not data_path.exists():
        sys.exit(f"error: data file not found: {data_path}")

    tpl = template_path.read_text()
    if PLACEHOLDER not in tpl:
        sys.exit(
            f"error: {PLACEHOLDER!r} not found in {template_path} -- "
            "is this the right template file, or has it already been built?"
        )

    data = json.loads(data_path.read_text())
    out = tpl.replace(PLACEHOLDER, json.dumps(data))

    out_path.write_text(out)
    print(f"wrote {out_path} ({len(out):,} bytes)")
    print(
        f"data: generated_at={data.get('generated_at')} "
        f"total_commits={data.get('total_commits')} "
        f"total_contributors={data.get('total_contributors')}"
    )


def main() -> None:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--template", default=here / "page.html", type=Path)
    p.add_argument("--data", default=here / "dashboard_data.json", type=Path)
    p.add_argument("--out", default=here / "page_final.html", type=Path)
    args = p.parse_args()
    build(args.template, args.data, args.out)


if __name__ == "__main__":
    main()
