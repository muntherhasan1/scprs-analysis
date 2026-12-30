"""Automated pipeline-failure triage — Wave 4 (self-triaging pipeline).

When an unattended pipeline workflow fails, the `Pipeline triage` GitHub workflow
feeds this module the run context (workflow name, failed step names, run URL) and
posts the result as a GitHub issue. This module is the **triage brain**: a
self-contained hints map that encodes the operational knowledge we've accumulated
— what each failure *means* and what to check — so a failure becomes an actionable
issue, not just a red X. No LLM, no network here; pure `(context) -> issue text`.

The issue is idempotent (a hidden marker per workflow lets the workflow update an
existing open issue instead of spamming) and auto-closes when a later run of the
same workflow succeeds — so the issue list reflects *current* pipeline health.

    python -m src.triage report --workflow "Enrich (Wave 2)" \
        --run-url <url> --steps "Wave-1 checks (gate the publish)"
    # -> {"title": ..., "body": ..., "marker": ...} as JSON
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

# Per-workflow triage hints. `_default` frames the failure; the other keys are
# substrings matched against the failed step name(s) to add specific guidance.
_HINTS: dict[str, dict[str, str]] = {
    "Enrich (Wave 2)": {
        "_default": (
            "The scheduled enrichment run failed. `scprs.db` is only published on "
            "success (upload-on-success), so no partial data was written and the "
            "next cron retries safely."
        ),
        "Enrich one slice": (
            "The headless scraper failed — the FI$Cal SCPRS site may be throttling "
            "or blocking Actions' cloud IPs, or a page changed. A transient failure "
            "self-heals on the next run; a persistent one needs a look at "
            "`src/scprs.py` (the parse quirks) and the run logs."
        ),
        "Wave-1 checks": (
            "An **integrity gate** tripped: `contracts` (a monotonic metric shrank) "
            "or `canary` (live parse-drift vs the golden fixture). The publish was "
            "correctly blocked — this is a real data-quality signal. Inspect the "
            "enriched data / `dw_dq_results` before the next run."
        ),
        "canary target-not-found": (
            "The canary's fixture document is no longer findable on the site (archive "
            "purge or availability change) — the parser is unproven, not indicted, and "
            "the run's enrichment WAS published. Recapture the fixture from an "
            "already-drilled document: `python -m src.canary --capture --document <id>`."
        ),
    },
    "Warehouse refresh (Wave 2c)": {
        "_default": (
            "The scheduled warehouse rebuild / serve refresh failed. It only READS "
            "the published `scprs.db` snapshot, so no enrichment progress is at "
            "risk — the Spaces just keep serving the previous serve-DB snapshot "
            "until the next successful refresh."
        ),
        "Rebuild warehouse": (
            "The warehouse build failed its error-tier DQ gate (check "
            "`dw_dq_results`) or the job's `timeout-minutes` killed it mid-build — "
            "compare the build-timings trend in recent step summaries (the silver "
            "layer dominates and grows with enrichment volume)."
        ),
        "Publish serve DB": (
            "The serve-DB publish failed — check the `HF_WAREHOUSE_TOKEN` scope and "
            "the serve dataset."
        ),
        "Verify go-live": (
            "The Space isn't verifiably serving the new build. Exit codes are "
            "evidence-graded: a **verified mismatch** (rc=1) triggers auto-rollback "
            "to the last-good serve revision; an **inconclusive** check (rc=2 — boot "
            "timeout / unreachable) fails without touching the publish. Check the "
            "step log for which case this was, then the Space's runtime stage."
        ),
        "restart-token problem": (
            "The MCP Space restart never happened — almost always a missing/rotated/"
            "mis-scoped `HF_DEPLOY_TOKEN`. The data IS published and nothing was "
            "rolled back; fix the token (write scope on the Space repo) or reboot the "
            "Space manually to serve the new snapshot."
        ),
    },
    "Summary refresh": {
        "_default": (
            "The scheduled summary refresh failed. Each unit is gated before it is "
            "written, and units that refreshed cleanly WERE published — only the "
            "failed ones are stale, and they are first in line next run."
        ),
        "Refresh summaries": (
            "The refresh crashed before reporting a result — usually the headless "
            "scraper (the FI$Cal SCPRS site throttling Actions' cloud IPs, or a page "
            "change; see `src/scprs.py`). Nothing was published."
        ),
        "Fail on refused": (
            "A unit was **refused by its gate** (export hit the 65k row cap, the site "
            "returned no rows, or the re-scrape would shrink the unit past tolerance) "
            "or its scrape errored — the step summary names the unit and reason. A "
            "transient error self-heals next run; a repeated refusal on one unit "
            "needs a look (e.g. `python -m src.recon --bu <BU> --month <YYYY-MM>`)."
        ),
    },
    "CMAS refresh (Wave 2)": {
        "_default": (
            "The CMAS refresh failed. `cmas.db` is only published on success, so "
            "nothing overwrote the good copy."
        ),
        "Extract CMAS": (
            "The CMAS Power BI extract failed — the US-Gov Power BI endpoint may be "
            "blocking Actions' cloud IPs, or the embed / model schema changed. See "
            "`docs/CMAS.md` and re-run the recon (token → modelsAndExploration → "
            "QES query)."
        ),
        "Sanity-check": (
            "The extract returned 0 rows — the source or the query shape changed; "
            "nothing was published (upload-on-success held)."
        ),
    },
    "eProcure registry refresh": {
        "_default": (
            "The eProcure registry refresh failed. `eprocure.db` is only published "
            "on success, so nothing overwrote the good copy."
        ),
        "Extract registry": (
            "The headless registry search/download failed — the FI$Cal PeopleSoft "
            "site may be throttling Actions' cloud IPs, a control id changed, or "
            "the extractor's completeness check tripped (export short of the "
            "site's own banner total). See `docs/EPROCURE.md` for the recon map."
        ),
        "Sanity-check": (
            "The shrink gate tripped — the extract holds <90% of the previously "
            "published rows, e.g. a cert-type checkbox silently stopped "
            "committing so the search covered a subset; nothing was published "
            "(upload-on-success held)."
        ),
        "Extract events": (
            "The CSCR event search on caleprocure.ca.gov failed. Look for `overlay "
            "reset` lines in the step log: the relay sometimes answers with the "
            "default Posted page, and each slice resumes in a new session up to 12 "
            "times. A slice that ran out of resets or budget means resets were "
            "unusually frequent that run; a `search never rendered` error means "
            "the site itself was down or slow. This does not block the registry: "
            "slices that did not refresh, or shrank below their floor against the "
            "published copy, are replaced by that copy, the run publishes, and the "
            "last step fails it."
        ),
        "Carry forward": (
            "Event slices did not refresh and could not be carried forward — the "
            "published `eprocure.db` could not be fetched, or a published slice's "
            "rows disagreed with its own `events_meta` count (the step's error says "
            "which). Nothing was published (fail-closed; the published copy keeps "
            "them). For a fetch failure check `HF_SCPRS_TOKEN` and the operational "
            "dataset, then dispatch the workflow again."
        ),
        "Fail the run if event slices": (
            "The registry and every refreshed event slice WERE published; the slices "
            "named in this step's error are last run's copy (the carry step's "
            "summary shows their age). The Extract events step log says why: "
            "`overlay reset` lines for each lost session, then what ended the "
            "slice. The next weekly run retries, or dispatch the workflow to "
            "retry sooner."
        ),
    },
    "eProcure solicitations refresh": {
        "_default": (
            "The daily Posted-solicitations refresh failed. It edits the published "
            "`eprocure.db` in place and publishes only on success, so the previous "
            "copy (and the vendor app's Opportunities page) stays as it was — just "
            "staler. The weekly eProcure registry refresh also re-extracts Posted."
        ),
        "Fetch": (
            "No published `eprocure.db` could be fetched (token scope or dataset "
            "var). The job refuses to extract into an empty store — publishing a "
            "Posted-only file would wipe the registry."
        ),
        "Extract": (
            "The headless Posted search failed — FI$Cal may be throttling Actions' "
            "IPs, a control id changed, or the slice came up short of the site's "
            "own banner. See `docs/EPROCURE.md` for the recon map."
        ),
        "Gate": (
            "Either the registry/Historical slices changed (this job must touch only "
            "Posted — a code bug) or Posted shrank below 50% of the previous slice "
            "(likely a broken search). Nothing was published. Or a bid detail read "
            "for a still-open bid disappeared (a code bug in the detail store)."
        ),
        "Read bid detail pages": (
            "Reading open bids' detail pages on caleprocure.ca.gov failed — usually "
            "8 page loads in a row timed out (the site or its firewall refusing Actions' "
            "IPs). Reads banked before the failure were published with the Posted slice; "
            "the next run resumes with never-read bids first. See `docs/EPROCURE.md` → "
            "Bid detail pages."
        ),
        "Fail the run if bid detail": (
            "The Posted slice and the detail reads banked so far WERE published; this "
            "step only surfaces that reading detail pages failed earlier in the run."
        ),
    },
    "MCP image": {
        "_default": (
            "The MCP server container failed to build or boot its smoke test on "
            "main — the **next auto-deploy of the Space will likely break**. Check "
            "the Docker build log first; if the build passed but boot failed, it's "
            "usually a new module-level import of a file not in `deploy.py`'s "
            "`COPIES` or a dep missing from `requirements-mcp.txt`."
        ),
    },
    "CI": {
        "_default": (
            "Main-branch CI failed (lint / bandit / pip-audit / secret scan / "
            "tests). If the merge was green, the likely cause is `pip-audit`: a "
            "newly published CVE fails a scheduled run with no code change — "
            "bump or pin the affected dependency."
        ),
    },
    "Deploy MCP Space": {
        "_default": "The MCP Space code deploy failed.",
        "Deploy MCP Space image": (
            "The upload / settings step failed — check the `HF_DEPLOY_TOKEN` scope "
            "(content + settings write on the Space repo)."
        ),
        "Verify deploy went live": (
            "The Space did not come back RUNNING + healthy on the new commit — "
            "likely BUILD_ERROR / RUNTIME_ERROR. **Most common cause:** a new "
            "module-level import of a file not in `deploy.py`'s `COPIES`, or a dep "
            "missing from `requirements-mcp.txt` (see the 2026-07-21 `config.py` "
            "incident). Verify the shipped boot chain imports cleanly."
        ),
    },
    "Operational backup": {
        "_default": (
            "The weekly cold backup of scprs.db failed — the pipeline is fine, but "
            "the non-rebuildable store is one incident away from being singular "
            "again. Most likely `HF_BACKUP_TOKEN` is missing or lacks write on the "
            "backup dataset (it must NOT have write on the operational dataset). "
            "The next weekly run retries; dispatch manually after fixing the token."
        ),
    },
    "HF storage prune": {
        "_default": (
            "The weekly dataset-history prune failed. Nothing is lost by a refusal: "
            "every check runs BEFORE the squash, and an un-pruned dataset just keeps "
            "growing toward the 1 TB private quota until the next run."
        ),
        "Guard -- a recent successful backup exists": (
            "Refused to squash the operational history: no Operational backup "
            "succeeded in the last 8 days, and after a squash the dated backups are "
            "the only older copies of scprs.db. Fix the backup first."
        ),
        "Guard -- the last warehouse refresh succeeded": (
            "Refused to squash the warehouse history: the last Warehouse refresh did "
            "not succeed, so HEAD may not be a verified-live serve DB (the squashed "
            "commit becomes rollback's last-good copy). Resolve the refresh first."
        ),
        "Prune operational history": (
            "The squash call or its check failed. If the log says files differ after "
            "the squash, the squash HAPPENED and changed HEAD -- compare the dataset "
            "against the latest backup before the next publish."
        ),
        "Prune warehouse history": (
            "The squash call or its check failed. If the log says files differ after "
            "the squash, the squash HAPPENED -- the next Warehouse refresh republishes "
            "the serve DB, so trigger one."
        ),
    },
    "Ground-truth recon": {
        "_default": (
            "The weekly live-site reconciliation failed. Read-only probe — nothing "
            "was written; the next weekly run re-probes a fresh sample."
        ),
        "Probe the live site": (
            "rc>=2 means the probe's own plumbing broke (site unreachable / store "
            "fetch failed) — transient site outages self-heal next week. rc=1 means "
            "a SETTLED month has materially fewer store rows than the live site: "
            "lost or never-loaded data (the per-FY rebuild bug's signature). "
            "Re-dispatch 'Summary build' for that unit with its FULL window, then "
            "re-run this probe targeted (bu/month inputs) to confirm the repair."
        ),
    },
    "Summary build": {
        "_default": (
            "A dataset-expansion summary build failed. Upload-on-success: the "
            "published scprs.db is untouched — re-dispatch the same unit(s) when "
            "the cause is fixed."
        ),
        "Build summaries": (
            "Either the scrape failed (SCPRS throttling Actions IPs, or a page "
            "change — see src/scprs.py quirks) or a unit's **shrink gate** tripped: "
            "`model build` REPLACES a unit's rows, and the dispatched window held "
            "fewer rows than the store already had. Re-dispatch with the unit's "
            "FULL history window (check `model info` for its current first/last)."
        ),
        "Publish scprs.db": (
            "The operational publish failed — check `HF_SCPRS_TOKEN` scope or a "
            "CAS parent-commit conflict with a concurrent writer."
        ),
    },
    "Query review": {
        "_default": (
            "The weekly query-review replay failed. Read-only job — nothing was "
            "published and nothing needs rolling back; the next weekly run retries "
            "the same window."
        ),
        "Fetch serve DB": (
            "The serve-DB download failed — check `HF_WAREHOUSE_TOKEN` and the "
            "serve dataset (same fetch path the Spaces use at boot)."
        ),
        "Replay logged questions": (
            "rc>=2 means the reviewer's own plumbing broke: `GEMINI_API_KEY` "
            "missing/exhausted or `HF_QUERY_LOG_READ_TOKEN` lacking read on the "
            "query-log dataset. rc=1 means REAL user questions error on replay — "
            "a content regression: read the review issue, then strengthen "
            "`nl_query._GUIDE` / `MART_DESCRIPTIONS` and redeploy the Spaces."
        ),
    },
}


# Writers on the `scprs-operational-writer` concurrency group whose runs are
# rare enough (daily/weekly/manual) that losing one matters. GitHub keeps at
# most ONE pending run per group: a newer arrival cancels the older pending
# run before it ever starts, whatever `cancel-in-progress` says. Enrich is left
# out on purpose — it fires several times a day and its next slot covers a
# dropped one; the pipeline monitor watches its success age.
QUEUE_DROP_ALERTS = frozenset(
    {
        "Summary refresh",
        "Summary build",
        "CMAS refresh (Wave 2)",
        "eProcure registry refresh",
        "eProcure solicitations refresh",
    }
)

# A job that ran to within this many seconds of its timeout-minutes was killed
# by it (GitHub stops the job at the limit, plus a little cleanup).
_TIMEOUT_SLACK_S = 120


def workflow_timeout_minutes(workflow_yaml: str) -> int | None:
    """The largest job-level `timeout-minutes` in a workflow file, or None."""
    found = re.findall(r"(?m)^ {4}timeout-minutes:\s*(\d+)\s*$", workflow_yaml)
    return max(map(int, found)) if found else None


def classify_cancel(jobs: list[dict], timeout_minutes: int | None) -> str:
    """Why a `cancelled` run was cancelled, from its jobs (the REST
    `actions/runs/{id}/jobs` objects).

    - `dropped`: no job ever started — the run was cancelled while queued
      (replaced as the group's pending run, or cancelled by hand).
    - `timeout`: a job ran to its `timeout-minutes`.
    - `interrupted`: a job started and was stopped early — a superseded run
      (`cancel-in-progress`) or a manual cancel.

    Job timing, not the run's: a run's `startedAt` equals its `createdAt`
    even when it waited in the writer queue (CMAS run 40331142677 queued 46
    min and ran 1), so run-level age both hid short timeout kills (CMAS's
    20-min limit is under any 30-min rule) and flagged long queue waits."""
    ran = [j for j in jobs if j.get("started_at") and (j.get("steps") or [])]
    if not ran:
        return "dropped"
    if timeout_minutes is None:
        timeout_minutes = 30  # unknown limit: the old rule of thumb
    for j in ran:
        end = j.get("completed_at")
        if not end:
            continue
        secs = (
            datetime.fromisoformat(end.replace("Z", "+00:00"))
            - datetime.fromisoformat(j["started_at"].replace("Z", "+00:00"))
        ).total_seconds()
        if secs >= timeout_minutes * 60 - _TIMEOUT_SLACK_S:
            return "timeout"
    return "interrupted"


# Failure evidence (src/failure_evidence.py) quoted in the issue: bounded, and
# fenced because it carries text from outside sites (titles, page text).
EVIDENCE_LINES = 8
EVIDENCE_LINE_CHARS = 600


def _evidence_section(evidence: list[str], evidence_url: str) -> str:
    lines = [ln.strip() for ln in evidence if ln.strip()][:EVIDENCE_LINES]
    if not lines and not evidence_url:
        return ""
    out = "### What the page showed\n"
    if lines:
        safe = [
            ln.replace("`", "'")[: EVIDENCE_LINE_CHARS - 1]
            + ("…" if len(ln) >= EVIDENCE_LINE_CHARS else "")
            for ln in lines
        ]
        out += "```text\n" + "\n".join(safe) + "\n```\n"
    if evidence_url:
        out += (
            f"Screenshots, page HTML and network state: {evidence_url} "
            "(run artifact, kept 14 days)\n"
        )
    return out + "\n"


def build_report(
    workflow: str,
    failed_steps: list[str],
    run_url: str,
    conclusion: str = "failure",
    *,
    evidence: list[str] | None = None,
    evidence_url: str = "",
) -> dict[str, str]:
    """Build the triage issue (title, body, marker) for a failed workflow run.

    ``evidence`` are the ``failure evidence [...]`` digest lines the failed jobs
    printed and ``evidence_url`` the run's failure-evidence artifact; when
    present they lead the "likely cause" hints, because they say what the page
    actually showed."""
    hints = _HINTS.get(workflow, {})
    steps = [s.strip() for s in failed_steps if s.strip()]

    specific: list[str] = []
    if conclusion == "dropped":
        specific.append(
            "The run **never started: it was cancelled while queued** on the "
            "`scprs-operational-writer` concurrency group. GitHub keeps only ONE pending "
            "run per group, so a newer writer arriving while another runs replaces it "
            "(`cancel-in-progress: false` does not prevent this). Nothing ran, so nothing "
            "was written or lost — but this slot's work did not happen. Re-dispatch the "
            "workflow if the next scheduled run is far off; repeated drops mean the "
            "writers' schedules overlap too much (GitHub fires crons hours late, so "
            "schedule gaps on paper don't hold)."
        )
    elif conclusion == "cancelled":
        # A `timeout-minutes` kill concludes `cancelled`, not `failure` — the
        # signature of a hung or over-budget step (the 2026-07 enrich livelock:
        # 12 straight 90-min kills, silently untriaged). Frame it first.
        specific.append(
            "The run was **cancelled — most likely the job `timeout-minutes` killing a "
            "hung or over-budget step** (a manual cancel looks identical). Publishes "
            "are upload-on-success and atomic, so nothing partial was written — but "
            "what was LOST depends on where the kill landed. Check which publish steps "
            "completed: if the kill hit **before** the operational-store publish, the "
            "run banked **zero progress** and repeated timeouts will recur until the "
            "underlying slowness is fixed; if it hit **after** (e.g. mid warehouse "
            "rebuild / serve refresh, the issue #102 mode), enrichment progress IS "
            "published and only the downstream serve refresh was lost. Either way, "
            "check how far the killed step's log got."
        )
    for step in steps:
        for key, hint in hints.items():
            if key != "_default" and key.lower() in step.lower() and hint not in specific:
                specific.append(hint)
    if not specific and hints.get("_default"):
        specific.append(hints["_default"])
    if not specific:
        specific.append("No triage hint for this workflow — inspect the run logs.")

    verb = {
        "cancelled": "was cancelled (timeout?)",
        "dropped": "was dropped from the writer queue",
    }.get(conclusion, "failed")
    marker = f"<!-- pipeline-failure:{workflow} -->"
    steps_line = ", ".join(f"`{s}`" for s in steps) if steps else "_unknown — see the run_"
    body = (
        f"{marker}\n"
        f"## ⚠️ `{workflow}` {verb}\n\n"
        f"**Run:** {run_url}\n\n"
        f"**Failed step(s):** {steps_line}\n\n"
        + _evidence_section(evidence or [], evidence_url)
        + "### Likely cause & what to check\n"
        + "\n".join(f"- {h}" for h in specific)
        + "\n\n---\n"
        "_Automated triage. This issue **auto-closes** when a later run of this "
        "workflow succeeds._"
    )
    return {"title": f"⚠️ Pipeline failure: {workflow}", "body": body, "marker": marker}


def _cli() -> None:
    ap = argparse.ArgumentParser(description="Build a pipeline-failure triage issue.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rep = sub.add_parser("report", help="Emit the triage issue as JSON")
    rep.add_argument("--workflow", required=True)
    rep.add_argument("--run-url", required=True)
    rep.add_argument("--steps", default="", help="comma-separated failed step names")
    rep.add_argument(
        "--conclusion",
        default="failure",
        help="`failure`, `cancelled` (a timeout kill) or `dropped` (cancelled while queued)",
    )
    rep.add_argument(
        "--evidence-file",
        default=None,
        help="file of `failure evidence [...]` digest lines from the failed jobs' logs",
    )
    rep.add_argument("--evidence-url", default="", help="the run's failure-evidence artifact")
    cls = sub.add_parser(
        "classify-cancel",
        help="Print what to do with a cancelled run: timeout | dropped | skip",
    )
    cls.add_argument("--workflow", required=True)
    cls.add_argument("--workflow-file", required=True, help="the run's workflow YAML path")
    cls.add_argument("--jobs-json", required=True, help="file holding the REST jobs response")
    args = ap.parse_args()
    if args.cmd == "report":
        evidence: list[str] = []
        if args.evidence_file:
            try:
                evidence = Path(args.evidence_file).read_text(encoding="utf-8").splitlines()
            except OSError:
                evidence = []  # evidence is a bonus; never block the issue on it
        report = build_report(
            args.workflow,
            args.steps.split(","),
            args.run_url,
            args.conclusion,
            evidence=evidence,
            evidence_url=args.evidence_url,
        )
        print(json.dumps(report))
    elif args.cmd == "classify-cancel":
        try:
            limit = workflow_timeout_minutes(Path(args.workflow_file).read_text(encoding="utf-8"))
        except OSError:
            limit = None
        jobs = json.loads(Path(args.jobs_json).read_text(encoding="utf-8")).get("jobs", [])
        kind = classify_cancel(jobs, limit)
        if kind == "dropped" and args.workflow not in QUEUE_DROP_ALERTS:
            kind = "skip"
        elif kind == "interrupted":
            kind = "skip"
        print(kind)


if __name__ == "__main__":
    _cli()
