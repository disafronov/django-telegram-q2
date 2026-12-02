"""Webhook views for bot update ingestion."""

import json
import logging

from aiogram.types import Update
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .intake import accept_telegram_update
from .models import Bot
from .updates import extract_event

logger = logging.getLogger(__name__)

_SECRET_TOKEN_HEADER = (
    "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"  # nosec — header name, not a secret value
)


@csrf_exempt
@require_POST
def webhook(request: HttpRequest) -> HttpResponse:
    """Receive Telegram update via webhook and enqueue it as a Job."""
    try:
        payload = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        logger.warning("Webhook: invalid JSON body")
        return HttpResponse("invalid json", status=400)

    try:
        update = Update.model_validate(payload)
    except ValueError:
        return HttpResponse("ok")

    if extract_event(update) is None:
        return HttpResponse("ok")

    secret = request.META.get(_SECRET_TOKEN_HEADER)
    if not secret:
        logger.info("Webhook: missing secret token header")
        return HttpResponse("not found", status=404)

    bot = Bot.objects.filter(enabled=True, webhook_secret=secret).first()

    if bot is None:
        logger.info("Webhook: unverified request")
        return HttpResponse("not found", status=404)

    if not bot.telegram_usernames:
        # Nothing is ingested before the bot identity is known: commands could
        # not be matched, and a replaced token must not process events under a
        # stale identity. A retryable status makes Telegram deliver the update
        # again after telegram_setup stored the new identity.
        logger.info("Webhook: bot %d has no Telegram identity yet", bot.pk)
        return HttpResponse("identity unavailable", status=503)

    accept_telegram_update(bot, update)

    return HttpResponse("ok")
