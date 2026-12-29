#!/usr/bin/env python3
"""
HDH contribution-dashboard refresh (incremental by default).

Run with cwd = the root of the harness-developer-hub git working copy
(the repo must already be `git pull`-ed to whatever HEAD you want reflected).
Writes a single JSON file (default: dashboard_data.json, in cwd) containing
everything the published dashboard artifact needs, and a small state file
(default: .hdh-dashboard/state.json) used to make the *next* run incremental.

Pipeline (unchanged from the original full-recompute version):
  - contributors are deduplicated by commit email, canonical display name =
    the most-frequent author string seen for that email
  - contributors are then scoped to Harness identities only: kept iff at
    least one email they've ever committed under is on a harness.io
    (sub)domain -- this excludes GitBook staff, external contractors, and
    the github-actions bot
  - each non-merge commit is classified PR / CR / Other by how it actually
    got merged, not a text guess:
      * GitBook's own sync prefix (checked FIRST, since it's unambiguous)
        -> CR ("GitBook: Export content from ...", "GITBOOK-123:", or
        "GITBOOK-SITE:")
      * a trailing squash-merge tag "(#123)" on the subject -> PR
      * otherwise, if the commit is structurally inside a real two-parent
        "Merge pull request #N ..." branch's history (git's two-dot
        ancestry, p1..p2) -> PR, credited to the actual branch-tip author
        rather than whoever clicked merge
      * anything left -> Other (bot maintenance, ad-hoc direct pushes)

INCREMENTAL MODE (default):
  On a normal run, this script does NOT re-walk the whole repo history. It
  reads the state file written by the previous run (last processed HEAD sha
  + a cumulative email->display-name count table + a cumulative per-author
  weekly commit table for every contributor, not just the dashboard's top
  8), computes only the commits newly reachable since that sha
  (`git log <last_sha>..HEAD`), classifies just those, and merges the delta
  into the previous dashboard_data.json's aggregates (contributors,
  calendar, weekly_activity, pr_cr_summary, pr_cr_leaderboard,
  pr_cr_recent). This is what makes repeated refreshes cheap as the repo
  history grows -- cost is proportional to commits-since-last-refresh, not
  total commits.

  Falls back to a full recompute automatically (and re-bootstraps the state
  file) when:
    - no state file / no previous --out file exists yet (first run), or
    - the previous state's last_sha is no longer an ancestor of HEAD
      (history was rewritten -- rebase/force-push), or
    - --full is passed explicitly.

  A full recompute is also worth doing occasionally on purpose (say,
  monthly) as a reconciliation check, since the incremental path trusts the
  previous dashboard_data.json's aggregates rather than re-deriving them.

Usage:
    python3 refresh_data.py [--out dashboard_data.json] [--state STATE_PATH]
                             [--today YYYY-MM-DD] [--full]
"""
import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

# Bumped whenever the output/state shape changes in a way that a plain
# incremental merge can't backfill correctly -- main() forces one full
# recompute when a loaded state's schema_version is behind this, then stamps
# the new state/output with the current version so later runs stay incremental.
#   1 -> implicit (no field): the original shape.
#   2 -> adds contributor_calendar_all/contributor_calendar (per-contributor
#        daily calendars, not just the top-8 cutoff) and other_add/other_del
#        per author (so pr_add+cr_add+other_add reconciles with the
#        Contributors panel's total additions -- previously "Other" commits'
#        line changes were silently dropped from the PR/CR leaderboard).
#   3 -> adds contributor_monthly_all/contributor_monthly (per-contributor,
#        per-month {commits, additions, deletions} -- powers the "Doc Eng -
#        Monthly Contributors by lines changed" panel, which needs a
#        month-by-month lines-changed breakdown that weekly/calendar data
#        can't provide).
CURRENT_SCHEMA = 3

