"""Q2-callable task functions for the core pipeline."""

import logging
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from aiogram import Bot as TelegramBot
from aiogram.exceptions import TelegramAPIError, TelegramConflictError
from aiogram.types import ReactionTypeEmoji, WebhookInfo
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django_q.models import Schedule
from django_q.tasks import async_chain, async_task

from ..common.sanitize import sanitize_error
from . import outputs
from .intake import _flush_intake, accept_telegram_update
from .models import Bot, IntakeBuffer, Job
from .retry import DeliveryRetryPolicy, is_transient_error, retry_after_seconds
from .sdk import run_bot
from .updates import stored_callback_query

logger = logging.getLogger(__name__)

DELIVERY_TASK_FUNC = "django_telegram_q2.telegram.tasks.telegram_deliver"
ACK_TASK_FUNC = "django_telegram_q2.telegram.tasks.telegram_ack"
ACK_CLEANUP_TASK_FUNC = "django_telegram_q2.telegram.tasks.telegram_ack_cleanup"

# Update types both transports must deliver. Commands are ordinary messages
# with a ``bot_command`` entity, so there is no separate update type for them.
ALLOWED_UPDATES = ("message", "callback_query")


def enqueue_ack_chain(job_pk: int) -> None:
    """Queue the ACK attempt and processing as one ordered Q2 chain.

    django-q2 enqueues the next chain element from its monitor right after the
    previous task result is saved, so processing starts only after the ACK
    attempt returned. The chain is a scheduling aid, not the guarantee: the
    persisted ``ack_finished_at`` in ``ready_for_processing()`` decides
    whether processing may run, so a lost or duplicated chain never lets
    processing bypass the ACK.

    The chain relies on django-q2 saving the intermediate result
    (``Q_CLUSTER["save_limit"] >= 0``, the default) and must not be enqueued
    with ``save=False``.
    """
    async_chain(
        [
            (ACK_TASK_FUNC, (job_pk,), {}),
            (settings.Q2_PROCESSING_FUNC, (job_pk,), {}),
        ]
    )


def enqueue_cleanup_chain(job_pk: int) -> None:
    """Queue the ACK cleanup attempt and delivery as one ordered Q2 chain.

    django-q2 enqueues the next chain element after the previous task result
    is saved, so delivery is queued only after the cleanup attempt returned.
    The chain is a scheduling aid, not the guarantee: the persisted
    ``ack_cleanup_finished_at`` in ``ready_for_delivery()``, and the matching
    database constraint, decide whether delivery may run. A lost or duplicated
    chain therefore never lets delivery bypass the cleanup or repeat it.
    """
    async_chain(
        [
            (ACK_CLEANUP_TASK_FUNC, (job_pk,), {}),
            (DELIVERY_TASK_FUNC, (job_pk,), {}),
        ]
    )


def enqueue_delivery(job_pk: int) -> None:
    """Queue delivery, prepending the cleanup attempt when it never finished.

    Callers that finish processing do not know whether a cleanup attempt has
    already run; checking here keeps every completion and recovery path on the
    same ``ACK cleanup -> Delivery`` sequence. A Job that vanished resolves to
    the chain: both tasks then find nothing to do.
    """
    cleanup_finished_at = (
        Job.objects.filter(pk=job_pk)
        .values_list("ack_cleanup_finished_at", flat=True)
        .first()
    )
    if cleanup_finished_at is None:
        enqueue_cleanup_chain(job_pk)
        return
    async_task(DELIVERY_TASK_FUNC, job_pk)


def enqueue_processing(job_pk: int) -> None:
    """Enqueue processing, prepending the ACK attempt when it never finished.

    Callers that select a Job by its FIFO position do not know whether the ACK
    attempt already ran; checking here keeps every hand-off and recovery path
    on the same ACK → processing sequence. A Job that vanished resolves to the
    chain: both tasks then find nothing to do.
    """
    ack_finished_at = (
        Job.objects.filter(pk=job_pk).values_list("ack_finished_at", flat=True).first()
    )
    if ack_finished_at is None:
        enqueue_ack_chain(job_pk)
        return
    async_task(settings.Q2_PROCESSING_FUNC, job_pk)


