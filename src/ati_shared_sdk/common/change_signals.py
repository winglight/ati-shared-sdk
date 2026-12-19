"""Blocking change hints; durable domain logs remain the authority.

Open a cursor BEFORE reading a domain projection, then wait for hints. Redis
stream retention may coalesce/trim hints: every hint means replay the domain
log from its own cursor, never infer an effect from this transport. Producers
announce recovery on startup so a crash between SQL commit and notification
is repaired from their durable logs. Transport failures retry delivery of the
same hint, without periodically querying application state.

Consumers MUST handle ('runtime.resync', '*') before filtering by their own
topic/subject: replay their complete durable scope once. It indicates that a
trimmed hint (or the initial empty stream) cannot prove which scope changed.
"""

import asyncio
import logging

from .event_consumers import transport_failure

LOGGER = logging.getLogger(__name__)
RESYNC_TOPIC = 'runtime.resync'


class ChangeSignals:
    def __init__(self, redis, *, key='ati:runtime:changes', maxlen=10000, listen_keys=()):
        self.redis, self.key, self.maxlen = redis, key, maxlen
        # Additional streams are read-only for this consumer. Publishing
        # continues to use the domain's own stream.
        self._listen_keys = tuple(dict.fromkeys((key, *listen_keys)))
        self._pending = set()
        self._sender = None
        self._closed = False

    def notify(self, topic, subject='*'):
        if self._closed:
            raise RuntimeError('Change signal publisher is closed')
        self._pending.add((topic, subject))
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._send(), name='committed-change-delivery')

    async def _send(self):
        failures = 0
        while self._pending:
            hint = next(iter(self._pending))
            # Remove before awaiting so a concurrent commit for this key is
            # retained as a separate notification after the current send.
            self._pending.remove(hint)
            try:
                client = await self.redis.get_client()
                await client.xadd(self.key, {'topic': hint[0], 'subject': hint[1]},
                                  maxlen=self.maxlen, approximate=True)
                failures = 0
            except asyncio.CancelledError:
                self._pending.add(hint)
                raise
            except Exception as exc:
                self._pending.add(hint)
                if not transport_failure(exc):
                    LOGGER.exception('Committed change delivery rejected; retaining hints until the next source change')
                    return
                LOGGER.warning('Committed change delivery awaiting transport recovery', exc_info=True)
                await asyncio.sleep(min(30, 0.5 * 2 ** min(failures, 6)))
                failures += 1

    async def open(self):
        client = await self.redis.get_client()
        positions = {}
        for key in self._listen_keys:
            head = await client.xrevrange(key, count=1)
            positions[key] = head[0][0] if head else '0-0'
        return ChangeCursor(self, positions)

    async def close(self):
        self._closed = True
        if self._sender is not None:
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)


class ChangeCursor:
    def __init__(self, signals, positions):
        self.signals, self.positions = signals, positions

    async def wait(self):
        blocking_client = getattr(self.signals.redis, 'get_blocking_client', None)
        client = await (blocking_client() if blocking_client is not None else self.signals.redis.get_client())
        # BLOCK 0 is a server-side indefinite wait, not a timed empty read.
        pages = await client.xread(self.positions, count=100, block=0)
        hints = []
        resync = False
        for stream, entries in pages:
            key = self._text(stream)
            previous = self.positions[key]
            for position, fields in entries:
                self.positions[key] = position
                try:
                    fields = {self._text(k): self._text(v) for k, v in fields.items()}
                    topic, subject = fields.get('topic'), fields.get('subject')
                    if not isinstance(topic, str) or not topic or not isinstance(subject, str) or not subject:
                        raise ValueError('Invalid change scope')
                except (ValueError, TypeError, AttributeError):
                    # Repair once for this pushed entry; keep the same cursor so
                    # malformed source data cannot create a reconnect/replay loop.
                    hints.append((RESYNC_TOPIC, '*'))
                    continue
                hints.append((topic, subject))
            if not entries:
                continue
            # A slow consumer may have lost the only hint for its topic or
            # subject when the shared stream was trimmed. Merely filtering
            # the retained hints could strand durable financial work forever.
            # Check only after a pushed batch; an idle XREAD stays blocked.
            retained = [] if self._text(previous) == '0-0' else await client.xrange(
                key, min=previous, max=previous, count=1)
            resync |= not retained
        if resync:
            hints.insert(0, (RESYNC_TOPIC, '*'))
        return hints

    @staticmethod
    def _text(value):
        return value.decode() if isinstance(value, bytes) else value