GITBOOK_RE = re.compile(r"^(GitBook: Export content from|GITBOOK-\d+:|GITBOOK-SITE:)")
SQUASH_RE = re.compile(r"^(.*?)\s*(?:\[HC#(\d+)(?:\s*\|\s*GH#(\d+))?\]\s*)?\(#(\d+)\)\s*$")
MERGE_BRANCH_RE = re.compile(r"^Merge pull request #(\d+) from \S+/(\S+)")
STAT_RE = re.compile(
    r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?"
)
SEP = "\x1f"


def sh(args, cwd=None):
    return subprocess.run(
        args, cwd=cwd, check=True, capture_output=True, text=True, errors="replace"
    ).stdout


def is_ancestor(sha, of):
    r = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, of],
        capture_output=True, text=True,
    )
    return r.returncode == 0


def rev_parse(rev):
    return sh(["git", "rev-parse", rev]).strip()


def resolve_main_ref(preferred=None):
    """Resolve the ref the dashboard should reflect, independent of
    whatever branch happens to be checked out locally. The user may well
    be mid-way through unrelated work on a feature branch when a refresh
    is requested -- the dashboard must always describe `main`, never
    implicit HEAD. Prefers origin/main (freshest, doesn't require main
    itself to be checked out or fast-forwarded) and falls back to the
    local main branch."""
    for ref in ([preferred] if preferred else []) + ["origin/main", "main"]:
        if ref is None:
            continue
        r = subprocess.run(["git", "rev-parse", "--verify", ref],
                            capture_output=True, text=True)
        if r.returncode == 0:
            return ref
    raise SystemExit("could not resolve a main ref (tried origin/main, main)")


def parse_shortstat(lines):
    additions = deletions = files_changed = 0
    for l in lines:
        m = STAT_RE.search(l)
        if m:
            files_changed = int(m.group(1))
            additions = int(m.group(2) or 0)
            deletions = int(m.group(3) or 0)
    return additions, deletions, files_changed


def get_non_merge_commits(rev):
    """Non-merge commits. `rev` is either a plain ref (full history
    reachable from it, e.g. "origin/main") or a two-dot range
    ("<sha>..origin/main") for only commits newly reachable since sha --
    a graph-ancestry diff, not a date filter, so it correctly includes
    old-authored-but-just-merged commits from a long-lived branch."""
    args = ["git", "log", "--no-merges", "--date=iso-strict", "--shortstat",
            f"--format=@@%H{SEP}%an{SEP}%ae{SEP}%aI{SEP}%s", rev]
    out = sh(args)
    commits = []
    for entry in out.split("@@")[1:]:
        lines = entry.strip("\n").split("\n")
        header = lines[0]
        parts = header.split(SEP, 4)
        if len(parts) != 5:
            continue
        sha, author, email, iso_date, subject = parts
        additions, deletions, files_changed = parse_shortstat(lines[1:])
        dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00")).astimezone(timezone.utc)
        commits.append({
            "sha": sha, "author": author.strip(), "email": email.strip(),
            "date": dt.isoformat(), "day": dt.date().isoformat(),
            "subject": subject, "additions": additions, "deletions": deletions,
            "files_changed": files_changed,
        })
    return commits


