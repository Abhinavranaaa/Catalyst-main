import datetime

import jwt
from django.conf import settings

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "catalyst-api"
JWT_AUDIENCE = "catalyst-web"


def create_jwt(user_id) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "id": user_id,
        "iat": now,
        "exp": now + datetime.timedelta(seconds=settings.JWT_EXP_SECONDS),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
    }
    return jwt.encode(payload, settings.JWT_SIGNING_KEY, algorithm=JWT_ALGORITHM)


def decode_jwt(token: str) -> dict:
    """Raises jwt.ExpiredSignatureError or jwt.InvalidTokenError on a bad token."""
    return jwt.decode(
        token,
        settings.JWT_SIGNING_KEY,
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={"require": ["exp", "iat", "iss", "aud", "id"]},
    )