def _enqueue_next_stage(job_pk: int, *, delivery: bool) -> None:
    """Enqueue the next ready Job of the same subscriber for a pipeline stage.

    Only the earliest Job of the subscriber's queue is picked; the readiness
    predicates already enforce per-subscriber FIFO, so a stale or repeated call
    simply finds no eligible Job. The periodic tasks remain the backstop when
    this immediate hand-off cannot run. Processing hand-off is ACK-aware: an
    outstanding ACK is scheduled together with the Job instead of being
    skipped by ``ready_for_processing()``. Delivery hand-off is cleanup-aware:
    when the delivery head is still waiting for its ACK cleanup, the outstanding
    cleanup -> delivery chain is planned instead of waiting for the poll.
    """
    job = Job.objects.filter(pk=job_pk).only("bot_id", "chat_id", "user_id").first()
    if job is None:
        return
    queue = Job.objects.filter(
        bot_id=job.bot_id,
        chat_id=job.chat_id,
        user_id=job.user_id,
    )
    if delivery:
        next_pk = (
            queue.ready_for_delivery()
            .order_by("created_at", "id")
            .values_list("pk", flat=True)
            .first()
        )
        if next_pk is not None:
            async_task(DELIVERY_TASK_FUNC, next_pk)
            return
        # The delivery head may be waiting for a cleanup whose chain was
        # lost. Plan it here so the hand-off does not depend on the periodic
        # poll; the cleanup task then hands the Job to delivery.
        cleanup_pk = (
            queue.awaiting_ack_cleanup()
            .order_by("created_at", "id")
            .values_list("pk", flat=True)
            .first()
        )
        if cleanup_pk is not None:
            enqueue_cleanup_chain(cleanup_pk)
        return
    next_pk = (
        queue.processing_queue_head()
        .order_by("created_at", "id")
        .values_list("pk", flat=True)
        .first()
    )
    if next_pk is not None:
        enqueue_processing(next_pk)


def enqueue_next_processing(job_pk: int) -> None:
    """Hand the subscriber's next processing-ready Job to Q2."""
    _enqueue_next_stage(job_pk, delivery=False)


def enqueue_next_delivery(job_pk: int) -> None:
    """Hand the subscriber's next delivery stage to Q2.

    A delivery-ready Job is queued directly; a delivery head still waiting for
    its ACK cleanup gets the missing ``ACK cleanup -> delivery`` chain.
    """
    _enqueue_next_stage(job_pk, delivery=True)


def _webhook_receives_allowed_updates(info: WebhookInfo) -> bool:
    """Return whether the registered webhook delivers every supported update.

    Telegram reports no explicit list when the webhook accepts its default
    set, which already includes messages and callback queries. An explicit list
    from an earlier registration may contain only ``message``, in which case
    the webhook must be registered again.
    """
    if info.allowed_updates is None:
        return True
    return set(ALLOWED_UPDATES).issubset(info.allowed_updates)


def fetch_bot_identity(bot: Bot) -> tuple[int, list[str]]:
    """Return the native Telegram bot id and usernames reported by ``getMe``.

    ``Bot.me()`` is cached per aiogram instance, so the one getMe call behind it
    also supplies the usernames: ``Bot.usernames()`` asks the same cached
    result for the main username and the active usernames, keeps the original
    spelling, and removes duplicates case-insensitively. Nothing is invented
    when Telegram reports no username.
    """

    async def _read(telegram_bot: TelegramBot) -> tuple[int, list[str]]:
        info = await telegram_bot.me()
        return info.id, list(await telegram_bot.usernames())

    return run_bot(bot.telegram_api_token, _read)


def _update_bot_state(bot: Bot, token: str, **fields: Any) -> bool:
    """Write Bot state only while the token it was derived from is current.

    Every state written after a Telegram API call belongs to the token used for
    that call. Conditioning the write on the same token keeps a result that
    arrives after a token change from being recorded as state of the new token.
    The write takes no lock while the network call runs; a token change either
    commits before this statement, and the filter then matches no row, or after
    it, and the new token owns the row from then on.
    """
    return bool(
        Bot.objects.filter(pk=bot.pk, telegram_api_token=token).update(
            updated_at=timezone.now(),
            **fields,
        )
    )