def get_merge_events(rev):
    """Real two-parent 'Merge pull request #N from harness/branch' commits.

    `rev` is either a plain ref (full history) or a two-dot range (delta
    mode), same convention as get_non_merge_commits(). Returns a list of
    dicts with the MERGE COMMIT's sha/parents/date/diffstat, but
    author/email credited to the actual branch tip (2nd parent), not
    whoever clicked merge. branch_shas (git log p1..p2) are always resolved
    against full history regardless of rev -- that range is itself bounded
    to exactly the branch's commits, so it's cheap and correct in both
    full and incremental modes.
    """
    args = ["git", "log", "--merges", f"--format=@@%H{SEP}%P{SEP}%aI{SEP}%s", rev]
    out = sh(args)
    events = []
    for entry in out.split("@@")[1:]:
        header = entry.strip("\n").split("\n")[0]
        parts = header.split(SEP, 3)
        if len(parts) != 4:
            continue
        sha, parents_str, iso_date, subject = parts
        m = MERGE_BRANCH_RE.match(subject)
        if not m:
            continue
        parents = parents_str.split()
        if len(parents) != 2:
            continue
        p1, p2 = parents
        pr_num = int(m.group(1))
        branch = m.group(2)

        tip = sh(["git", "log", "-1", f"--format=%an{SEP}%ae{SEP}%aI", p2]).strip()
        tip_author, tip_email, tip_date = tip.split(SEP)

        stat_out = sh(["git", "diff", "--shortstat", p1, p2])
        additions, deletions, _ = parse_shortstat(stat_out.split("\n"))

        branch_shas = sh(["git", "log", "--format=%H", f"{p1}..{p2}"]).split()

        events.append({
            "number": pr_num, "sha": sha, "branch": branch,
            "author": tip_author, "email": tip_email, "date": tip_date,
            "additions": additions, "deletions": deletions,
            "branch_shas": branch_shas,
        })
    return events


def is_harness_domain(email):
    domain = email.rsplit("@", 1)[-1].lower()
    return domain == "harness.io" or domain.endswith(".harness.io")


def week_start(d):
    return d - timedelta(days=d.weekday())


def build_canonicalizer(name_counts, sticky_email_to_name=None):
    """name_counts: {email: {display_name: count}}, cumulative over all
    commits ever seen (full history, or carried in the state file).

    sticky_email_to_name (incremental mode only): {email: name} already
    published for that email in the PREVIOUS dashboard_data.json output.
    Once a name is established for an email, it stays canonical forever --
    never re-derived from a majority vote on this run's name_counts. This
    is what makes incremental merges safe: without it, a run where someone
    starts committing under a different capitalization/spelling of their
    own name (e.g. "Austin Lai" vs "austin.lai") can flip which name wins
    the vote, and because incremental_recompute() only re-canonicalizes
    NEW commits (it never revisits the frozen dict keys already merged
    into prev["contributors"]), the new commits get filed under the newly
    "winning" name as a brand-new sibling contributor instead of folding
    into the existing one -- silently splitting one person into two rows
    with the same email. (Hit in production 2026-10-29.) full_recompute()
    still uses a pure majority vote with no sticky map, which is correct
    there since it re-derives everyone's name from scratch in one
    consistent pass."""
    email_to_name = {e: max(ns.items(), key=lambda kv: kv[1])[0] for e, ns in name_counts.items()}
    if sticky_email_to_name:
        for email, name in sticky_email_to_name.items():
            if email and email in email_to_name:
                email_to_name[email] = name
    known_names = set(email_to_name.values())

    def canonicalize(name, email):
        if email in email_to_name:
            return email_to_name[email]
        if name in known_names:
            return name
        return name

    name_is_harness = defaultdict(bool)
    for email, name in email_to_name.items():
        if is_harness_domain(email):
            name_is_harness[name] = True
    excluded_names = {n for n in known_names if not name_is_harness[n]}

    return canonicalize, excluded_names


def update_name_counts(name_counts, commits):
    for c in commits:
        d = name_counts.setdefault(c["email"], {})
        d[c["author"]] = d.get(c["author"], 0) + 1


