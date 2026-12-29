import logging
import os
from functools import wraps

from django.conf import settings
from django.http import JsonResponse
from google.auth.transport import requests as grequests
from google.oauth2 import id_token

logger = logging.getLogger(__name__)

_google_request = grequests.Request()


def _expected_audiences(request, audience_env: str) -> list[str]:
    audiences = [request.build_absolute_uri(request.path)]
    configured = os.getenv(audience_env)
    if configured:
        audiences.append(configured)
    return audiences


def verify_cloud_tasks_token(request, audience_env: str) -> bool:
    """True only for a Google-signed OIDC token minted for TASKS_SA_EMAIL and this endpoint."""
    expected_email = settings.TASKS_SA_EMAIL
    if not expected_email:
        logger.error("TASKS_SA_EMAIL is not set; rejecting task callback")
        return False

    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("Bearer "):
        return False

    try:
        claims = id_token.verify_oauth2_token(
            auth_header[len("Bearer "):],
            _google_request,
            audience=_expected_audiences(request, audience_env),
        )
    except ValueError:
        logger.warning("Rejected task callback with an invalid OIDC token on %s", request.path)
        return False

    if claims.get("email") != expected_email or not claims.get("email_verified"):
        logger.warning("Rejected task callback from unexpected identity on %s", request.path)
        return False
    return True


def cloud_tasks_only(audience_env: str):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not verify_cloud_tasks_token(request, audience_env):
                return JsonResponse({"error": "forbidden"}, status=403)
            return view(request, *args, **kwargs)
        return wrapped
    return decorator
