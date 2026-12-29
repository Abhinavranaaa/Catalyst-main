import uuid

from django.db import models


class Plan(models.Model):
    # PAY-08: Razorpay plan ids differ between test and live, and a plan
    # can't be edited after creation — so the same logical plan (same
    # plan_key) gets one row per mode, each carrying its own razorpay_plan_id.
    MODE_CHOICES = [
        ("test", "Test"),
        ("live", "Live"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Stable internal identifier shared across a plan's test/live rows —
    # what PLAN_ENTITLEMENTS and seed_plans key off, independent of
    # razorpay_plan_id or the display name.
    plan_key = models.CharField(max_length=100)
    mode = models.CharField(max_length=10, choices=MODE_CHOICES)
    razorpay_plan_id = models.CharField(max_length=255, unique=True)
    name = models.CharField(max_length=100)
    # Paise, not rupees — Razorpay's API and webhooks are paise-denominated,
    # and a Decimal rupee field risks rounding drift. amount_paise is the
    # only source of truth for what's actually charged (PAY-09 reads this).
    amount_paise = models.PositiveIntegerField()
    currency = models.CharField(max_length=3, default="INR")
    # Razorpay period values: daily/weekly/monthly/yearly.
    period = models.CharField(max_length=20, default="monthly")
    interval = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("plan_key", "mode")

    def __str__(self):
        return f"{self.name} ({self.mode})"


class PlanEntitlement(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="entitlements")
    entitlement_key = models.CharField(max_length=100)

    class Meta:
        unique_together = ("plan", "entitlement_key")

    def __str__(self):
        return f"{self.plan_id}:{self.entitlement_key}"


class Subscription(models.Model):
    STATUS_CHOICES = [
        ("created", "Created"),
        ("active", "Active"),
        ("cancelled", "Cancelled"),
        ("paused", "Paused"),
        ("expired", "Expired"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Plain string, not a hard FK — same pattern as TelemetryEvent. An entitlement
    # check must degrade to "no active subscription" instead of throwing on a
    # broken join, since it runs on essentially every gated request.
    user_id = models.CharField(max_length=255)
    razorpay_subscription_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    # PROTECT — a Plan being retired must never cascade-delete active subscriber
    # records. Retire a plan via is_active=False instead.
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="created")
    current_period_end = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["user_id", "status"]),
        ]

    def __str__(self):
        return f"Subscription({self.user_id}, {self.status})"


class ProcessedWebhookEvent(models.Model):
    # Razorpay's webhook JSON body has no unique event id field of its own —
    # the dedup key is the `x-razorpay-event-id` header, stable across retries.
    event_id = models.CharField(max_length=255, unique=True)
    processed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.event_id
