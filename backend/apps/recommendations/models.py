"""
Recommendations models for Viaggio (Phase 4).

``RecommendationJob`` (P4-D1) — a user- or session-scoped recommendation run.
``Recommendation`` — one ranked item in a job (BigAutoField, dense transient list).
``UserInteraction`` — data-model §2.8 verbatim (behavioral signal for the engine).
"""

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import AuditModel


class RecommendationJob(AuditModel):
    """
    A recommendation run (P4-D1, v2 §5).

    Scoped to either a user (``user``) or an anonymous session (``session_id``).
    Jobs are transient artifacts — completed/failed jobs are pruned 14 days
    after completion by ``run_job`` (P4-D5).
    """

    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="recommendation_jobs",
        help_text="User the job belongs to (null for session-scoped jobs)",
    )
    session_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Session identifier for non-user-scoped jobs",
    )
    lat = models.FloatField(help_text="Anchor latitude (WGS84)")
    lng = models.FloatField(help_text="Anchor longitude (WGS84)")
    radius_m = models.IntegerField(help_text="Search radius in meters")
    provider = models.CharField(
        max_length=50,
        default="rule_based",
        help_text="LLM provider that produced the ranking (VIAGGIO_LLM_PROVIDER)",
    )
    top_n = models.IntegerField(default=10, help_text="Maximum number of recommendations requested")
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        help_text="Job lifecycle: pending -> processing -> completed | failed",
    )
    started_at = models.DateTimeField(null=True, blank=True, help_text="When processing started")
    completed_at = models.DateTimeField(null=True, blank=True, help_text="When the job finished")
    error = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Truncated error message when status=failed",
    )

    class Meta:
        db_table = "recommendations_job"
        indexes = [
            models.Index(fields=["status", "created_at"], name="idx_recojob_status_created"),
        ]

    def __str__(self):
        scope = self.user_id or f"session:{self.session_id or '-'}"
        return f"RecommendationJob({scope}, {self.status})"


class Recommendation(models.Model):
    """
    One ranked item in a ``RecommendationJob`` (P4-D1).

    Uses BigAutoField PK — dense transient ranked list (same documented
    exception as ``ActivityAggregate``).
    """

    id = models.BigAutoField(
        primary_key=True,
        help_text="Dense integer primary key (transient ranked list)",
    )
    job = models.ForeignKey(
        RecommendationJob,
        on_delete=models.CASCADE,
        related_name="items",
        help_text="Recommendation job this item belongs to",
    )
    place = models.ForeignKey(
        "places.Place",
        on_delete=models.CASCADE,
        related_name="recommendations",
        help_text="Place ranked in this job",
    )
    rank = models.PositiveSmallIntegerField(help_text="1-based position in the ranked list")
    score = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Deterministic score on the 0-100 scale",
    )
    reasons = models.JSONField(
        default=list,
        help_text="Human-readable reasons for the score (list of strings)",
    )

    class Meta:
        db_table = "recommendations_recommendation"
        constraints = [
            models.UniqueConstraint(fields=["job", "rank"], name="uniq_reco_item_job_rank"),
        ]

    def __str__(self):
        return f"Recommendation(job={self.job_id}, rank={self.rank}, score={self.score})"


class UserInteraction(models.Model):
    """
    Authenticated user behavior signal (data-model §2.8 verbatim, P4-D1).

    Uses BigAutoField PK (high churn). Only authenticated interactions are
    recorded here — anonymous behavior already lives in ``PlaceView``.
    """

    TYPE_VIEW = "view"
    TYPE_SEARCH_CLICK = "search_click"
    TYPE_SAVE = "save"
    TYPE_UNSAVE = "unsave"
    TYPE_BOOK = "book"
    TYPE_REVIEW = "review"

    TYPE_CHOICES = (
        (TYPE_VIEW, "View"),
        (TYPE_SEARCH_CLICK, "Search Click"),
        (TYPE_SAVE, "Save"),
        (TYPE_UNSAVE, "Unsave"),
        (TYPE_BOOK, "Book"),
        (TYPE_REVIEW, "Review"),
    )

    id = models.BigAutoField(
        primary_key=True,
        help_text="Dense integer primary key (high churn)",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="interactions",
        help_text="User who performed the interaction (not null — anonymous behavior lives in PlaceView)",
    )
    place = models.ForeignKey(
        "places.Place",
        on_delete=models.CASCADE,
        related_name="interactions",
        help_text="Place the interaction refers to",
    )
    interaction_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        help_text="Kind of interaction: view, search_click, save, unsave, book, review",
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Search query, filters used, etc.",
    )
    created_at = models.DateTimeField(default=timezone.now, help_text="When the interaction occurred")

    class Meta:
        db_table = "recommendations_userinteraction"
        indexes = [
            models.Index(fields=["user", "created_at"], name="idx_recoui_user_created"),
        ]

    def __str__(self):
        return f"UserInteraction({self.user_id}, {self.place_id}, {self.interaction_type})"


