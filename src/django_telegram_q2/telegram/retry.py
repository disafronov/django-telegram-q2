"""Retry policy for transient Telegram delivery failures.

Only SDK exceptions that Telegram documents as temporary are retried. Error
text is never inspected: the exception type alone decides whether a failure is
temporary. Serialization, restoration, and attachment errors are ordinary
exceptions and therefore stay terminal.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

#: Exceptions that denote a temporary Telegram API or transport failure.
TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    TelegramRetryAfter,
    TelegramNetworkError,
    TelegramServerError,
)

DEFAULT_MAX_RETRIES = 5
DEFAULT_BASE_SECONDS = 30.0
DEFAULT_MAX_SECONDS = 600.0
DEFAULT_JITTER = 0.2


def is_transient_error(error: BaseException) -> bool:
    """Return whether *error* represents a temporary Telegram failure."""
    return isinstance(error, TRANSIENT_EXCEPTIONS)


def retry_after_seconds(error: BaseException) -> float | None:
    """Return Telegram's requested flood-control delay, if any."""
    if isinstance(error, TelegramRetryAfter):
        return float(error.retry_after)
    return None


def _setting_int(name: str, default: int) -> int:
    """Read a non-negative integer setting, rejecting bool and non-integers."""
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ImproperlyConfigured(f"{name} must be an integer, got {value!r}.")
    if value < 0:
        raise ImproperlyConfigured(f"{name} must be zero or greater, got {value!r}.")
    return value


def _setting_positive_seconds(name: str, default: float) -> float:
    """Read a finite, strictly positive number of seconds from settings."""
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImproperlyConfigured(f"{name} must be a number, got {value!r}.")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ImproperlyConfigured(
            f"{name} must be a finite number greater than zero, got {value!r}."
        )
    return number


def _setting_jitter(name: str, default: float) -> float:
    """Read a jitter fraction in the inclusive ``0..1`` range."""
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImproperlyConfigured(f"{name} must be a number, got {value!r}.")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ImproperlyConfigured(
            f"{name} must be a finite number between 0 and 1, got {value!r}."
        )
    return number


@dataclass(frozen=True)
class DeliveryRetryPolicy:
    """Exponential backoff with jitter for temporary delivery failures.

    ``max_retries`` counts retries after the initial delivery attempt, so a
    value of ``0`` disables automatic retries entirely.
    """

    max_retries: int
    base_seconds: float
    max_seconds: float
    jitter: float

    @classmethod
    def from_settings(cls) -> "DeliveryRetryPolicy":
        """Build the policy from Django settings, validating every value."""
        return cls(
            max_retries=_setting_int(
                "TELEGRAM_DELIVERY_MAX_RETRIES",
                DEFAULT_MAX_RETRIES,
            ),
            base_seconds=_setting_positive_seconds(
                "TELEGRAM_DELIVERY_RETRY_BASE_SECONDS",
                DEFAULT_BASE_SECONDS,
            ),
            max_seconds=_setting_positive_seconds(
                "TELEGRAM_DELIVERY_RETRY_MAX_SECONDS",
                DEFAULT_MAX_SECONDS,
            ),
            jitter=_setting_jitter(
                "TELEGRAM_DELIVERY_RETRY_JITTER",
                DEFAULT_JITTER,
            ),
        )

    def should_retry(self, attempt_count: int) -> bool:
        """Return whether another attempt is allowed after this many failures."""
        return attempt_count <= self.max_retries

    def delay_seconds(
        self,
        attempt_count: int,
        retry_after: float | None = None,
    ) -> float:
        """Compute the backoff delay after *attempt_count* failed attempts.

        The exponential part is always capped by ``max_seconds``. A Telegram
        ``retry_after`` is a lower bound on the final delay and may exceed that
        cap, because ignoring flood control would only extend the ban.
        """
        if attempt_count < 1:
            raise ValueError("attempt_count must be at least 1")

        # mypy types ``int ** int`` as Any; convert the exponential factor
        # explicitly so the arithmetic stays fully typed.
        factor = float(2 ** (attempt_count - 1))
        delay: float = min(self.max_seconds, self.base_seconds * factor)
        # Jitter only spreads retry load, so a non-cryptographic generator is
        # appropriate. The explicit annotation keeps the expression fully typed.
        jitter: float = random.uniform(0, delay * self.jitter)  # nosec B311
        delay = min(self.max_seconds, delay + jitter)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return delay
