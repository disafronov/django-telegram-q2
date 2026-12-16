"""Synchronous bridge to aiogram for django-q2 task functions.

django-q2 runs task functions synchronously, while aiogram is async-only. Each
call creates a dedicated Bot with its own HTTP session, runs the coroutine in a
short-lived event loop, and closes the session before returning. No dispatcher,
background process, or persistent event loop is started.

``async_to_sync`` is used instead of ``asyncio.run`` so that
``sync_to_async(thread_sensitive=True)`` called from the coroutine executes in
the caller's thread. That keeps synchronous Django ORM work on the caller's
database connection while the event loop is running elsewhere.
"""

from collections.abc import Awaitable, Callable
from typing import TypeVar

from aiogram import Bot
from asgiref.sync import async_to_sync

T = TypeVar("T")


def run_bot(token: str, action: Callable[[Bot], Awaitable[T]]) -> T:
    """Run *action* with a Bot bound to *token* in a fresh event loop.

    The Bot's HTTP session is opened lazily by aiogram on the first request and
    closed when the async context manager exits, including on exceptions.
    """

    async def _run() -> T:
        async with Bot(token=token) as bot:
            return await action(bot)

    return async_to_sync(_run)()
