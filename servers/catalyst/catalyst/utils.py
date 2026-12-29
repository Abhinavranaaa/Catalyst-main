import re
from zoneinfo import ZoneInfo
from django.utils import timezone
from rest_framework.response import Response
from rest_framework import status
import jwt
from rest_framework.exceptions import AuthenticationFailed
from catalyst.auth_tokens import decode_jwt


THINK_BLOCK_PATTERN = re.compile(
    r"<think>.*?</think>",
    flags=re.IGNORECASE | re.DOTALL
)

INDIA_TZ = ZoneInfo("Asia/Kolkata")


def india_date(moment):
    """The India calendar date of an aware datetime."""
    return moment.astimezone(INDIA_TZ).date()


def india_today():
    """
    The calendar date in India time (IST, UTC+5:30), independent of the
    server's clock — Cloud Run runs on UTC, so day-boundary checks must
    never use timezone.now().date() directly.
    """
    return india_date(timezone.now())

def remove_think_blocks(text: str) -> str:
    """
    Removes <think>...</think> blocks from LLM output.
    Does NOT modify sentence count, length, or formatting.
    """

    if not text:
        return ""

    # Remove <think> blocks
    return THINK_BLOCK_PATTERN.sub("", text).strip()

def authenticate(request)->str:
    token = request.COOKIES.get("jwt")
    if not token:
        raise AuthenticationFailed("Unauthenticated")
    try:
        payload = decode_jwt(token)
    except jwt.InvalidTokenError:
        raise AuthenticationFailed("Unauthenticated")

    user_id = payload["id"]
    if not user_id:
        return Response(
            {"error": "Missing User ID in headers"},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    return user_id

