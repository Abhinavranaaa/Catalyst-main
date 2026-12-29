from django.db import models
from django.contrib.auth.models import AbstractUser
from django.contrib.postgres.fields import ArrayField
from django.db.models import Count, OuterRef
from catalyst.crypto import EncryptedJSONField, EncryptedTextField, hmac_lookup

# Create your models here.

class UserProfileManager(models.Manager):
    def get_queryset(self):
        return UserProfileQuerySet(self.model, using=self._db)

    def with_computed_fields(self):
        return self.get_queryset().with_computed_fields()
    
class User(AbstractUser):
    name = EncryptedTextField()
    email = models.EmailField(max_length=255, unique=True)
    password = models.CharField(max_length=255)
    auth_provider = models.CharField(max_length=255,default="PLATFORM")
    username = None
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

class UserProfileQuerySet(models.QuerySet):
    def with_computed_fields(self):
        from roadmap.models import Roadmap
        from practice.models import Answer

        roadmap_count = models.Subquery(
            Roadmap.objects
            .filter(user=OuterRef('user'))
            .order_by()
            .values('user')
            .annotate(rcount=Count('id'))
            .values('rcount')[:1]
        )
        question_solved_count = models.Subquery(
            Answer.objects
            .filter(user=OuterRef('user'), is_correct=True)
            .order_by()
            .values('user')
            .annotate(qcount=Count('id'))
            .values('qcount')[:1]
        )
        return self.annotate(
            total_roadmaps_generated=roadmap_count,
            total_questions_solved=question_solved_count,
        )


class UserProfile( models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE,related_name='profile', primary_key=True)
    learning_streak = models.IntegerField(blank=True, null=True)
    bio = EncryptedTextField(blank=True, null=True)
    phone = EncryptedTextField(blank=True, null=True)
    profile_image = models.ImageField(
        upload_to='profile_images/',
        default='profile_images/default.jpg',
        blank=True,
        null=True
    )
    strong_topics = EncryptedJSONField(default=list, blank=True)
    weak_topics = EncryptedJSONField(default=list, blank=True)
    average_accuracy = models.FloatField(blank=True, null=True)
    avg_difficulty = models.FloatField(blank=True, null=True)
    average_time_per_question = models.FloatField(blank=True, null=True)
    taste_keywords_list = EncryptedJSONField(default=list, blank=True)
    primary_goal_onboarding = models.CharField(
        max_length=26,
        default="other",
        choices=[
            ("school exams", "School Exams"),
            ("competitive exams", "Competitive Exams"),
            ("university semester exams", "University Semester Exams"),
            ("professional certification", "Professional Certification"),
            ("general knowledge", "General Knowledge"),

        ]
    )
    daily_target_time = models.IntegerField(blank=True, null=True)
    embedding_list = EncryptedJSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    modified_at = models.DateTimeField(auto_now=True, blank=True, null=True)
    objects = UserProfileManager()
    
class UserStats(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    total_attempted = models.IntegerField(default=0)
    total_time_spent_seconds = models.IntegerField(default=0)
    easy_correct = models.IntegerField(default=0)
    medium_correct = models.IntegerField(default=0)
    hard_correct = models.IntegerField(default=0)
    current_streak = models.IntegerField(default=0)
    max_streak = models.IntegerField(default=0)
    last_activity_date = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    

class UserDailyActivity(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    date = models.DateField()

    total_attempted = models.IntegerField(default=0)
    total_correct = models.IntegerField(default=0)
    time_spent_seconds = models.IntegerField(default=0)

    class Meta:
        unique_together = ("user", "date")
        indexes = [
            models.Index(fields=["user", "date"]),
        ]

class Subscriber(models.Model):
    email = EncryptedTextField()
    email_hash = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        self.email_hash = hmac_lookup(self.email)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email