def refresh_bot_identity(bot: Bot) -> bool:
    """Confirm the current token against the bot's stored identity.

    Returns whether the credentials are confirmed afterwards. The first
    successful ``getMe`` binds the record to that Telegram bot. A later token
    is accepted only if ``getMe`` reports the same bot id: the token of another
    Telegram bot is refused, no identity is overwritten, and the stored
    usernames are cleared so intake and Telegram calls stay blocked until the
    correct token is restored.

    A failed ``getMe`` keeps the previously confirmed identity, so a temporary
    API error never disables an already identified bot. The write is decided
    under a short row lock after the network call, never during it, so a token
    change that commits while ``getMe`` is in flight cannot be overwritten by
    the old result.
    """
    token = bot.telegram_api_token
    try:
        telegram_bot_id, usernames = fetch_bot_identity(bot)
    except Exception as exc:
        logger.warning("Bot %s: getMe failed: %s", bot.id, exc, exc_info=settings.DEBUG)
        return bot.credentials_confirmed

    with transaction.atomic():
        current = (
            Bot.objects.select_for_update()
            .filter(pk=bot.pk)
            .values("telegram_api_token", "telegram_bot_id")
            .first()
        )
        if current is None:
            return False
        if current["telegram_api_token"] != token:
            logger.info(
                "Bot %s: token changed during getMe, discarding the old identity",
                bot.id,
            )
            return False

        stored_id = current["telegram_bot_id"]
        if stored_id is not None and stored_id != telegram_bot_id:
            logger.error(
                "Bot %s: getMe reported Telegram bot id %s, but this record is "
                "bound to %s; refusing the token and clearing the confirmed "
                "identity. Create a separate Bot for another Telegram bot.",
                bot.id,
                telegram_bot_id,
                stored_id,
            )
            Bot.objects.filter(pk=bot.pk).update(
                telegram_usernames=[],
                updated_at=timezone.now(),
            )
            bot.telegram_usernames = []
            return False

        Bot.objects.filter(pk=bot.pk).update(
            telegram_bot_id=telegram_bot_id,
            telegram_usernames=usernames,
            updated_at=timezone.now(),
        )

    bot.telegram_bot_id = telegram_bot_id
    bot.telegram_usernames = usernames
    if not usernames:
        logger.warning("Bot %s: getMe returned no username", bot.id)
    return bot.credentials_confirmed


def _manage_webhook_for_bot(bot: Bot) -> bool:
    """Check webhook health and register / heal / fallback. Returns True if healthy.

    Every Telegram call and every state write is bound to the token captured
    when the cycle started. A token change during a call therefore never
    records webhook state that belongs to the previous token, and no Bot lock is
    held while the HTTP request runs.
    """
    token = bot.telegram_api_token

    # Respect cooldown - skip API calls entirely if recently fell back.
    if bot.webhook_disabled_at:
        elapsed = (timezone.now() - bot.webhook_disabled_at).total_seconds()
        if elapsed < settings.WEBHOOK_COOLDOWN_SECONDS:
            return False

    try:
        info = run_bot(
            token,
            lambda telegram_bot: telegram_bot.get_webhook_info(),
        )
    except TelegramAPIError:
        return False

    expected_url = f"{getattr(settings, 'BASE_URL', '')}/webhook/"
    current_url = info.url
    pending = info.pending_update_count
    last_error = info.last_error_message
    # A webhook registered by an earlier release still only delivers
    # ``message``. Treat it as unhealthy so setWebhook below installs the
    # current allowed_updates instead of leaving callback queries undelivered.
    allowed = _webhook_receives_allowed_updates(info)

    is_healthy = (
        current_url == expected_url
        and pending < settings.WEBHOOK_FALLBACK_PENDING_THRESHOLD
        and not last_error
        and allowed
    )

    if is_healthy:
        if not bot.webhook_enabled_at or bot.webhook_disabled_at:
            return _update_bot_state(
                bot,
                token,
                webhook_enabled_at=timezone.now(),
                webhook_disabled_at=None,
            )
        return True

    # Register or fix webhook
    if current_url != expected_url or last_error or not allowed:
        try:
            run_bot(
                token,
                lambda telegram_bot: telegram_bot.set_webhook(
                    url=expected_url,
                    secret_token=bot.webhook_secret,
                    drop_pending_updates=False,
                    allowed_updates=list(ALLOWED_UPDATES),
                ),
            )
        except TelegramAPIError:
            logger.warning(
                "Bot %s: failed to register webhook, falling back to polling",
                bot.id,
            )
        else:
            return _update_bot_state(
                bot,
                token,
                webhook_enabled_at=timezone.now(),
                webhook_disabled_at=None,
            )

    # Fall back to polling
    try:
        run_bot(
            token,
            lambda telegram_bot: telegram_bot.delete_webhook(
                drop_pending_updates=False,
            ),
        )
    except TelegramAPIError:
        pass
    _update_bot_state(bot, token, webhook_disabled_at=timezone.now())
    return False


