from django.db import connection
from django.test import TestCase

from catalyst.crypto import PREFIX, decrypt_str, encrypt_str, hmac_lookup
from notifications.models import Notification, WebPushSubscription
from roadmap.models import Roadmap
from users.models import Subscriber, User, UserProfile


class FieldEncryptionTests(TestCase):
    def test_aes_gcm_round_trip_and_aad_binding(self):
        ct = encrypt_str("sensitive", aad=b"users.user.name")
        self.assertTrue(ct.startswith(PREFIX))
        self.assertNotIn("sensitive", ct)
        self.assertEqual(decrypt_str(ct, aad=b"users.user.name"), "sensitive")
        with self.assertRaises(Exception):
            decrypt_str(ct, aad=b"users.userprofile.phone")

    def test_user_and_profile_fields_encrypted_in_db(self):
        u = User(email="enc@example.com", name="Secret Name")
        u.set_password("Password123!")
        u.save()
        UserProfile.objects.update_or_create(
            user=u,
            defaults={
                "phone": "+919999999999",
                "bio": "Private bio",
                "strong_topics": ["OS"],
                "weak_topics": ["DBMS"],
                "taste_keywords_list": ["systems"],
            },
        )

        with connection.cursor() as cur:
            cur.execute("SELECT name FROM users_user WHERE id = %s", [u.id])
            raw_name = cur.fetchone()[0]
            cur.execute("SELECT phone, bio, strong_topics FROM users_userprofile WHERE user_id = %s", [u.id])
            raw_phone, raw_bio, raw_strong = cur.fetchone()

        for raw, plain in [
            (raw_name, "Secret Name"),
            (raw_phone, "9999999999"),
            (raw_bio, "Private bio"),
            (raw_strong, "OS"),
        ]:
            self.assertTrue(raw.startswith(PREFIX))
            self.assertNotIn(plain, raw)

        reloaded = UserProfile.objects.select_related("user").get(user=u)
        self.assertEqual(reloaded.user.name, "Secret Name")
        self.assertEqual(reloaded.phone, "+919999999999")
        self.assertEqual(reloaded.strong_topics, ["OS"])

    def test_roadmap_json_encrypted_in_db_and_decrypted_on_read(self):
        u = User(email="rm@example.com", name="RM")
        u.set_password("Password123!")
        u.save()
        rm = Roadmap.objects.create(
            user=u, title="OS", subject="OS", generated_json={"roadmapItems": [{"topic": "Locks"}]}
        )
        with connection.cursor() as cur:
            cur.execute("SELECT generated_json FROM roadmaps WHERE id = %s", [rm.id])
            raw_json = cur.fetchone()[0]
        self.assertTrue(raw_json.startswith(PREFIX))
        self.assertNotIn("Locks", raw_json)
        self.assertEqual(Roadmap.objects.get(id=rm.id).generated_json["roadmapItems"][0]["topic"], "Locks")

    def test_subscriber_and_push_lookup_by_hmac_hash(self):
        sub = Subscriber.objects.create(email="Sub@Example.com")
        self.assertTrue(Subscriber.objects.filter(email_hash=hmac_lookup("sub@example.com")).exists())
        self.assertEqual(Subscriber.objects.get(id=sub.id).email, "Sub@Example.com")

        u = User(email="push@example.com", name="Push")
        u.set_password("Password123!")
        u.save()
        WebPushSubscription.objects.create(
            user=u, endpoint="https://push.example/abc", p256dh="key1", auth="auth1"
        )
        found = WebPushSubscription.objects.get(endpoint_hash=hmac_lookup("https://push.example/abc"))
        self.assertEqual(found.p256dh, "key1")
        self.assertEqual(found.auth, "auth1")

        n = Notification.objects.create(user=u, message="Hi there", channel="push", keyword_used="os")
        self.assertEqual(Notification.objects.get(id=n.id).message, "Hi there")
