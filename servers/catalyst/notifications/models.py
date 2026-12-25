from django.db import models
from users.models import User
from catalyst.crypto import EncryptedTextField, hmac_lookup

class Notification(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    message = EncryptedTextField()
    delivery_status = models.CharField(
        max_length=20,
        default="pending",
        choices=[
            ("pending", "Pending"),
            ("sent", "Sent"),
            ("failed", "Failed"),
        ]
    )
    created_at = models.DateTimeField(auto_now_add=True)
    read = models.BooleanField(default=False)
    channel = models.CharField(max_length=16, choices=[('push', 'Push'), ('email', 'Email')])
    keyword_used = EncryptedTextField(blank=True, null=True)

class WebPushSubscription(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = EncryptedTextField()
    endpoint_hash = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    p256dh = EncryptedTextField()
    auth = EncryptedTextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        self.endpoint_hash = hmac_lookup(self.endpoint)
        super().save(*args, **kwargs)