def classify_commits(commits, merge_events, canonicalize):
    """PR / CR / Other classification. Works identically whether `commits`
    /`merge_events` are the full history or just a delta slice -- see
    get_merge_events()'s docstring for why branch-membership stays correct
    in delta mode."""
    sha_to_prs = defaultdict(list)
    pr_range_size = defaultdict(int)
    for ev in merge_events:
        pr_range_size[ev["number"]] += len(ev["branch_shas"])
        for sha in ev["branch_shas"]:
            sha_to_prs[sha].append(ev["number"])
    sha_to_pr = {
        sha: min(prs, key=lambda n: pr_range_size[n]) for sha, prs in sha_to_prs.items()
    }

    validated = {"PR": [], "CR": [], "Other": []}
    for c in commits:
        author = canonicalize(c["author"], c["email"])
        base = {
            "sha": c["sha"], "author": author, "email": c["email"], "date": c["date"],
            "day": c["day"], "title": c["subject"],
            "additions": c["additions"], "deletions": c["deletions"],
        }
        if GITBOOK_RE.match(c["subject"]):
            gm = re.match(r"^GITBOOK-(\d+):", c["subject"])
            base["number"] = int(gm.group(1)) if gm else None
            base["title"] = re.sub(
                r"^(GitBook: Export content from|GITBOOK-\d+:|GITBOOK-SITE:)\s*", "", c["subject"]
            )
            validated["CR"].append(base)
            continue

        m = SQUASH_RE.match(c["subject"])
        if m:
            title, hc_num, gh_num, num = m.groups()
            base["title"] = title.strip()
            base["number"] = int(num)
            base["gh_number"] = int(gh_num) if gh_num else None
            validated["PR"].append(base)
            continue

        if c["sha"] in sha_to_pr:
            base["number"] = sha_to_pr[c["sha"]]
            validated["PR"].append(base)
            continue

        validated["Other"].append(base)

    return validated


def events_from_validated(validated_f):
    pr_events = []
    seen_dedupe = set()
    for c in validated_f["PR"]:
        # Dedupe by sha, not by (number, title, day, author). Each source
        # commit already appears at most once in validated_f["PR"] (one row
        # per git-log sha, and sha_to_pr attributes a given sha to exactly
        # one PR number) -- so this is a defensive no-op against literal
        # duplicates, never a real one. Deduping by content instead (as a
        # prior version of this function did) silently dropped distinct
        # commits that happened to share the same title/day/author -- e.g.
        # two same-day commits both titled "chore: release notes" -- which
        # undercounted that PR's additions/deletions and PR count.
        key = c["sha"]
        if key in seen_dedupe:
            continue
        seen_dedupe.add(key)
        pr_events.append({
            "kind": "PR", "number": c.get("number"), "title": c["title"], "author": c["author"],
            "email": c["email"], "date": c["date"], "day": c["day"],
            "additions": c["additions"], "deletions": c["deletions"], "gh_number": c.get("gh_number"),
        })

    cr_events = []
    for c in validated_f["CR"]:
        cr_events.append({
            "kind": "CR", "number": c.get("number"), "title": c["title"], "author": c["author"],
            "email": c["email"], "date": c["date"], "day": c["day"],
            "additions": c["additions"], "deletions": c["deletions"], "gh_number": None,
        })
    return pr_events, cr_events