def telegram_ack(job_id: int) -> None:
    """Finish the ACK attempt of a Job and acknowledge its source event.

    The attempt always records ``ack_finished_at``: when the acknowledgement
    was sent, when Telegram rejected the request, when ACK is disabled, when
    the Job has no message to react to, and when the reaction was already
    cleaned up after delivery. Processing depends on the attempt finishing,
    never on the Bot API call succeeding.

    A message or command Job is acknowledged with the Bot's configured service
    reaction on its source message. A callback query Job is acknowledged with
    ``answerCallbackQuery``: no reaction is set on a message that carries an
    inline keyboard, the answer has no automatic text or alert, and it does not
    depend on the Bot reaction setting.

    Concurrency and replay are handled by locking the Job row without waiting:
    a duplicate or stale chain finds the row already claimed or already
    acknowledged and does not touch the message. A stale ACK task must not
    revive the reaction after delivery finished.
    """
    with transaction.atomic():
        job = (
            Job.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("bot")
            .filter(pk=job_id)
            .first()
        )
        if job is None:
            # Either the Job is gone or a concurrent execution already holds
            # its row; both mean this attempt must not touch the message.
            logger.warning(
                "telegram_ack: job %d is missing or claimed by another execution",
                job_id,
            )
            return
        if job.ack_finished_at is not None:
            logger.debug("telegram_ack: job %d already acknowledged", job_id)
            return
        if not job.bot.credentials_confirmed:
            # The attempt stays unfinished: processing must not start while the
            # identity is not confirmed, because the acknowledgement would be
            # sent with a token that may belong to another Telegram bot, or
            # before Telegram told us which bot the token belongs to. The
            # recovery poll re-plans the chain after confirmation.
            logger.warning(
                "telegram_ack: job %d skipped, bot %d has unconfirmed credentials",
                job_id,
                job.bot_id,
            )
            return

        callback_query = stored_callback_query(job.raw_input)
        reaction = job.bot.ack_reaction
        message_id = job.message_id
        service_reaction = ""
        if callback_query is not None:
            try:
                run_bot(
                    job.bot.telegram_api_token,
                    lambda telegram_bot: telegram_bot.answer_callback_query(
                        callback_query_id=callback_query.id,
                    ),
                )
            except Exception as exc:
                logger.error(
                    "telegram_ack: job %d failed: %s",
                    job_id,
                    exc,
                    exc_info=settings.DEBUG,
                )
        elif (
            reaction
            and message_id is not None
            and job.ack_cleanup_finished_at is None
            and job.delivery_finished_at is None
        ):
            try:
                run_bot(
                    job.bot.telegram_api_token,
                    lambda telegram_bot: telegram_bot.set_message_reaction(
                        chat_id=job.chat_id,
                        message_id=message_id,
                        reaction=[ReactionTypeEmoji(emoji=reaction)],
                    ),
                )
            except Exception as exc:
                logger.error(
                    "telegram_ack: job %d failed: %s",
                    job_id,
                    exc,
                    exc_info=settings.DEBUG,
                )
            else:
                # Snapshot what was actually set. Delivery uses this value, not
                # the Bot's current setting, so a later change cannot remove a
                # reaction that was never set or leave the service reaction
                # behind after it was.
                service_reaction = reaction

        # Stamp the completion, not the start: the attempt includes the Bot
        # API call above.
        finished_at = timezone.now()
        Job.objects.filter(pk=job.pk).update(
            ack_finished_at=finished_at,
            ack_reaction=service_reaction,
            updated_at=finished_at,
        )


def telegram_ack_cleanup(job_id: int) -> None:
    """Finish the ACK cleanup attempt of a Job and remove its service reaction.

    The attempt is the second auxiliary stage of the Job lifecycle. It runs
    after processing and before delivery, removes the service reaction that
    ``telegram_ack`` actually set, and always records
    ``ack_cleanup_finished_at``: when the removal was sent, when Telegram
    rejected it, when ACK set no reaction, when the Job has no message, and
    when a duplicate or late task found the cleanup already finished.

    The removal is planned from ``Job.ack_reaction``, the snapshot of what the
    ACK attempt set, so changing or clearing ``Bot.ack_reaction`` after the
    acknowledgement cannot remove a reaction the package never set or leave one
    behind. A callback query was acknowledged with ``answerCallbackQuery`` and
    gets no reaction cleanup.

    Concurrency and replay are handled by locking the Job row without waiting.
    A duplicate or late task finds the row already claimed or already cleaned
    and does not touch the message, so an application reaction set during
    delivery is never removed. A failure of the Telegram call is logged and
    still finishes the attempt: it must not block the business result or its
    error message.
    """
    with transaction.atomic():
        job = (
            Job.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("bot")
            .filter(pk=job_id)
            .first()
        )
        if job is None:
            # Either the Job is gone or a concurrent execution already holds
            # its row; both mean this attempt must not touch the message.
            logger.warning(
                "telegram_ack_cleanup: job %d is missing or claimed by another "
                "execution",
                job_id,
            )
            return
        if job.ack_cleanup_finished_at is not None:
            # Idempotent replay: the reaction was already handled, and a late
            # task must not delete a reaction the application set later.
            logger.debug(
                "telegram_ack_cleanup: job %d already cleaned up",
                job_id,
            )
            return
        if job.processing_finished_at is None:
            # The stage runs only after processing. Leave the attempt
            # unfinished; delivery recovery re-plans the chain later.
            logger.debug(
                "telegram_ack_cleanup: job %d is not processed yet",
                job_id,
            )
            return
        if not job.bot.credentials_confirmed:
            # The attempt stays unfinished, exactly like the ACK attempt: the
            # removal would use a token that may belong to another Telegram
            # bot. The delivery poll re-plans the chain after confirmation.
            logger.warning(
                "telegram_ack_cleanup: job %d skipped, bot %d has unconfirmed "
                "credentials",
                job_id,
                job.bot_id,
            )
            return

        reaction = job.ack_reaction
        message_id = job.message_id
        if (
            reaction
            and message_id is not None
            and stored_callback_query(job.raw_input) is None
        ):
            try:
                run_bot(
                    job.bot.telegram_api_token,
                    lambda telegram_bot: telegram_bot.set_message_reaction(
                        chat_id=job.chat_id,
                        message_id=message_id,
                        reaction=[],
                    ),
                )
            except Exception as exc:
                logger.error(
                    "telegram_ack_cleanup: job %d failed: %s",
                    job_id,
                    exc,
                    exc_info=settings.DEBUG,
                )

        # Stamp the completion, not the start: the attempt includes the Bot
        # API call above. The outcome never changes the timestamp.
        finished_at = timezone.now()
        Job.objects.filter(pk=job.pk).update(
            ack_cleanup_finished_at=finished_at,
            updated_at=finished_at,
        )


