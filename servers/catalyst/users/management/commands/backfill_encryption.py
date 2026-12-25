from django.core.management.base import BaseCommand

from bookmarks.models import Bookmark, FlagSubmission
from enrollments.models import UserCourseProfile
from notifications.models import Notification, WebPushSubscription
from roadmap.models import DailySession, Roadmap, RoadmapJob
from users.models import Subscriber, User, UserProfile

MODELS = [
    (User, ["name"]),
    (UserProfile, ["bio", "phone", "strong_topics", "weak_topics", "taste_keywords_list", "embedding_list"]),
    (Subscriber, ["email", "email_hash"]),
    (Roadmap, ["generated_json"]),
    (RoadmapJob, ["input_data"]),
    (DailySession, ["results_json"]),
    (UserCourseProfile, ["topic_accuracy"]),
    (Notification, ["message", "keyword_used"]),
    (WebPushSubscription, ["endpoint", "endpoint_hash", "p256dh", "auth"]),
    (Bookmark, ["reason_text"]),
    (FlagSubmission, ["description"]),
]


class Command(BaseCommand):
    help = "Re-save rows so existing plain-text fields are encrypted and lookup hashes populated."

    def handle(self, *args, **options):
        for model, fields in MODELS:
            count = 0
            for obj in model.objects.all().iterator(chunk_size=200):
                obj.save(update_fields=fields)
                count += 1
            self.stdout.write(f"{model._meta.label}: {count} row(s) processed")
