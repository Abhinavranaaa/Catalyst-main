import json
import uuid
from unittest.mock import patch

import jwt
from django.conf import settings
from django.test import TestCase
from rest_framework.test import APIClient

from catalyst.auth_tokens import JWT_AUDIENCE, JWT_ISSUER, create_jwt, decode_jwt
from roadmap.models import Roadmap
from users.models import User


class SecurityCriticalFixesTests(TestCase):
    def setUp(self):
        self.alice = User(email="alice@example.com", name="Alice")
        self.alice.set_password("Password123!")
        self.alice.save()
        self.bob = User(email="bob@example.com", name="Bob")
        self.bob.set_password("Password123!")
        self.bob.save()
        self.alice_roadmap = Roadmap.objects.create(
            user=self.alice,
            title="Alice OS",
            subject="OS",
            generated_json={"roadmapItems": []},
        )
        import os
        self.shield = {"HTTP_X_APP_SEC": os.environ["CLOUDFLARE_SHIELD_SECRET"]}

    def test_jwt_forged_with_literal_secret_is_rejected(self):
        forged = jwt.encode(
            {"id": self.alice.id, "iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "exp": 9999999999, "iat": 1},
            "secret",
            algorithm="HS256",
        )
        with self.assertRaises(jwt.InvalidTokenError):
            decode_jwt(forged)

        client = APIClient()
        client.cookies["jwt"] = forged
        res = client.get("/api/user", **self.shield)
        self.assertEqual(res.status_code, 403)

    def test_valid_jwt_round_trip(self):
        token = create_jwt(self.alice.id)
        self.assertEqual(decode_jwt(token)["id"], self.alice.id)

        client = APIClient()
        client.cookies["jwt"] = token
        res = client.get("/api/user", **self.shield)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["email"], "alice@example.com")

    def test_roadmap_get_blocks_other_user(self):
        client = APIClient()
        client.cookies["jwt"] = create_jwt(self.bob.id)
        res = client.get(f"/roadmap/get-roadmap?roadmap_id={self.alice_roadmap.id}", **self.shield)
        self.assertEqual(res.status_code, 404)

    def test_roadmap_get_allows_owner(self):
        client = APIClient()
        client.cookies["jwt"] = create_jwt(self.alice.id)
        res = client.get(f"/roadmap/get-roadmap?roadmap_id={self.alice_roadmap.id}", **self.shield)
        self.assertEqual(res.status_code, 200)

    def test_save_attempts_blocks_other_user(self):
        client = APIClient()
        client.cookies["jwt"] = create_jwt(self.bob.id)
        res = client.post(
            "/practice/saveAttempts",
            data=json.dumps({
                "roadmap_id": str(self.alice_roadmap.id),
                "attempts": [{"question_id": str(uuid.uuid4()), "selected_index": 0}],
            }),
            content_type="application/json",
            **self.shield,
        )
        self.assertEqual(res.status_code, 404)

    def test_cloud_tasks_endpoints_reject_missing_or_wrong_oidc(self):
        client = APIClient()
        for method, path, body in [
            ("post", "/roadmap/task-be", {"job_id": str(uuid.uuid4())}),
            ("post", "/events/notifications/process-batch", {"user_ids": []}),
            ("get", "/events/notifications/trigger", None),
        ]:
            if method == "post":
                res = client.post(path, data=json.dumps(body), content_type="application/json", **self.shield)
            else:
                res = client.get(path, **self.shield)
            self.assertEqual(res.status_code, 403, f"expected 403 without token on {path}")

        with patch(
            "catalyst.task_auth.id_token.verify_oauth2_token",
            return_value={"email": "wrong@example.com", "email_verified": True},
        ):
            res = client.post(
                "/events/notifications/process-batch",
                data=json.dumps({"user_ids": []}),
                content_type="application/json",
                HTTP_AUTHORIZATION="Bearer fake",
                **self.shield,
            )
            self.assertEqual(res.status_code, 403)

    def test_cloud_tasks_endpoint_accepts_valid_oidc(self):
        client = APIClient()
        with patch(
            "catalyst.task_auth.id_token.verify_oauth2_token",
            return_value={"email": settings.TASKS_SA_EMAIL, "email_verified": True},
        ):
            res = client.post(
                "/events/notifications/process-batch",
                data=json.dumps({"user_ids": []}),
                content_type="application/json",
                HTTP_AUTHORIZATION="Bearer valid",
                **self.shield,
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["status"], "empty_batch")