def telegram_setup() -> None:
    """Fetch bot identities and manage the webhook lifecycle.

    The identity is fetched for every enabled bot regardless of the transport,
    because commands are matched against the bot's usernames and events must
    not be accepted before the identity of a (possibly replaced) token is
    known.
    """
    try:
        # Clean up webhooks for disabled bots.
        # Done here rather than on Bot.save to avoid adding Telegram API calls
        # to the admin save flow. The periodic setup cycle handles it naturally.
        for bot in Bot.objects.filter(enabled=False, webhook_enabled_at__isnull=False):
            # Deleting the webhook is an outgoing call with this token, so the
            # token must first be proven to belong to this same Telegram bot.
            if not refresh_bot_identity(bot):
                logger.warning(
                    "Bot %s: webhook cleanup skipped, credentials are not confirmed",
                    bot.id,
                )
                continue
            token = bot.telegram_api_token
            try:
                run_bot(
                    token,
                    lambda telegram_bot: telegram_bot.delete_webhook(
                        drop_pending_updates=False,
                    ),
                )
            except Exception:
                logger.warning("Bot %s: failed to delete webhook", bot.id)
                continue
            _update_bot_state(bot, token, webhook_enabled_at=None)

        for bot in Bot.objects.filter(enabled=True):
            try:
                if not refresh_bot_identity(bot):
                    # Intake stays blocked until getMe succeeds, so neither a
                    # webhook nor polling may be started for this bot.
                    continue

                if not getattr(settings, "BASE_URL", ""):
                    continue

                # setup and ingest may race on the same bot (getUpdates vs
                # setWebhook); 409 from Telegram is tolerated — ingest retries
                # next cycle with a warning.
                _manage_webhook_for_bot(bot)
            except Exception as exc:
                logger.error(
                    "Bot %s setup failed: %s", bot.id, exc, exc_info=settings.DEBUG
                )
    except Exception as exc:
        logger.critical(
            "telegram_setup global failure: %s", exc, exc_info=settings.DEBUG
        )


