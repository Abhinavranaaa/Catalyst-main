import uuid
from django.db import models
from question.models import Question
from users.models import User
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.search import SearchVectorField
from django.contrib.postgres.indexes import GinIndex
from decimal import Decimal
from catalyst.crypto import EncryptedJSONField

class Roadmap(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, blank=True, null=True)
    title = models.CharField(max_length=255, blank=True, null=True)
    subject = models.CharField(max_length=255, blank=True, null=True)
    topics = ArrayField(models.TextField(), blank=True,null=True) 
    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    progress_percntg = models.DecimalField(
        default=Decimal('0.00'), 
        max_digits=6, 
        decimal_places=2
    )
    modified_at = models.DateTimeField(auto_now=True, blank=True, null=True)
    avg_difficulty = models.CharField(
        max_length=20,
        default="Medium",
        choices=[
            ("medium", "Medium"),
            ("easy", "Easy"),
            ("hard", "Hard"),
        ]
    )
    generated_json = EncryptedJSONField(blank=True, null=True)
    search_vector_en = SearchVectorField(null=True)
    search_vector_smpl = SearchVectorField(null=True)


    class Meta:
        db_table = 'roadmaps'
        verbose_name = "Roadmap"
        verbose_name_plural = "Roadmaps"
        indexes = [
            GinIndex(fields=["search_vector_en"]),
            GinIndex(fields=["search_vector_smpl"]),
        ]

    def __str__(self):
        return self.title


class RoadmapQuestion(models.Model):
    roadmap = models.ForeignKey(Roadmap, on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    status = models.CharField(
        max_length=50,
        default="unanswered",
        choices=[
            ("answered", "Answered"),
            ("unanswered", "Unanswered"),
        ]
    )
    
    class Meta:
        db_table = 'roadmap_question'
        unique_together = (('roadmap', 'question'),) 
        managed = True


class DailySession(models.Model):

    class Status(models.TextChoices):
        GENERATING = "GENERATING", "Generating"
        READY = "READY", "Ready"
        IN_PROGRESS = "IN_PROGRESS", "In Progress"
        COMPLETED = "COMPLETED", "Completed"
        SUPERSEDED = "SUPERSEDED", "Superseded"

    # SESS-01 revision: statuses that count as "this enrollment has an open
    # session slot" — generation claims, pre-generated-but-unreleased rows,
    # and in-progress attempts. Exactly one may exist per enrollment at a
    # time (see one_open_session_per_enrollment below).
    OPEN_STATUSES = (Status.GENERATING, Status.READY, Status.IN_PROGRESS)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    subject = models.CharField(max_length=255)
    date = models.DateField()
    payload_json = models.JSONField()
    session_id = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.READY,
    )
    is_completed = models.BooleanField(default=False)
    generated_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    session_started_at = models.DateTimeField(null=True, blank=True)
    completion_accuracy = models.IntegerField(null=True, blank=True)
    completion_questions = models.IntegerField(null=True, blank=True)
    # DS-010: exact submit-time response payload, so the review screen can re-fetch
    # the same result later without recomputing drifting state (topic classifications etc).
    results_json = EncryptedJSONField(null=True, blank=True)
    # SCHED-01: set at creation to date + 1 day (server time); null for rows created before this field existed.
    # SESS-01: superseded by available_on — no longer read or written; column kept until the SESS-03 drop migration.
    scheduled_for = models.DateField(null=True, blank=True)
    # SESS-01: the India calendar date from which a READY session may be shown; set at creation.
    available_on = models.DateField(null=True, blank=True)
    # SESS-01: the India calendar date the student submitted the session; set at submit.
    session_date = models.DateField(null=True, blank=True)
    # MC-01: nullable during MC-00 backfill window; becomes load-bearing after MC-00.
    enrollment = models.ForeignKey(
        'enrollments.CourseEnrollment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='daily_sessions',
    )

    class Meta:
        db_table = 'daily_sessions'
        constraints = [
            # SESS-01 revision: replaces unique_daily_session_per_subject
            # (user, subject, date) — that constraint blocked a premium
            # student's extra session for the same date. The real invariant
            # is "one open slot per enrollment at a time", regardless of date.
            models.UniqueConstraint(
                fields=['enrollment'],
                condition=models.Q(status__in=['GENERATING', 'READY', 'IN_PROGRESS']),
                name='one_open_session_per_enrollment',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'date']),
            models.Index(fields=['enrollment', 'status', 'available_on']),
            models.Index(fields=['enrollment', 'session_date']),
        ]


class RoadmapJob(models.Model):

    class Status(models.TextChoices):
        QUEUED = "queued"
        PROCESSING = "processing"
        COMPLETED = "completed"
        FAILED = "failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    input_data = EncryptedJSONField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.QUEUED
    )
    error_message = models.TextField(null=True, blank=True)
    roadmap = models.ForeignKey(Roadmap, on_delete=models.CASCADE,null=True,blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "status","created_at"])
        ]
