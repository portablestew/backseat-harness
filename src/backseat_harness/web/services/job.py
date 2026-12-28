"""Jobs table service: one row per valid job for the workspace page.

A thin read over :func:`jobs.load_jobs` and :func:`jobrun.run_status`. It only
reads: a page load never reconciles a stale claim, kills an orphan or writes
under ``.backseat/`` (that is the next run's business, jobrun.py). An invalid job
is not listed; ``load_jobs`` warns about it, as it does on every daemon check-in.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from backseat_harness import jobrun, jobs


@dataclass(frozen=True)
class JobInfo:
    """One Jobs row. ``last_run`` and ``logs_path`` are None where the cell shows a dash."""

    slug: str
    #: ``ok (exit 0)``, ``failed (exit N)``, ``failed (no exit status)``, ``timed out``,
    #: ``orphaned``, ``running`` or ``never run``; None for a job with no script.
    last_run: str | None = None
    last_run_at: float | None = None
    #: The job's run directory relative to the workspace, quoted and with a trailing
    #: slash, as the file route serves it; None until the directory exists.
    logs_path: str | None = None


def list_jobs(ws_path: Path, now: float | None = None) -> list[JobInfo]:
    """The workspace's valid jobs by slug. A job with no script has no runs to show."""
    now = time.time() if now is None else now
    rows: list[JobInfo] = []
    for slug, job in sorted(jobs.load_jobs(ws_path).items()):
        if job.script is None:
            rows.append(JobInfo(slug))
            continue
        try:
            status = jobrun.run_status(ws_path, slug, now)
            has_runs = jobrun.runs_dir(ws_path, slug).is_dir()
        except OSError:
            # One unreadable job directory must not cost the page its other sections.
            rows.append(JobInfo(slug, last_run="unreadable"))
            continue
        logs = f".backseat/{jobrun.RUNS_DIR_NAME}/{quote(slug)}/" if has_runs else None
        rows.append(JobInfo(slug, status.label, status.started_at, logs))
    return rows
