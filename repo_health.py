#!/usr/bin/env python3
"""Daily health check for an owner's GitHub Pages sites and scheduled workflows.

For every public, non-archived, non-fork repo of OWNER:
  * each workflow with a `schedule:` trigger must be enabled, its latest
    scheduled/manual run must not have failed, and it must have succeeded
    within its expected interval (derived from the cron) plus a grace period;
  * a repo with GitHub Pages must serve its site with HTTP 200.

Writes a Markdown report to stdout (and $GITHUB_STEP_SUMMARY when set) and
exits 1 when anything is wrong. Standard library only.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
# GitHub often starts scheduled runs hours late (8h observed), so allow slack.
GRACE = timedelta(hours=12)
# Events that count as the scheduled job doing its work.
JOB_EVENTS = {"schedule", "workflow_dispatch"}
# Quoted crons anywhere (block or flow style); unquoted ones as a whole line.
CRON_QUOTED = re.compile(r"""\bcron:\s*(['"])(.+?)\1""")
CRON_PLAIN = re.compile(r"""^\s*-?\s*cron:\s*([^'"#\n{}\[\]]+?)\s*(?:#.*)?$""", re.M)
NAMES = {n: i for i, n in enumerate("SUN MON TUE WED THU FRI SAT".split())}
NAMES |= {n: i + 1 for i, n in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


@dataclass
class Finding:
    repo: str
    item: str
    ok: bool
    detail: str
    pending: bool = False  # new workflow, not due yet: shown, not a failure


def cron_field(spec: str, lo: int, hi: int) -> set[int]:
    """Expand one cron field (`*`, `a`, `a-b`, `a,b`, `*/n`, `a-b/n`) to its values."""
    out: set[int] = set()
    for part in spec.upper().split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        else:
            first, _, last = rng.partition("-")
            a = NAMES.get(first) if first in NAMES else int(first)
            b = (NAMES.get(last) if last in NAMES else int(last)) if last else (hi if step else a)
        out.update(range(a, b + 1, int(step) if step else 1))
    return out


def cron_interval(expr: str) -> timedelta:
    """Longest gap between consecutive firings of a 5-field cron expression."""
    m_s, h_s, dom_s, mon_s, dow_s = expr.split()
    mins, hours = sorted(cron_field(m_s, 0, 59)), sorted(cron_field(h_s, 0, 23))
    doms, mons = cron_field(dom_s, 1, 31), cron_field(mon_s, 1, 12)
    dows = {d % 7 for d in cron_field(dow_s, 0, 7)}
    either = dom_s != "*" and dow_s != "*"  # cron ORs day-of-month and day-of-week
    day0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    prev, gap = None, timedelta(0)
    for i in range(800):  # > 2 years, so yearly schedules show their gap
        d = day0 + timedelta(days=i)
        dom_ok, dow_ok = d.day in doms, (d.isoweekday() % 7) in dows
        if d.month not in mons or not ((dom_ok or dow_ok) if either else (dom_ok and dow_ok)):
            continue
        for h in hours:
            for m in mins:
                t = d.replace(hour=h, minute=m)
                if prev is not None:
                    gap = max(gap, t - prev)
                prev = t
    if prev is None:
        raise ValueError(f"cron never fires: {expr}")
    return gap or timedelta(days=4 * 366)  # fires once in the window (e.g. Feb 29)


def workflow_interval(text: str) -> timedelta | None:
    """Shortest interval across a workflow file's crons, or None if unscheduled."""
    live = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    crons = [m[1] for m in CRON_QUOTED.findall(live)] + CRON_PLAIN.findall(live)
    return min(cron_interval(c.strip()) for c in crons) if crons else None


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def evaluate_workflow(
    repo: str,
    name: str,
    state: str,
    created_at: datetime,
    interval: timedelta,
    runs: list[dict],
    now: datetime,
) -> Finding:
    """Judge one scheduled workflow from its recent runs (newest first)."""
    allowed = interval + GRACE
    if state != "active":
        return Finding(repo, name, False, f"workflow is `{state}`: scheduled runs have stopped")
    done = [r for r in runs if r["event"] in JOB_EVENTS and r["status"] == "completed"]
    # Cancelled/skipped runs say nothing about health; judge the last real outcome.
    judged = [r for r in done if r["conclusion"] not in ("cancelled", "skipped")]
    if judged and judged[0]["conclusion"] != "success":
        r = judged[0]
        return Finding(
            repo,
            name,
            False,
            f"last {r['event']} run {r['conclusion']} at {r['created_at'][:16]}Z: {r['html_url']}",
        )
    ok_runs = [r for r in judged if r["conclusion"] == "success"]
    if ok_runs:
        # run_started_at moves on a re-run; created_at keeps the original time.
        last = parse_time(ok_runs[0].get("run_started_at") or ok_runs[0]["created_at"])
        age = now - last
        if age > allowed:
            return Finding(
                repo,
                name,
                False,
                f"no successful run for {fmt_age(age)} (expected every {fmt_age(interval)})",
            )
        return Finding(repo, name, True, f"ok, last success {fmt_age(age)} ago")
    if now - created_at <= allowed:
        return Finding(
            repo, name, True, "new workflow, first scheduled run not due yet", pending=True
        )
    return Finding(
        repo, name, False, f"no successful run found (expected every {fmt_age(interval)})"
    )


def fmt_age(d: timedelta) -> str:
    hours = d.total_seconds() / 3600
    if hours < 1:
        return f"{int(d.total_seconds() // 60)}m"
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"


class GitHub:
    def __init__(self, token: str | None):
        self.token = token

    def get(self, path: str) -> Any:
        req = urllib.request.Request(API + path if path.startswith("/") else path)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        for attempt in range(4):  # retry blips: timeouts, resets, 5xx
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 3:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 3:
                    raise
            time.sleep(2 ** attempt * 3)

    def repos(self, owner: str) -> list[dict]:
        out, page = [], 1
        while True:
            batch = self.get(f"/users/{owner}/repos?type=owner&per_page=100&page={page}")
            out += batch
            if len(batch) < 100:
                return out
            page += 1


def site_status(url: str, tries: int = 3) -> int | str:
    """HTTP status of a site, retried so a blip does not flap the issue."""
    result: int | str = "not tried"
    for attempt in range(tries):
        if attempt:
            time.sleep(10)
        req = urllib.request.Request(url, headers={"User-Agent": "repo-health"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            result = e.code
        except Exception as e:  # DNS, TLS, timeout: report rather than crash
            result = type(e).__name__
    return result


def cell(text: str) -> str:
    """Make text safe in a Markdown table cell, without pinging @mentions."""
    return text.replace("|", "\\|").replace("@", "@\u200b").replace("\n", " ")


def job_runs(gh: "GitHub", full: str, wf_id: int) -> list[dict]:
    """Recent completed schedule and manual runs, newest first (push runs excluded)."""
    runs: list[dict] = []
    for event in sorted(JOB_EVENTS):
        q = f"/repos/{full}/actions/workflows/{wf_id}/runs?event={event}&status=completed&per_page=10"
        runs += gh.get(q)["workflow_runs"]
    return sorted(runs, key=lambda r: r["created_at"], reverse=True)


def check_repo(gh: GitHub, repo: dict, now: datetime) -> list[Finding]:
    full = repo["full_name"]
    findings: list[Finding] = []
    if repo.get("has_pages"):
        try:
            url = gh.get(f"/repos/{full}/pages")["html_url"]
            code = site_status(url)
            findings.append(Finding(full, "Pages site", code == 200, f"HTTP {code} {url}"))
        except urllib.error.HTTPError as e:
            findings.append(Finding(full, "Pages site", False, f"Pages API error {e.code}"))
    # Bot-opened issues (e.g. a "new source editions" watcher) mean data needs a hand.
    if repo.get("open_issues_count") and full != os.environ.get("GITHUB_REPOSITORY"):
        for issue in gh.get(f"/repos/{full}/issues?state=open&creator=github-actions%5Bbot%5D"):
            labels = {lab["name"] for lab in issue.get("labels", [])}
            if "pull_request" in issue or "repo-health" in labels:
                continue  # PRs, and this monitor's own issue when run locally
            findings.append(Finding(
                full, f"Automated issue #{issue['number']}", False,
                f"{issue['title']} (open since {issue['created_at'][:10]}): {issue['html_url']}",
            ))
    for wf in gh.get(f"/repos/{full}/actions/workflows?per_page=100")["workflows"]:
        if wf["path"].startswith("dynamic/"):
            continue  # GitHub-managed (pages-build-deployment, Dependabot)
        try:
            meta = gh.get(f"/repos/{full}/contents/{wf['path']}")
            text = base64.b64decode(meta["content"]).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            continue  # workflow file deleted but still listed
        interval = workflow_interval(text)
        if interval is None:
            continue
        runs = job_runs(gh, full, wf["id"])
        findings.append(
            evaluate_workflow(
                full,
                wf["name"],
                wf["state"],
                parse_time(wf["created_at"]),
                interval,
                runs,
                now,
            )
        )
    return findings


def report(findings: list[Finding], now: datetime) -> str:
    bad = [f for f in findings if not f.ok]
    head = f"**{len(bad)} problem(s)**" if bad else "**All checks passing**"
    lines = [f"{head} — checked {now:%Y-%m-%d %H:%M} UTC, {len(findings)} checks.", ""]
    if bad:
        lines += ["## Problems", "", "| Repo | Check | Detail |", "|---|---|---|"]
        lines += [f"| {f.repo} | {cell(f.item)} | {cell(f.detail)} |" for f in bad]
        # Stable keys (no ages) so the workflow can tell when the set of problems changes.
        lines += [f"<!-- problem: {f.repo} / {cell(f.item)} -->" for f in bad]
        lines.append("")
    lines += ["## All checks", "", "| | Repo | Check | Detail |", "|---|---|---|---|"]
    for f in sorted(findings, key=lambda f: (f.ok, f.repo, f.item)):
        icon = "❌" if not f.ok else ("⏳" if f.pending else "✅")
        lines.append(f"| {icon} | {f.repo} | {cell(f.item)} | {cell(f.detail)} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    try:
        return run_checks()
    except Exception:  # exit 2, not 1, so a crash is never read as "problems found"
        traceback.print_exc()
        return 2


def run_checks() -> int:
    owner = os.environ.get("OWNER") or sys.argv[1]
    gh = GitHub(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    now = datetime.now(timezone.utc)
    findings: list[Finding] = []
    for repo in gh.repos(owner):
        if repo["archived"] or repo["fork"]:
            continue
        try:
            findings += check_repo(gh, repo, now)
        except urllib.error.HTTPError as e:
            findings.append(Finding(repo["full_name"], "API", False, f"GitHub API error {e.code}"))
        except Exception as e:  # network blip or odd workflow file: report, keep going
            findings.append(Finding(repo["full_name"], "Check error", False, f"{type(e).__name__}: {e}"))
    text = report(findings, now)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write(text)
    # stdout becomes the issue body, which GitHub caps at 65,536 characters.
    sys.stdout.write(text if len(text) < 60000 else text[:60000] + "\n\n…truncated, see the run summary.\n")
    return 1 if any(not f.ok for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
