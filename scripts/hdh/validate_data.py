#!/usr/bin/env python3
"""Permanent self-consistency validator for dashboard_data.json.

Run this after EVERY refresh (incremental or full), right after staging
the new dashboard_data.json back into the cloud workspace and before
rebuilding page_final.html. It is a pure structural check of the JSON
output -- no git calls, no network, runs in under a second -- so there is
no excuse to skip it.

This exists because of a real incident (2026-10-14): the "Contributors"
panel's additions/deletions didn't match the sum shown in "PR vs. CR
activity" for the same person. Root causes were (1) "Other"/direct-push
commits' line changes were tracked as a count but never added into the
per-author pr_add/cr_add totals, and (2) a PR-event dedup keyed on loose
metadata (number+title+day+author) instead of the commit's unique sha,
which silently collapsed distinct commits that happened to share that
metadata. Both are fixed in refresh_data.py, but a future edit to the
aggregation logic (in full_recompute OR incremental_recompute -- they
duplicate this logic and have drifted out of sync before) could
reintroduce an equivalent bug silently. This script is the regression
guard: it re-derives each reconciliation from the stored JSON itself and
fails loudly if anything doesn't add up, rather than relying on a human
to remember to spot-check numbers in two different panels.

Usage:
    python3 validate_data.py dashboard_data.json
Exit code 0 and "ALL CHECKS PASSED" on success; exit 1 and a list of
concrete FAIL lines (one per mismatch, naming the author and the exact
numbers that don't reconcile) otherwise.
"""
import sys, json

def main(path):
    data = json.load(open(path))
    errors = []

    contributors = data.get("contributors", [])
    leaderboard = data.get("pr_cr_leaderboard", [])
    summary = data.get("pr_cr_summary", {})
    board_by_name = {r["name"]: r for r in leaderboard}

    # 1. sum of every contributor's commits == total_commits
    total_from_contributors = sum(c["commits"] for c in contributors)
    if total_from_contributors != data.get("total_commits"):
        errors.append(
            f"sum(contributors.commits)={total_from_contributors} != "
            f"total_commits={data.get('total_commits')}"
        )

    # 2. for every contributor: commit-count reconciliation (pr+cr+other == commits)
    #    and additions/deletions reconciliation (pr_add+cr_add+other_add == additions, etc.)
    for c in contributors:
        name = c["name"]
        row = board_by_name.get(name)
        if row is None:
            errors.append(f"{name}: no pr_cr_leaderboard row (commits={c['commits']})")
            continue
        n_recon = row["pr"] + row["cr"] + row["other"]
        if n_recon != c["commits"]:
            errors.append(
                f"{name}: commits={c['commits']} but pr+cr+other="
                f"{row['pr']}+{row['cr']}+{row['other']}={n_recon}"
            )
        add_recon = row["pr_add"] + row["cr_add"] + row.get("other_add", 0)
        del_recon = row["pr_del"] + row["cr_del"] + row.get("other_del", 0)
        if add_recon != c["additions"] or del_recon != c["deletions"]:
            errors.append(
                f"{name}: contributor add/del=({c['additions']},{c['deletions']}) "
                f"but leaderboard pr+cr+other add/del=({add_recon},{del_recon})"
            )

    # 3. pr_cr_summary totals == sums across the leaderboard
    sum_pr = sum(r["pr"] for r in leaderboard)
    sum_cr = sum(r["cr"] for r in leaderboard)
    sum_other = sum(r["other"] for r in leaderboard)
    if (sum_pr, sum_cr, sum_other) != (summary.get("pr"), summary.get("cr"), summary.get("other")):
        errors.append(
            f"pr_cr_summary pr/cr/other=({summary.get('pr')},{summary.get('cr')},{summary.get('other')}) "
            f"!= leaderboard sums=({sum_pr},{sum_cr},{sum_other})"
        )

    # 4. contributor_monthly (added 2026-11-02, schema v3): for every
    #    contributor that has a monthly breakdown, sum(months.commits/
    #    additions/deletions) == that contributor's all-time commits/
    #    additions/deletions. This is exactly the reconciliation that would
    #    have caught the 2026-10-29 Austin Lai duplicate-identity incident
    #    one layer earlier -- a split identity shows up here as a
    #    contributor whose monthly sum doesn't match their own all-time
    #    total (because some of their commits got filed under a sibling
    #    name's monthly buckets instead).
    contrib_by_name = {c["name"]: c for c in contributors}
    monthly = data.get("contributor_monthly", {})
    for name, months in monthly.items():
        c = contrib_by_name.get(name)
        if c is None:
            errors.append(f"{name}: has contributor_monthly entries but no contributors row")
            continue
        m_commits = sum(m["commits"] for m in months)
        m_add = sum(m["additions"] for m in months)
        m_del = sum(m["deletions"] for m in months)
        if (m_commits, m_add, m_del) != (c["commits"], c["additions"], c["deletions"]):
            errors.append(
                f"{name}: contributor_monthly sums commits/add/del="
                f"({m_commits},{m_add},{m_del}) but contributors row="
                f"({c['commits']},{c['additions']},{c['deletions']})"
            )

    if errors:
        print(f"VALIDATION FAILED ({len(errors)} issue(s)):")
        for e in errors:
            print(f"  - {e}")
        print(
            "\nDo not publish. Investigate refresh_data.py's full_recompute()/"
            "incremental_recompute() -- this is the same shape of bug fixed on "
            "2026-10-14 (Other-commit lines excluded from totals; PR-event dedup "
            "collapsing distinct commits)."
        )
        return 1

    print(f"ALL CHECKS PASSED: {len(contributors)} contributors, "
          f"{len(leaderboard)} leaderboard rows, total_commits={data.get('total_commits')}, "
          f"pr_cr_summary={summary}")
    return 0

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python3 validate_data.py <dashboard_data.json>")
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