def load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def full_recompute(today, ref):
    commits = get_non_merge_commits(ref)
    merge_events = get_merge_events(ref)

    name_counts = {}
    update_name_counts(name_counts, commits)
    canonicalize, excluded_names = build_canonicalizer(name_counts)

    validated = classify_commits(commits, merge_events, canonicalize)

    filtered = [c for c in commits if canonicalize(c["author"], c["email"]) not in excluded_names]
    for c in filtered:
        c["author"] = canonicalize(c["author"], c["email"])
    validated_f = {
        k: [c for c in v if c["author"] not in excluded_names] for k, v in validated.items()
    }

    contrib = defaultdict(lambda: {"commits": 0, "additions": 0, "deletions": 0, "email": ""})
    for c in filtered:
        a = contrib[c["author"]]
        a["commits"] += 1
        a["additions"] += c["additions"]
        a["deletions"] += c["deletions"]
        a["email"] = c["email"]

    daily = defaultdict(int)
    for c in filtered:
        daily[c["day"]] += 1

    weekly = defaultdict(lambda: {"commits": 0, "additions": 0, "deletions": 0})
    contributor_weekly_all = defaultdict(lambda: defaultdict(int))
    contributor_calendar_all = defaultdict(lambda: defaultdict(int))
    contributor_monthly_all = defaultdict(lambda: defaultdict(lambda: {"commits": 0, "additions": 0, "deletions": 0}))
    for c in filtered:
        ws = week_start(date.fromisoformat(c["day"])).isoformat()
        w = weekly[ws]
        w["commits"] += 1
        w["additions"] += c["additions"]
        w["deletions"] += c["deletions"]
        contributor_weekly_all[c["author"]][ws] += 1
        contributor_calendar_all[c["author"]][c["day"]] += 1
        mk = c["day"][:7]
        cm = contributor_monthly_all[c["author"]][mk]
        cm["commits"] += 1
        cm["additions"] += c["additions"]
        cm["deletions"] += c["deletions"]

    pr_events, cr_events = events_from_validated(validated_f)
    all_events = pr_events + cr_events
    all_events.sort(key=lambda e: e["date"], reverse=True)

    per_author = defaultdict(lambda: {"pr": 0, "cr": 0, "other": 0, "pr_add": 0, "pr_del": 0,
                                       "cr_add": 0, "cr_del": 0, "other_add": 0, "other_del": 0})
    for e in pr_events:
        a = per_author[e["author"]]
        a["pr"] += 1
        a["pr_add"] += e["additions"]
        a["pr_del"] += e["deletions"]
    for e in cr_events:
        a = per_author[e["author"]]
        a["cr"] += 1
        a["cr_add"] += e["additions"]
        a["cr_del"] += e["deletions"]
    for o in validated_f["Other"]:
        a = per_author[o["author"]]
        a["other"] += 1
        a["other_add"] += o["additions"]
        a["other_del"] += o["deletions"]

    pr_cr_summary = {
        "pr": len(pr_events), "cr": len(cr_events),
        "cr_numbered": sum(1 for c in cr_events if c["number"] is not None),
        "cr_bulk": sum(1 for c in cr_events if c["number"] is None),
        "other": len(validated_f["Other"]),
        "total_commits": len(filtered),
    }

    out = {
        "generated_at": today.isoformat(),
        "repo": "harness-developer-hub",
        "branch": "main",
        "total_commits": len(filtered),
        "total_contributors": len(contrib),
        "date_range": {
            "min": min(c["day"] for c in filtered) if filtered else today.isoformat(),
            "max": max(c["day"] for c in filtered) if filtered else today.isoformat(),
        },
        "calendar": dict(daily),
        "calendar_range": {"start": (today - timedelta(days=370)).isoformat(), "end": today.isoformat()},
        "weekly_activity": [
            {"week": w, **weekly[w]} for w in sorted(weekly.keys())
        ],
        "contributors": sorted(
            [{"name": n, **d} for n, d in contrib.items()], key=lambda d: -d["commits"]
        ),
        "pr_cr_summary": pr_cr_summary,
        "pr_cr_leaderboard": sorted(
            [{"name": n, "total": d["pr"] + d["cr"] + d["other"], **d} for n, d in per_author.items()],
            key=lambda x: -x["total"],
        ),
        "pr_cr_recent": all_events[:80],
        "excluded_count": len(commits) - len(filtered),
        "excluded_identities": sorted(excluded_names),
    }

    # Exposed for every contributor (not just a top-N cutoff) -- the
    # dashboard picks whichever subset it needs (e.g. a spotlighted list)
    # rather than this script baking in a fixed leaderboard cutoff.
    out["contributor_weekly"] = {
        n: [{"week": w, "commits": cnt} for w, cnt in sorted(contributor_weekly_all.get(n, {}).items())]
        for n in contrib.keys()
    }
    out["contributor_calendar"] = {
        n: dict(contributor_calendar_all.get(n, {})) for n in contrib.keys()
    }
    out["contributor_monthly"] = {
        n: [{"month": m, **contributor_monthly_all.get(n, {}).get(m, {"commits": 0, "additions": 0, "deletions": 0})}
            for m in sorted(contributor_monthly_all.get(n, {}).keys())]
        for n in contrib.keys()
    }

    state = {
        "schema_version": CURRENT_SCHEMA,
        "ref": ref,
        "last_sha": rev_parse(ref),
        "name_counts": name_counts,
        "contributor_weekly_all": {n: dict(wk) for n, wk in contributor_weekly_all.items()},
        "contributor_calendar_all": {n: dict(dk) for n, dk in contributor_calendar_all.items()},
        "contributor_monthly_all": {n: {m: dict(d) for m, d in mm.items()} for n, mm in contributor_monthly_all.items()},
    }
    return out, state, len(commits)


