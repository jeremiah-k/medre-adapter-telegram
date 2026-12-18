"""Network-free Telegram adapter used by configuration smoke tests."""

from datetime import UTC, datetime
from itertools import count

from medre.core.contracts import (
    AdapterContext,
    AdapterContract,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
)
from medre.core.events.canonical import CanonicalEvent, NativeRef
from medre.core.events.kinds import EventKind
from medre.core.rendering.renderer import RenderingResult

from .adapter import native_reply_id
from .config import SAMPLE_CHANNEL, parse_address
from .events import fake_event
from .profile import CAPABILITIES, VERSION


class FakeTelegramAdapter(AdapterContract):
    platform = "telegram"
    role = AdapterRole.PRESENTATION

    def __init__(self, adapter_id: str) -> None:
        super().__init__()
        self.adapter_id = adapter_id
        self._capabilities = CAPABILITIES
        self.ctx: AdapterContext | None = None
        # One allocator feeds both ingress (make_event) and delivery
        # (deliver) so this fake's own message IDs never collide and stay
        # unique positive decimals, reusable as reply targets.
        self._native_ids = count(1)

    async def start(self, ctx: AdapterContext) -> None:
        self.ctx = ctx
        self._mark_started(ctx)

    async def stop(self, timeout: float = 5.0) -> None:
        self.ctx = None

    async def health_check(self) -> AdapterInfo:
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            VERSION,
            CAPABILITIES,
            "healthy" if self.ctx else "unknown",
        )

    def make_event(
        self, *, text: str, event_kind: str, reply_to_native_id: str | None = None
    ) -> CanonicalEvent:
        if event_kind != EventKind.MESSAGE_TEXT:
            raise ValueError("the Telegram fake supports text messages")
        timestamp = self.ctx.clock() if self.ctx else datetime.now(UTC)
        reply = (
            NativeRef(self.adapter_id, SAMPLE_CHANNEL, reply_to_native_id)
            if reply_to_native_id is not None
            else None
        )
        return fake_event(
            self.adapter_id,
            text,
            timestamp,
            reply=reply,
            message_id=str(next(self._native_ids)),
        )

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        if not self.ctx:
            raise AdapterPermanentError("the Telegram fake is stopped")
        # Share the real adapter's reply-payload gate so both refuse the same
        # malformed reply payloads.
        native_reply_id(result.payload)
        chat, topic = parse_address(result.target_channel or SAMPLE_CHANNEL)
        return AdapterHandoffResult(
            native_message_id=str(next(self._native_ids)),
            native_channel_id=str(chat),
            native_thread_id=str(topic) if topic is not None else None,
            confirmation_level="remote_service",
        )
