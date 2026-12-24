#!/usr/bin/env python3
"""token usage — daily claude code token tracker.

tallies lifetime claude code token usage (via `ccusage`, falling back to
parsing the local ~/.claude logs), updates the stats table in README.md
between the TOKENS markers, and commits + pushes the result.

run daily via cron:
    0 21 * * * cd /path/to/profile-repo && python3 scripts/update_token_stats.py

flags:
    --no-git   update files only, skip commit/push (useful for testing)
"""
import datetime
import glob
import json
import os
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
README = README_PATH = REPO / "README.md"


def usage_from_ccusage():
    """preferred source: the ccusage CLI (dedupes + aggregates properly)."""
    out = subprocess.run(
        ["npx", "-y", "ccusage@latest", "daily", "--json"],
        capture_output=True, text=True, timeout=300,
    )
    if out.returncode != 0:
        raise RuntimeError(f"ccusage failed: {out.stderr[:200]}")
    data = json.loads(out.stdout)
    rows = data.get("daily") or data.get("days") or []
    days = {}
    for d in rows:
        date = d.get("date") or d.get("day")
        tot = d.get("totalTokens")
        if tot is None:
            tot = sum(v for k, v in d.items()
                      if isinstance(v, (int, float)) and k.lower().endswith("tokens"))
        if date:
            days[str(date)[:10]] = days.get(str(date)[:10], 0) + int(tot)
    if not days:
        raise RuntimeError("ccusage returned no rows")
    return days


# transcript stores that ccusage does not read, as (folder, marker) pairs.
# a .jsonl file below the folder counts when its path contains the marker.
#   - cowork (claude desktop) keeps one set of transcripts per session, in
#     local-agent-mode-sessions/<account>/<org>/local_<id>/.claude/projects/.
#     the marker leaves out its audit.jsonl, a second copy of the same requests.
#   - imported-transcripts is a drop folder: any claude code transcript copied
#     into it from somewhere else (another computer, say) is counted.
EXTRA_STORES = (
    ("~/Library/Application Support/Claude/local-agent-mode-sessions",
     os.sep + os.path.join(".claude", "projects")),
    ("~/.claude/imported-transcripts", ""),
)


