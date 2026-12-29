from django.shortcuts import render
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from catalyst.task_auth import cloud_tasks_only
from catalyst.crypto import hmac_lookup
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from .models import WebPushSubscription
from rest_framework.permissions import AllowAny
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from .services import batchProcess
import json
import logging
from .tasks import process_daily_notifications_batch

logger = logging.getLogger(__name__)
@api_view(['POST'])
@permission_classes([AllowAny])
def save_push_subscription(request):
    data = request.data
    endpoint = data.get('endpoint')
    WebPushSubscription.objects.update_or_create(
        endpoint_hash=hmac_lookup(endpoint),
        defaults={
            'user'    : request.user,
            'endpoint': endpoint,
            'p256dh'  : data['keys']['p256dh'],
            'auth'    : data['keys']['auth'],
        }
    )
    return Response({'status': 'ok'})


@api_view(['GET'])
@permission_classes([AllowAny])
def get_vapid_public_key(request):
    return Response({"vapidPublicKey": settings.VAPID_PUBLIC_KEY})

@csrf_exempt
@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
@cloud_tasks_only("NOTIFICATION_TRIGGER_URL")
def triggerNotifications(request):
    response = batchProcess(request)
    logger.info("batchProcess response: %s", response)
    return response


@csrf_exempt
@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@cloud_tasks_only("TASK_PROCESS_URL")
def process_notification_batch(request):
    
    try:
        payload = json.loads(request.body)
        user_ids = payload.get("user_ids", [])
    except Exception as e:
        return JsonResponse(
            {"error": "invalid_json", "detail": str(e)},
            status=400
        )

    if not user_ids:
        return JsonResponse({"status": "empty_batch"}, status=200)

    try:
        process_daily_notifications_batch(user_ids)
    except Exception:
        logger.exception("Batch processing failed")
        return JsonResponse(
            {"error": "batch_failed"},
            status=500
        )

    return JsonResponse(
        {
            "status": "batch_processed",
            "processed_count": len(user_ids),
        },
        status=200
    )



