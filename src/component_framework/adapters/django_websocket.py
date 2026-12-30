"""Django Channels WebSocket adapter."""

import json
import logging
from uuid import uuid4

try:
    from channels.db import database_sync_to_async
    from channels.generic.websocket import AsyncWebsocketConsumer
except ImportError as e:
    from . import _require_extra

    raise _require_extra("channels", "django") from e

from ..core import Component, has_component_permission
from ..core.websocket import UpdateSource, WebSocketConnection, ws_manager

logger = logging.getLogger(__name__)


class ScopeRequest:
    """Minimal request object giving permission classes the Channels scope's user."""

    def __init__(self, scope: dict):
        self.scope = scope
        self.user = scope.get("user")
        self.session = scope.get("session")


class DjangoWebSocketConnection(WebSocketConnection):
    """Django Channels WebSocket connection wrapper."""

    def __init__(self, consumer: "ComponentConsumer"):
        self.consumer = consumer
        self.request = ScopeRequest(getattr(consumer, "scope", None) or {})

    async def has_permission(self, component_cls: type[Component]) -> bool:
        """Run the check in a worker thread, because it may query the database."""
        if not component_cls.permission_classes:
            return True
        return await database_sync_to_async(has_component_permission)(self.request, component_cls)

    async def send(self, data: dict):
        """Send JSON data to client."""
        await self.consumer.send(text_data=json.dumps(data))

    async def receive(self) -> dict:
        """Receive is handled by consumer, not used directly."""
        raise NotImplementedError("Receive handled by consumer")

    async def close(self):
        """Close WebSocket connection."""
        await self.consumer.close()


class ComponentConsumer(AsyncWebsocketConsumer):
    """
    Django Channels consumer for component WebSocket.

    Usage in routing.py:
        from channels.routing import ProtocolTypeRouter, URLRouter
        from django.urls import path
        from component_framework.adapters.django_websocket import ComponentConsumer

        application = ProtocolTypeRouter({
            "websocket": URLRouter([
                path("ws/", ComponentConsumer.as_asgi()),
            ]),
        })

    Wrap the ``URLRouter`` in ``channels.auth.AuthMiddlewareStack`` when any
    component declares ``permission_classes``. Without it the scope has no user
    and those components are denied.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection_id: str | None = None
        self.connection: DjangoWebSocketConnection | None = None

    async def connect(self):
        """Handle WebSocket connection."""
        # Accept connection
        await self.accept()

        # Generate connection ID
        self.connection_id = str(uuid4())
        self.connection = DjangoWebSocketConnection(self)

        # Register with manager
        await ws_manager.connect(self.connection, self.connection_id)

        # Send connection confirmation
        await self.send(
            text_data=json.dumps({"type": "connected", "connection_id": self.connection_id})
        )

        logger.info(f"WebSocket connected: {self.connection_id}")

    async def disconnect(self, close_code):  # type: ignore[override]
        """Handle WebSocket disconnection."""
        if self.connection_id:
            await ws_manager.disconnect(self.connection_id)
        logger.info(f"WebSocket disconnected: {self.connection_id}")

    async def receive(self, text_data=None, bytes_data=None):
        """Handle incoming WebSocket message."""
        if text_data is None:
            return
        try:
            data = json.loads(text_data)
            if self.connection is None or self.connection_id is None:
                return
            await ws_manager.handle_message(self.connection, self.connection_id, data)
        except json.JSONDecodeError:
            await self.send(text_data=json.dumps({"type": "error", "error": "Invalid JSON"}))
        except Exception as e:
            logger.exception("Error handling WebSocket message")
            await self.send(text_data=json.dumps({"type": "error", "error": str(e)}))


# Channel layer helpers for broadcasting
async def broadcast_component_update(
    component_id: str, html: str, state: dict, component_cls: UpdateSource
):
    """
    Broadcast component update via WebSocket manager.

    Can be called from anywhere (views, signals, tasks, etc.)

    Usage:
        from component_framework.adapters.django_websocket import broadcast_component_update

        # In a view or signal handler
        await broadcast_component_update(
            component_id="order-123",
            html=rendered_html,
            state={"status": "completed"},
            component_cls=OrderComponent,
        )

    Only subscribers that ``component_cls.permission_classes`` allow receive it.
    When the component has slot children, pass the rendered instance, or a list of
    its class and the children's classes, so that their permissions are checked too.
    """
    await ws_manager.push_update(component_id, html, state, component_cls)


async def broadcast_public_component_update(component_id: str, html: str, state: dict):
    """
    Broadcast an update to every subscriber, with no permission check.

    Use only for content that anyone may see.
    """
    await ws_manager.push_public_update(component_id, html, state)