def telegram_ingest() -> None:
    """Poll Telegram for updates and create Jobs from inbound events."""
    try:
        for bot in Bot.objects.filter(enabled=True):
            try:
                if (
                    getattr(settings, "BASE_URL", "")
                    and bot.webhook_enabled_at
                    and not bot.webhook_disabled_at
                ):
                    continue

                # Polling is another intake transport, so it needs the same
                # verified identity as the webhook. telegram_setup refreshes it
                # periodically; this only covers a bot whose identity is still
                # missing, for example right after a token change.
                if not bot.credentials_confirmed and not refresh_bot_identity(bot):
                    continue

                # Lightweight lock on the Bot row: skip_locked=True avoids
                # queueing behind another worker already processing this bot.
                with transaction.atomic():
                    locked = (
                        Bot.objects.select_for_update(skip_locked=True)
                        .filter(pk=bot.pk)
                        .first()
                    )
                    if locked is None:
                        continue
                    # The pre-check used the instance read before the lock; a
                    # token change or an identity invalidation may have
                    # committed since. Re-check the current row so getUpdates
                    # never runs for a bot whose identity is not confirmed.
                    if not locked.credentials_confirmed:
                        continue
                    offset = locked.telegram_update_offset or None

                updates = run_bot(
                    locked.telegram_api_token,
                    lambda telegram_bot: telegram_bot.get_updates(
                        offset=offset,
                        timeout=10,
                        allowed_updates=list(ALLOWED_UPDATES),
                    ),
                )
                if not updates:
                    continue

                logger.debug("Bot %s: processing %d updates", locked.id, len(updates))

                max_id = locked.telegram_update_offset or 0
                for update in updates:
                    max_id = max(max_id, update.update_id)

                if (
                    locked.telegram_update_offset
                    and max_id <= locked.telegram_update_offset
                ):
                    continue

                # Offset gate + ingestion + offset advance in one atomic block.
                # The second select_for_update re-reads the Bot row (now locked with
                # no skip_locked) to verify the offset hasn't been claimed by another
                # worker between the first lock and get_updates. The same read also
                # detects a token change, a disable, or an identity invalidation that
                # happened while the long poll was running: the fetched updates were
                # requested with the old token and must then be dropped instead of
                # being accepted under the new state.
                with transaction.atomic():
                    current = (
                        Bot.objects.select_for_update().filter(pk=locked.pk).first()
                    )
                    if current is None:
                        continue
                    if (
                        not current.enabled
                        or current.telegram_api_token != locked.telegram_api_token
                        or not current.credentials_confirmed
                    ):
                        logger.info(
                            "Bot %s: state changed during long polling, "
                            "dropping %d update(s)",
                            current.id,
                            len(updates),
                        )
                        continue
                    if (
                        current.telegram_update_offset is not None
                        and max_id <= current.telegram_update_offset
                    ):
                        continue

                    ingested = 0
                    for update in updates:
                        if accept_telegram_update(current, update) == "accepted":
                            ingested += 1

                    if ingested:
                        logger.info(
                            "Bot %s: ingested %d message(s) from %d update(s)",
                            current.id,
                            ingested,
                            len(updates),
                        )

                    new_offset = max_id + 1
                    current.telegram_update_offset = new_offset
                    current.save(update_fields=["telegram_update_offset", "updated_at"])

            except TelegramConflictError:
                logger.warning(
                    "Bot %s: get_updates conflict (409) — likely from "
                    "concurrent telegram_setup; retrying next cycle",
                    bot.id,
                )
            except TelegramAPIError as e:
                logger.error(
                    "Bot %s ingest failed: %s", bot.id, e, exc_info=settings.DEBUG
                )
            except Exception as e:
                logger.error(
                    "Bot %s ingest failed: %s", bot.id, e, exc_info=settings.DEBUG
                )
    except Exception as e:
        logger.critical(
            "telegram_ingest global failure: %s", e, exc_info=settings.DEBUG
        )


def _persist_delivery_cursor(job_pk: int, cursor: int) -> None:
    """Persist confirmed delivery progress and clear the retry state.

    Called from the coroutine through ``sync_to_async(thread_sensitive=True)``,
    which executes it in the Django thread so the synchronous ORM stays on the
    caller's connection and async safety is never disabled.

    The attempt counter belongs to the operation at the cursor. Advancing past
    a confirmed operation therefore resets the counter and any recorded error
    in the same atomic update.
    """
    now = timezone.now()
    Job.objects.filter(pk=job_pk).update(
        delivery_cursor=cursor,
        delivery_attempt_count=0,
        delivery_next_retry_at=None,
        delivery_error=None,
        updated_at=now,
    )


def _schedule_delivery_retry(job_pk: int, run_at: datetime) -> None:
    """Create a one-off Q2 schedule for the next delivery attempt."""
    Schedule.objects.create(
        func=DELIVERY_TASK_FUNC,
        args=str(job_pk),
        schedule_type=Schedule.ONCE,
        next_run=run_at,
        repeats=-1,
    )


def _stored_delivery_attempt_count(job_pk: int) -> int:
    """Read the persisted failed-attempt counter for the current operation.

    The Job instance is loaded once when delivery is claimed, while
    ``_persist_delivery_cursor`` clears the counter in the database after every
    confirmed operation. The stored value is authoritative, so the next
    operation always starts with its own retry budget.
    """
    rows = Job.objects.filter(pk=job_pk).values_list(
        "delivery_attempt_count",
        flat=True,
    )[:1]
    # The Job may have been deleted while delivery was running; summing the
    # optional single row yields 0 without an explicit branch.
    return sum(rows)


def _schedule_transient_delivery_retry(
    job: Job,
    exc: Exception,
    policy: DeliveryRetryPolicy,
    attempt_count: int,
) -> None:
    """Persist retry state and schedule the next attempt for *job*.

    ``attempt_count`` is the number of failed attempts including the current
    one. The caller has already checked the retry budget.
    """
    now = timezone.now()
    delay = policy.delay_seconds(attempt_count, retry_after_seconds(exc))
    next_retry_at = now + timedelta(seconds=delay)

    # The state update and the schedule row are committed together. A Q2
    # scheduler cannot see the schedule before the transaction commits, so a
    # rollback cannot leave a retry for a Job that was not updated.
    with transaction.atomic():
        Job.objects.filter(pk=job.pk).update(
            delivery_attempt_count=attempt_count,
            delivery_error=sanitize_error(str(exc)),
            delivery_next_retry_at=next_retry_at,
            delivery_started_at=None,
            updated_at=now,
        )
        _schedule_delivery_retry(job.pk, next_retry_at)

    logger.warning(
        "Delivery: job %d attempt %d failed, retrying in %.1fs: %s",
        job.pk,
        attempt_count,
        delay,
        exc,
    )