def incremental_recompute(prev, state, today, ref):
    last_sha = state["last_sha"]
    new_commits = get_non_merge_commits(f"{last_sha}..{ref}")
    new_merge_events = get_merge_events(f"{last_sha}..{ref}")

    name_counts = state["name_counts"]
    update_name_counts(name_counts, new_commits)
    sticky_email_to_name = {c["email"]: c["name"] for c in prev["contributors"] if c.get("email")}
    canonicalize, excluded_names = build_canonicalizer(name_counts, sticky_email_to_name)

    validated = classify_commits(new_commits, new_merge_events, canonicalize)

    new_filtered = [c for c in new_commits if canonicalize(c["author"], c["email"]) not in excluded_names]
    for c in new_filtered:
        c["author"] = canonicalize(c["author"], c["email"])
    validated_f = {
        k: [c for c in v if c["author"] not in excluded_names] for k, v in validated.items()
    }

    # ---- merge into previous aggregates ----
    contrib = {c["name"]: {"commits": c["commits"], "additions": c["additions"],
                            "deletions": c["deletions"], "email": c["email"]}
               for c in prev["contributors"]}
    for c in new_filtered:
        a = contrib.setdefault(c["author"], {"commits": 0, "additions": 0, "deletions": 0, "email": ""})
        a["commits"] += 1
        a["additions"] += c["additions"]
        a["deletions"] += c["deletions"]
        a["email"] = c["email"]

    calendar = dict(prev["calendar"])
    for c in new_filtered:
        calendar[c["day"]] = calendar.get(c["day"], 0) + 1

    weekly = {w["week"]: {"commits": w["commits"], "additions": w["additions"], "deletions": w["deletions"]}
              for w in prev["weekly_activity"]}
    contributor_weekly_all = {n: dict(wk) for n, wk in state["contributor_weekly_all"].items()}
    contributor_calendar_all = {n: dict(dk) for n, dk in state.get("contributor_calendar_all", {}).items()}
    contributor_monthly_all = {n: {m: dict(d) for m, d in mm.items()} for n, mm in state.get("contributor_monthly_all", {}).items()}
    for c in new_filtered:
        ws = week_start(date.fromisoformat(c["day"])).isoformat()
        w = weekly.setdefault(ws, {"commits": 0, "additions": 0, "deletions": 0})
        w["commits"] += 1
        w["additions"] += c["additions"]
        w["deletions"] += c["deletions"]
        d = contributor_weekly_all.setdefault(c["author"], {})
        d[ws] = d.get(ws, 0) + 1
        d2 = contributor_calendar_all.setdefault(c["author"], {})
        d2[c["day"]] = d2.get(c["day"], 0) + 1
        mk = c["day"][:7]
        mm3 = contributor_monthly_all.setdefault(c["author"], {})
        cm = mm3.setdefault(mk, {"commits": 0, "additions": 0, "deletions": 0})
        cm["commits"] += 1
        cm["additions"] += c["additions"]
        cm["deletions"] += c["deletions"]

    new_pr_events, new_cr_events = events_from_validated(validated_f)
    new_all_events = new_pr_events + new_cr_events

    per_author = {row["name"]: {"pr": row["pr"], "cr": row["cr"], "other": row["other"],
                                 "pr_add": row["pr_add"], "pr_del": row["pr_del"],
                                 "cr_add": row["cr_add"], "cr_del": row["cr_del"],
                                 # .get(...) for backward compatibility with dashboard_data.json
                                 # written before other_add/other_del existed -- this only matters
                                 # on the single migration run (schema_version bump below forces a
                                 # full recompute whenever these are missing, so it's belt-and-braces).
                                 "other_add": row.get("other_add", 0), "other_del": row.get("other_del", 0)}
                  for row in prev["pr_cr_leaderboard"]}

    def author_row(name):
        return per_author.setdefault(name, {"pr": 0, "cr": 0, "other": 0, "pr_add": 0, "pr_del": 0,
                                             "cr_add": 0, "cr_del": 0, "other_add": 0, "other_del": 0})

    for e in new_pr_events:
        a = author_row(e["author"])
        a["pr"] += 1
        a["pr_add"] += e["additions"]
        a["pr_del"] += e["deletions"]
    for e in new_cr_events:
        a = author_row(e["author"])
        a["cr"] += 1
        a["cr_add"] += e["additions"]
        a["cr_del"] += e["deletions"]
    for o in validated_f["Other"]:
        a = author_row(o["author"])
        a["other"] += 1
        a["other_add"] += o["additions"]
        a["other_del"] += o["deletions"]

    def recent_key(e):
        return (e.get("kind"), e.get("number"), e.get("title"), e.get("day"), e.get("author"))

    seen, merged_recent = set(), []
    for e in new_all_events + prev["pr_cr_recent"]:
        k = recent_key(e)
        if k in seen:
            continue
        seen.add(k)
        merged_recent.append(e)
    merged_recent.sort(key=lambda e: e["date"], reverse=True)

    prev_summary = prev["pr_cr_summary"]
    pr_cr_summary = {
        "pr": prev_summary["pr"] + len(new_pr_events),
        "cr": prev_summary["cr"] + len(new_cr_events),
        "cr_numbered": prev_summary["cr_numbered"] + sum(1 for c in new_cr_events if c["number"] is not None),
        "cr_bulk": prev_summary["cr_bulk"] + sum(1 for c in new_cr_events if c["number"] is None),
        "other": prev_summary["other"] + len(validated_f["Other"]),
        "total_commits": prev_summary["total_commits"] + len(new_filtered),
    }

    contributors_sorted = sorted(
        [{"name": n, **d} for n, d in contrib.items()], key=lambda d: -d["commits"]
    )
    max_day = max([c["day"] for c in new_filtered], default=prev["date_range"]["max"])

    out = {
        "generated_at": today.isoformat(),
        "repo": "harness-developer-hub",
        "branch": "main",
        "total_commits": sum(c["commits"] for c in contrib.values()),
        "total_contributors": len(contrib),
        "date_range": {"min": prev["date_range"]["min"], "max": max(prev["date_range"]["max"], max_day)},
        "calendar": calendar,
        "calendar_range": {"start": (today - timedelta(days=370)).isoformat(), "end": today.isoformat()},
        "weekly_activity": [{"week": w, **weekly[w]} for w in sorted(weekly.keys())],
        "contributors": contributors_sorted,
        "pr_cr_summary": pr_cr_summary,
        "pr_cr_leaderboard": sorted(
            [{"name": n, "total": d["pr"] + d["cr"] + d["other"], **d} for n, d in per_author.items()],
            key=lambda x: -x["total"],
        ),
        "pr_cr_recent": merged_recent[:80],
        "excluded_count": prev["excluded_count"] + (len(new_commits) - len(new_filtered)),
        "excluded_identities": sorted(excluded_names),
    }

    out["contributor_weekly"] = {
        n: [{"week": w, "commits": cnt} for w, cnt in sorted(contributor_weekly_all.get(n, {}).items())]
        for n in contrib.keys()
    }
    out["contributor_calendar"] = {
        n: dict(contributor_calendar_all.get(n, {})) for n in contrib.keys()
    }
    out["contributor_monthly"] = {
        n: [{"month": m, **contributor_monthly_all.get(n, {}).get(m, {"commits": 0, "additions": 0, "deletions": 0})}
            for m in sorted(contributor_monthly_all.get(n, {}).keys())]
        for n in contrib.keys()
    }

    new_state = {
        "schema_version": CURRENT_SCHEMA,
        "ref": ref,
        "last_sha": rev_parse(ref),
        "name_counts": name_counts,
        "contributor_weekly_all": contributor_weekly_all,
        "contributor_calendar_all": contributor_calendar_all,
        "contributor_monthly_all": contributor_monthly_all,
    }
    return out, new_state, len(new_commits)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dashboard_data.json")
    ap.add_argument("--state", default=None, help="default: <dir of --out>/state.json")
    ap.add_argument("--today", default=None, help="override 'today' as YYYY-MM-DD (default: real today, UTC)")
    ap.add_argument("--full", action="store_true", help="force a full history recompute + state rebuild")
    ap.add_argument("--ref", default=None, help="ref to treat as 'main' (default: origin/main, falling back to local main) -- NEVER implicit HEAD, so a refresh is correct even while a feature branch is checked out")
    args = ap.parse_args()

    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    state_path = args.state or os.path.join(os.path.dirname(args.out) or ".", "state.json")
    ref = resolve_main_ref(args.ref)

    prev = load_json(args.out)
    state = load_json(state_path)

    mode = "full"
    if (not args.full and prev is not None and state is not None and "last_sha" in state
            and state.get("schema_version", 1) >= CURRENT_SCHEMA
            and "contributor_calendar_all" in state and "contributor_calendar" in prev
            and "contributor_monthly_all" in state and "contributor_monthly" in prev):
        if state.get("ref", ref) == ref and is_ancestor(state["last_sha"], ref):
            mode = "incremental"

    if mode == "incremental":
        out, new_state, n_new = incremental_recompute(prev, state, today, ref)
        print(f"incremental: {n_new} new commit(s) since {state['last_sha'][:10]} (ref={ref})", file=sys.stderr)
    else:
        if args.full:
            reason = "--full requested"
        elif state is None or prev is None:
            reason = "no previous state"
        elif "contributor_calendar_all" not in state or "contributor_calendar" not in prev:
            reason = "schema migration: state/data predates contributor_calendar, one-time re-bootstrap"
        elif "contributor_monthly_all" not in state or "contributor_monthly" not in prev:
            reason = "schema migration: state/data predates contributor_monthly, one-time re-bootstrap"
        elif state.get("schema_version", 1) < CURRENT_SCHEMA:
            reason = f"schema migration: state is v{state.get('schema_version', 1)}, need v{CURRENT_SCHEMA}, one-time re-bootstrap"
        elif state.get("ref", ref) != ref:
            reason = f"ref changed ({state.get('ref')!r} -> {ref!r})"
        else:
            reason = "last_sha not an ancestor of ref (history rewritten?)"
        print(f"full recompute ({reason}, ref={ref})", file=sys.stderr)
        out, new_state, n_new = full_recompute(today, ref)

    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    with open(state_path, "w") as f:
        json.dump(new_state, f)

    print(f"wrote {args.out} (mode={mode})", file=sys.stderr)
    print(f"total_commits={out['total_commits']} total_contributors={out['total_contributors']}", file=sys.stderr)
    print(f"pr_cr_summary={out['pr_cr_summary']}", file=sys.stderr)
    print(f"excluded_count={out['excluded_count']} excluded_identities={out['excluded_identities']}", file=sys.stderr)


if __name__ == "__main__":
    main()