def tally(files, days, seen):
    """add the token usage in these JSONL transcripts to `days`."""
    for fp in files:
        try:
            fh = open(fp, errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                msg = rec.get("message") or {}
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                mid = msg.get("id") or rec.get("requestId") or rec.get("uuid")
                if mid:
                    if mid in seen:
                        continue
                    seen.add(mid)
                date = str(rec.get("timestamp") or "")[:10] or "unknown"
                tot = sum(int(u.get(k) or 0) for k in (
                    "input_tokens", "output_tokens",
                    "cache_creation_input_tokens", "cache_read_input_tokens"))
                days[date] = days.get(date, 0) + tot


def usage_from_logs():
    """fallback: parse claude code's local JSONL transcripts directly."""
    days, seen = {}, set()
    for base in ("~/.claude/projects", "~/.config/claude/projects"):
        tally(glob.glob(os.path.expanduser(base + "/**/*.jsonl"), recursive=True),
              days, seen)
    if not days:
        raise RuntimeError("no local claude code logs found")
    return days


def usage_from_extra_stores():
    """tokens from the stores in EXTRA_STORES (cowork, imported transcripts).

    walks with os.walk because glob's ** skips the hidden .claude folders
    cowork keeps its transcripts in.
    """
    days, seen = {}, set()
    for store, marker in EXTRA_STORES:
        files = []
        for root, _dirs, names in os.walk(os.path.expanduser(store)):
            if marker not in root:
                continue
            files += [os.path.join(root, n) for n in names if n.endswith(".jsonl")]
        tally(files, days, seen)
    return days


# cloud sessions (claude code on the web) keep no transcripts on this mac.
# each one was asked to report its own usage, and the answers are saved in
# this local ledger. it lives outside the repo because it holds session titles
# and private repo names. the numbers are snapshots: they only change when the
# ledger is refreshed.
CLOUD_LEDGER = "~/.claude/cloud-session-usage.json"


def usage_from_cloud_ledger():
    """tokens from the cloud sessions in CLOUD_LEDGER, by day.

    a session has two counts: the session service's own counter ("platform")
    and a count of the transcript in the session's container. either can be
    short (a replaced container loses old transcript, and the platform counter
    reads low for some sessions), so the larger one is used. it is spread over
    the days in the session's transcript, in proportion to them.
    """
    try:
        with open(os.path.expanduser(CLOUD_LEDGER)) as fh:
            sessions = json.load(fh).get("sessions", {})
    except (OSError, ValueError):
        return {}
    days = {}
    for s in sessions.values():
        p = s.get("platform") or {}
        platform = sum(int(p.get(k) or 0)
                       for k in ("input", "output", "cache_read", "cache_write"))
        by_day = sorted((d, int(v)) for d, v in
                        (s.get("transcript_days") or {}).items() if v)
        transcript = sum(v for _, v in by_day)
        total = max(platform, transcript)
        if not total:
            continue
        if not by_day:
            by_day, transcript = [(s.get("created") or "unknown", 1)], 1
        shares = [total * v // transcript for _, v in by_day]
        shares[-1] += total - sum(shares)
        for (date, _), share in zip(by_day, shares):
            days[date] = days.get(date, 0) + share
    return days


def fmt(n):
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}b"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}m"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def build_block(total, days, today):
    seq = sorted((d, v) for d, v in days.items() if d != "unknown")
    n = len(seq)
    avg = total // max(1, n)
    peak_day, peak_val = max(seq, key=lambda kv: kv[1])
    return f'''| total tokens used | days tracked | daily average | peak day | last updated |
|---|---|---|---|---|
| {total:,} | {n} | {fmt(avg)} | {fmt(peak_val)} ({peak_day}) | {today} |'''


def update_readme(block):
    txt = README.read_text()
    start, end = "<!-- TOKENS:START -->", "<!-- TOKENS:END -->"
    if start not in txt or end not in txt:
        raise RuntimeError("TOKENS markers not found in README.md")
    head, rest = txt.split(start, 1)
    _, tail = rest.split(end, 1)
    README.write_text(f"{head}{start}\n{block}\n{end}{tail}")


def git_sync(total, today):
    subprocess.run(["git", "-C", str(REPO), "add", "README.md"], check=True)
    if subprocess.run(["git", "-C", str(REPO), "diff", "--cached", "--quiet"]).returncode == 0:
        print("no changes to commit")
        return
    subprocess.run(["git", "-C", str(REPO), "commit", "-m",
                    f"tokens: {total:,} ({today})"], check=True)
    push = subprocess.run(["git", "-C", str(REPO), "push"], capture_output=True, text=True)
    if push.returncode != 0:
        print(f"warning: push failed:\n{push.stderr}", file=sys.stderr)


def main():
    try:
        days = usage_from_ccusage()
        source = "ccusage"
    except Exception as e:
        print(f"ccusage unavailable ({e}); scanning local logs", file=sys.stderr)
        days = usage_from_logs()
        source = "local logs"
    extra = usage_from_extra_stores()
    cloud = usage_from_cloud_ledger()
    for more in (extra, cloud):
        for date, tokens in more.items():
            days[date] = days.get(date, 0) + tokens
    total = sum(days.values())
    today = datetime.date.today().isoformat()
    update_readme(build_block(total, days, today))
    print(f"{total:,} tokens across {len(days)} days (source: {source}; "
          f"{sum(extra.values()):,} from cowork and imported transcripts, "
          f"{sum(cloud.values()):,} from the cloud session ledger)")
    if "--no-git" not in sys.argv:
        git_sync(total, today)


if __name__ == "__main__":
    main()