def _record_terminal_delivery_failure(
    job: Job,
    exc: Exception,
    attempt_count: int,
) -> None:
    """Persist a permanent failure without scheduling a retry.

    ``attempt_count`` counts the failed attempt just made, so the counter keeps
    one meaning whether or not a retry follows. The cursor is preserved, so a
    manual retry resumes exactly where delivery stopped.
    """
    now = timezone.now()
    Job.objects.filter(pk=job.pk).update(
        delivery_error=sanitize_error(str(exc)),
        delivery_attempt_count=attempt_count,
        delivery_finished_at=now,
        delivery_next_retry_at=None,
        updated_at=now,
    )


def _recover_ack_cleanup_chains() -> None:
    """Re-plan ``ACK cleanup -> Delivery`` for lost cleanup chains.

    Called by the periodic delivery poll. The Q2 chain is the normal scheduling
    path; this is the backstop when a worker dies after processing and before
    the cleanup result is saved. Only the delivery head of each subscriber is
    selected, so the poll does not enqueue one duplicate chain per pending Job
    on every cycle.
    """
    pks = list(
        Job.objects.awaiting_ack_cleanup()
        .order_by("created_at", "id")
        .values_list("pk", flat=True)
    )
    for job_pk in pks:
        # partial() keeps the pk binding explicit for type checkers; the
        # enqueue itself waits for the claim transaction to commit.
        transaction.on_commit(partial(enqueue_cleanup_chain, job_pk))


