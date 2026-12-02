"""Tests for the transient delivery retry policy."""

from unittest.mock import patch

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from ..retry import (
    DEFAULT_BASE_SECONDS,
    DEFAULT_JITTER,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_SECONDS,
    DeliveryRetryPolicy,
    is_transient_error,
    retry_after_seconds,
)

_METHOD = SendMessage(chat_id=1, text="x")


def bad_request() -> TelegramBadRequest:
    """Return a permanent Telegram failure for classification tests."""
    return TelegramBadRequest(_METHOD, "bad request")


class TransientClassificationTests(SimpleTestCase):
    """Only documented temporary SDK exceptions are retried."""

    def test_retry_after_is_transient(self):
        error = TelegramRetryAfter(_METHOD, "flood", retry_after=12)

        self.assertTrue(is_transient_error(error))
        self.assertEqual(retry_after_seconds(error), 12.0)

    def test_network_error_is_transient(self):
        self.assertTrue(is_transient_error(TelegramNetworkError(_METHOD, "down")))
        self.assertIsNone(
            retry_after_seconds(TelegramNetworkError(_METHOD, "down")),
        )

    def test_server_error_is_transient(self):
        self.assertTrue(is_transient_error(TelegramServerError(_METHOD, "down")))

    def test_permanent_api_errors_are_not_transient(self):
        for error in (
            bad_request(),
            TelegramNotFound(_METHOD, "not found"),
            ValueError("restore failed"),
            RuntimeError("missing attachment"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertFalse(is_transient_error(error))
                self.assertIsNone(retry_after_seconds(error))


class RetryPolicySettingsTests(SimpleTestCase):
    """Settings are read with documented defaults and validated eagerly."""

    def test_defaults_are_used_when_settings_are_absent(self):
        policy = DeliveryRetryPolicy.from_settings()

        self.assertEqual(policy.max_retries, DEFAULT_MAX_RETRIES)
        self.assertEqual(policy.base_seconds, DEFAULT_BASE_SECONDS)
        self.assertEqual(policy.max_seconds, DEFAULT_MAX_SECONDS)
        self.assertEqual(policy.jitter, DEFAULT_JITTER)

    def test_values_come_from_settings(self):
        with self.settings(
            TELEGRAM_DELIVERY_MAX_RETRIES=2,
            TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=5,
            TELEGRAM_DELIVERY_RETRY_MAX_SECONDS=60,
            TELEGRAM_DELIVERY_RETRY_JITTER=0,
        ):
            policy = DeliveryRetryPolicy.from_settings()

        self.assertEqual(policy.max_retries, 2)
        self.assertEqual(policy.base_seconds, 5.0)
        self.assertEqual(policy.max_seconds, 60.0)
        self.assertEqual(policy.jitter, 0.0)

    def test_max_retries_must_be_an_integer(self):
        for value in (1.5, "5", None, True):
            with self.subTest(value=value):
                with self.settings(TELEGRAM_DELIVERY_MAX_RETRIES=value):
                    with self.assertRaisesRegex(
                        ImproperlyConfigured,
                        "TELEGRAM_DELIVERY_MAX_RETRIES",
                    ):
                        DeliveryRetryPolicy.from_settings()

    def test_max_retries_must_not_be_negative(self):
        with self.settings(TELEGRAM_DELIVERY_MAX_RETRIES=-1):
            with self.assertRaisesRegex(
                ImproperlyConfigured,
                "zero or greater",
            ):
                DeliveryRetryPolicy.from_settings()

    def test_second_settings_must_be_numbers(self):
        for name in (
            "TELEGRAM_DELIVERY_RETRY_BASE_SECONDS",
            "TELEGRAM_DELIVERY_RETRY_MAX_SECONDS",
        ):
            with self.subTest(name=name):
                with self.settings(**{name: "soon"}):
                    with self.assertRaisesRegex(ImproperlyConfigured, name):
                        DeliveryRetryPolicy.from_settings()

    def test_second_settings_must_be_positive_and_finite(self):
        for name in (
            "TELEGRAM_DELIVERY_RETRY_BASE_SECONDS",
            "TELEGRAM_DELIVERY_RETRY_MAX_SECONDS",
        ):
            for value in (0, -1, float("nan"), float("inf")):
                with self.subTest(name=name, value=value):
                    with self.settings(**{name: value}):
                        with self.assertRaisesRegex(
                            ImproperlyConfigured,
                            "greater than zero",
                        ):
                            DeliveryRetryPolicy.from_settings()

    def test_jitter_must_be_a_number_in_range(self):
        for value in ("0.2", None, True):
            with self.subTest(value=value):
                with self.settings(TELEGRAM_DELIVERY_RETRY_JITTER=value):
                    with self.assertRaisesRegex(
                        ImproperlyConfigured,
                        "TELEGRAM_DELIVERY_RETRY_JITTER",
                    ):
                        DeliveryRetryPolicy.from_settings()

        for value in (-0.1, 1.1, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.settings(TELEGRAM_DELIVERY_RETRY_JITTER=value):
                    with self.assertRaisesRegex(
                        ImproperlyConfigured,
                        "between 0 and 1",
                    ):
                        DeliveryRetryPolicy.from_settings()


class RetryBudgetTests(SimpleTestCase):
    """MAX_RETRIES counts retries after the initial attempt."""

    def test_zero_disables_retries(self):
        policy = DeliveryRetryPolicy(
            max_retries=0,
            base_seconds=30,
            max_seconds=600,
            jitter=0,
        )

        self.assertFalse(policy.should_retry(1))

    def test_budget_is_inclusive_of_max_retries(self):
        policy = DeliveryRetryPolicy(
            max_retries=5,
            base_seconds=30,
            max_seconds=600,
            jitter=0,
        )

        self.assertTrue(policy.should_retry(1))
        self.assertTrue(policy.should_retry(5))
        self.assertFalse(policy.should_retry(6))


class BackoffTests(SimpleTestCase):
    """Exponential backoff, jitter, cap, and Telegram retry_after."""

    def policy(self, **overrides) -> DeliveryRetryPolicy:
        values = {
            "max_retries": 5,
            "base_seconds": 30,
            "max_seconds": 600,
            "jitter": 0,
        }
        values.update(overrides)
        return DeliveryRetryPolicy(**values)

    def test_zero_jitter_gives_exact_exponential_delay(self):
        policy = self.policy()

        self.assertEqual(policy.delay_seconds(1), 30)
        self.assertEqual(policy.delay_seconds(2), 60)
        self.assertEqual(policy.delay_seconds(3), 120)

    def test_delay_is_capped_at_max_seconds(self):
        policy = self.policy()

        self.assertEqual(policy.delay_seconds(5), 480)
        self.assertEqual(policy.delay_seconds(6), 600)

    def test_jitter_is_added_within_the_configured_fraction(self):
        policy = self.policy(jitter=0.2)

        with patch(
            "django_telegram_q2.telegram.retry.random.uniform",
            return_value=12.0,
        ) as uniform:
            delay = policy.delay_seconds(1)

        uniform.assert_called_once_with(0, 6.0)
        self.assertEqual(delay, 42.0)

    def test_jitter_does_not_exceed_the_cap(self):
        policy = self.policy(jitter=0.2)

        with patch(
            "django_telegram_q2.telegram.retry.random.uniform",
            return_value=5000.0,
        ):
            delay = policy.delay_seconds(5)

        self.assertEqual(delay, 600)

    def test_retry_after_is_a_lower_bound_even_above_the_cap(self):
        policy = self.policy()

        self.assertEqual(policy.delay_seconds(1, retry_after=900), 900)

    def test_retry_after_does_not_shorten_the_backoff(self):
        policy = self.policy()

        self.assertEqual(policy.delay_seconds(3, retry_after=5), 120)

    def test_attempt_count_must_be_positive(self):
        with self.assertRaisesRegex(ValueError, "at least 1"):
            self.policy().delay_seconds(0)
