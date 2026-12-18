"""
Celery tasks for the recommendations app (P4-F4, P4-D4/D5).

``recommendations.run_job`` executes a heavy recommendation job (more than
``SYNC_CANDIDATE_THRESHOLD`` candidates): fetch candidates, run the F2 scorer
through the configured ``LLMProvider`` (P4-D3), persist ranked
``Recommendation`` rows, and mark the job ``completed``/``failed``.

Concurrency safety (P2-F3b ``mark_running`` pattern): only a job still in
``pending`` transitions to ``processing`` — a Celery double-fire finds the job
already claimed and skips, and the unique ``(job_id, rank)`` constraint
(P4-D1) is the last line of defense against duplicate rows.

P4-D5: completed/failed jobs older than 14 days are pruned at task start
(items cascade). No beat entry — pruning piggybacks on runs.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from celery import shared_task
from django.contrib.gis.geos import Point
from django.db import transaction
from django.utils import timezone

from .llm.base import get_llm_provider
from .models import Recommendation, RecommendationJob
from .scoring import fetch_candidates, pulse_cells, score_candidates

logger = logging.getLogger("viaggio.recommendations")

#: P4-D5: jobs are transient artifacts, kept 14 days after completion.
JOB_RETENTION_DAYS = 14
#: ``RecommendationJob.error`` column width (Char(500)).
ERROR_MAX_LEN = 500

TERMINAL_STATUSES = (
    RecommendationJob.STATUS_COMPLETED,
    RecommendationJob.STATUS_FAILED,
)


def prune_old_jobs(now: Optional[datetime] = None) -> int:
    """
    P4-D5: delete ``completed``/``failed`` jobs whose ``completed_at`` is more
    than ``JOB_RETENTION_DAYS`` in the past (items cascade). Returns the number
    of jobs deleted.
    """
    if now is None:
        now = timezone.now()
    cutoff = now - timedelta(days=JOB_RETENTION_DAYS)
    deleted, _ = (
        RecommendationJob.objects.filter(
            status__in=TERMINAL_STATUSES,
            completed_at__lt=cutoff,
        )
        .delete()
    )
    return deleted


def score_and_persist(job: RecommendationJob) -> int:
    """
    Score the job's candidates and persist the ranked items, then mark the job
    ``completed``. Shared by the sync view path and the Celery task; the
    caller owns the surrounding transaction and must have claimed the job
    (status ``processing``). Returns the number of items persisted.
    """
    anchor = Point(job.lng, job.lat, srid=4326)
    now = timezone.now()
    candidates = list(fetch_candidates(anchor, job.radius_m))
    pulse = pulse_cells(anchor, job.radius_m, now=now)
    provider = get_llm_provider()
    scored = provider.rank_and_explain(
        job, candidates, score_candidates(job.user, candidates, pulse.busy, now=now, quiet_cells=pulse.quiet)
    )
    items = [
        Recommendation(job=job, place=sp.place, rank=rank, score=sp.score, reasons=list(sp.reasons))
        for rank, sp in enumerate(scored[: job.top_n], start=1)
    ]
    Recommendation.objects.bulk_create(items)
    RecommendationJob.objects.filter(pk=job.pk).update(
        status=RecommendationJob.STATUS_COMPLETED,
        completed_at=now,
    )
    return len(items)


@shared_task(name="recommendations.run_job")
def run_job(job_id: str) -> dict:
    """
    Execute an asynchronous recommendation job.

    Double-fire safe: the conditional ``pending -> processing`` update is the
    claim; a second fire (or a job already in a terminal state) skips without
    writing items.
    """
    prune_old_jobs()

    job = RecommendationJob.objects.filter(pk=job_id).first()
    if job is None:
        return {"status": "skipped", "reason": "job_not_found"}

    claimed = (
        RecommendationJob.objects.filter(
            pk=job.pk,
            status=RecommendationJob.STATUS_PENDING,
        )
        .update(status=RecommendationJob.STATUS_PROCESSING, started_at=timezone.now())
    )
    if not claimed:
        return {"status": "skipped", "reason": "not_pending"}

    try:
        with transaction.atomic():
            items = score_and_persist(job)
        return {"status": "completed", "items": items}
    except Exception as exc:  # noqa: BLE001 — terminal failed state, never retried
        logger.exception("Recommendation job %s failed", job_id)
        error = str(exc)[:ERROR_MAX_LEN]
        RecommendationJob.objects.filter(pk=job.pk).update(
            status=RecommendationJob.STATUS_FAILED,
            completed_at=timezone.now(),
            error=error,
        )
        return {"status": "failed", "error": error}