def telegram_deliver(job_pk: int | None = None) -> None:
    """Deliver a Job's persisted operations to Telegram (signal or poll-driven).

    A successful result and a processing error share one cursor-tracked
    sequence: ``raw_output`` holds only the operations to execute, and every
    operation is classified by the same retry policy. The service reaction was
    already removed by ``telegram_ack_cleanup``, and ``ready_for_delivery()``
    enforces that cleanup finished before this task may claim the Job.
    """
    # Invalid retry settings must fail before a Job is claimed, instead of
    # silently disabling retries or corrupting the claim on the failure path.
    policy = DeliveryRetryPolicy.from_settings()
    with transaction.atomic():
        if job_pk is not None:
            try:
                job = (
                    # Lock only the Job row; the Bot row is read-only here and
                    # must stay available to other subscribers of the bot.
                    Job.objects.select_for_update(skip_locked=True, of=("self",))
                    .select_related("bot")
                    .get(pk=job_pk)
                )
            except Job.DoesNotExist:
                logger.warning("telegram_deliver: job %d does not exist", job_pk)
                return
            if job.delivery_finished_at is not None:
                logger.debug(
                    "telegram_deliver: job %d already delivered, skipping", job_pk
                )
                return
            if not job.bot.credentials_confirmed:
                logger.warning(
                    "telegram_deliver: job %d skipped, bot %d has unconfirmed "
                    "credentials",
                    job_pk,
                    job.bot_id,
                )
                return
            if not Job.objects.filter(pk=job.pk).ready_for_delivery().exists():
                logger.warning(
                    "telegram_deliver: job %d is not ready for delivery", job_pk
                )
                return
        else:
            _recover_ack_cleanup_chains()
            stale_seconds = settings.Q2_DELIVERY_STALE_JOB_SECONDS
            stale_cutoff = timezone.now() - timedelta(seconds=stale_seconds)
            Job.objects.select_for_update(
                skip_locked=True, of=("self",)
            ).stale_delivery(stale_cutoff).update(
                delivery_started_at=None, updated_at=timezone.now()
            )

            # Delivery follows Job creation order, not processing completion
            # order: a later Job may have been processed earlier, but the
            # subscriber still receives responses in the order it sent input.
            # Jobs of a bot without a confirmed identity cannot be delivered:
            # its token may belong to another Telegram bot, or Telegram never
            # confirmed which bot it belongs to. They are excluded from
            # selection instead of being skipped after a claim, so they neither
            # take a claim nor keep other bots' Jobs from being found.
            next_job = (
                Job.objects.select_for_update(skip_locked=True, of=("self",))
                .ready_for_delivery()
                .filter(Bot.confirmed_credentials_q("bot__"))
                .select_related("bot")
                .order_by("created_at", "id")
                .first()
            )
            if not next_job:
                return
            job = next_job

        job.delivery_started_at = timezone.now()
        job.save(update_fields=["delivery_started_at", "updated_at"])

    try:
        token = job.bot.telegram_api_token
        chat_id = job.chat_id
        cursor = job.delivery_cursor or 0
        total = len(job.raw_output) if isinstance(job.raw_output, list) else 0
        if cursor > total:
            logger.warning(
                "Delivery: job %d cursor %d exceeds %d operation(s)",
                job.pk,
                cursor,
                total,
            )
        methods = outputs.restore_methods(job, cursor)
        logger.info(
            "Delivery: job %d — executing %d of %d operation(s) from cursor "
            "%d to chat %s",
            job.pk,
            len(methods),
            total,
            cursor,
            chat_id,
        )

        if methods:
            persist_cursor = sync_to_async(
                _persist_delivery_cursor,
                thread_sensitive=True,
            )

            async def _deliver(telegram_bot: TelegramBot) -> None:
                # One Bot session carries the whole remaining sequence. Every
                # operation, including a processing-error message, is subject
                # to the same exception policy: temporary errors retry,
                # everything else is terminal.
                for offset, method in enumerate(methods):
                    await telegram_bot(method)
                    # Persist progress after each confirmed API call and
                    # before the next operation. Sync ORM access runs in
                    # the Django thread through sync_to_async.
                    await persist_cursor(job.pk, cursor + offset + 1)

            run_bot(token, _deliver)
    except Exception as exc:
        # Read the persisted counter: a confirmed operation cleared it after the
        # Job instance was loaded, so the in-memory value may belong to a
        # previous operation and its spent retry budget.
        attempt_count = _stored_delivery_attempt_count(job.pk) + 1
        if is_transient_error(exc) and policy.should_retry(attempt_count):
            _schedule_transient_delivery_retry(job, exc, policy, attempt_count)
            # Handled: returning normally prevents the Q2 broker from
            # re-enqueueing the task immediately. The ONCE schedule owns the
            # next attempt.
            return
        logger.error(
            "Delivery: job %d failed: %s", job.pk, exc, exc_info=settings.DEBUG
        )
        _record_terminal_delivery_failure(job, exc, attempt_count)
        # A terminal failure ends this subscriber's delivery stage for the Job,
        # so later Jobs may proceed. A temporary failure above does not.
        transaction.on_commit(lambda: enqueue_next_delivery(job.pk))
        raise

    Job.objects.filter(pk=job.pk).update(
        delivery_finished_at=timezone.now(),
        delivery_error=None,
        delivery_attempt_count=0,
        delivery_next_retry_at=None,
        updated_at=timezone.now(),
    )
    logger.info("Delivery: job %d completed", job.pk)
    transaction.on_commit(lambda: enqueue_next_delivery(job.pk))


def _flush_due_buffer(buffer_pk: int) -> None:
    """Flush an intake buffer if its bot's debounce window has elapsed.

    Called from a Q2 ``Schedule.ONCE`` task scheduled by
    ``accept_telegram_message`` after every create/update. The buffer row is
    locked and re-read, so a message appended by a concurrent intake is seen
    before readiness is decided; a fresh buffer, an already flushed one, or a
    bot whose window grew in the meantime is left to the next schedule or the
    periodic safety backstop.
    """
    with transaction.atomic():
        buffer = (
            IntakeBuffer.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("bot")
            .filter(pk=buffer_pk, flushed_at__isnull=True)
            .first()
        )
        if buffer is None:
            return

        if not buffer.is_due(timezone.now()):
            return

        _flush_intake(buffer)


def telegram_flush_intake_buffers() -> None:
    """Flush due intake buffers into Job records.

    Safety backstop for the last open group. The primary flush happens
    immediately inside accept_telegram_message when a new message crosses the
    debounce boundary. This task catches any leftover open buffer that never
    saw a follow-up message. Candidates are selected with the same receive
    clock and per-bot window as intake, then each row is locked and re-read
    before its readiness is decided, so a concurrent append is never flushed
    early and every bot's own window is applied to its buffers.
    """
    now = timezone.now()
    candidates = [
        buffer.pk
        for buffer in IntakeBuffer.objects.filter(
            flushed_at__isnull=True
        ).select_related("bot")
        if buffer.is_due(now)
    ]
    for buffer_pk in candidates:
        with transaction.atomic():
            refetched = (
                IntakeBuffer.objects.select_for_update(skip_locked=True, of=("self",))
                .select_related("bot")
                .filter(pk=buffer_pk, flushed_at__isnull=True)
                .first()
            )
            if refetched is None:
                continue
            if not refetched.is_due(timezone.now()):
                continue
            _flush_intake(refetched)
