"""Event-triggered durable work without scheduled state reads."""

import asyncio
from contextlib import asynccontextmanager

from .change_signals import RESYNC_TOPIC
from .event_consumers import transport_failure


def notifying_sessions(factory, signals):
    """Expose a publisher to domain code without intercepting SQL mutations.

    Domain repositories choose which committed effects warrant notifications.
    Nested financial operations reuse the same transaction/session and thus
    the same publisher. Merely executing an UPDATE never creates a hint.
    """
    if signals is None:
        return factory

    @asynccontextmanager
    async def sessions():
        async with factory() as session:
            previous = getattr(session, '_change_signals', None)
            session._change_signals = signals
            try:
                yield session
            finally:
                session._change_signals = previous
    return sessions


def notify_committed(session, topic, subject='*'):
    signals = getattr(session, '_change_signals', None)
    if signals is not None:
        session.after_commit(lambda: signals.notify(topic, subject))


async def run_change_worker(signals, process, *, topics, logger, registry_services=()):
    """Replay on startup/reconnect, then work only on relevant pushed changes.

    ``process(None)`` replays a complete durable scope once; a set of subjects
    restricts a normal notification. A failed business operation waits for the
    next notification. Subscription failures reconnect on a bounded backoff;
    a peer's rejection cannot terminate this service's durable worker. An
    idle successful subscription stays blocked indefinitely.
    """
    if signals is None:
        raise RuntimeError('Durable workers require committed change notifications')
    topics, registry_services = frozenset(topics), frozenset(registry_services)

    async def apply(subjects):
        try:
            await process(subjects)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('Durable work awaits another committed source notification')

    failures = 0
    while True:
        try:
            changes = await signals.open()
            await apply(None)
            failures = 0
            while True:
                hints = await changes.wait()
                subjects = {subject for topic, subject in hints if topic in topics}
                if any(topic == RESYNC_TOPIC or topic == 'service.registry' and subject in registry_services
                       for topic, subject in hints):
                    subjects.add('*')
                if subjects:
                    await apply(None if '*' in subjects else subjects)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not transport_failure(exc):
                logger.exception('Change subscription rejected; retaining worker until subscription recovery')
            else:
                logger.exception('Change subscription disconnected; durable replay follows transport recovery')
            await asyncio.sleep(min(30, 0.5 * 2 ** min(failures, 6)))
            failures += 1
