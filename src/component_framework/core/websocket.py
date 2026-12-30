"""WebSocket support for real-time component updates."""

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from typing import Any

from .component import Component, StateSerializer
from .permissions import has_component_permission
from .registry import registry

logger = logging.getLogger(__name__)

UpdateSource = Component | type[Component] | Sequence[type[Component]]
"""What an update was rendered from: the rendered component, its class, or a list of classes."""


def _source_classes(source: UpdateSource) -> list[type[Component]]:
    """Return every component class a subscriber must be allowed to access."""
    if isinstance(source, Component):
        rendered = [cls for cls, shown in source._slot_permissions.items() if shown]
        return [type(source), *rendered]
    given = source if isinstance(source, (list, tuple)) else [source]
    classes = [c for c in given if isinstance(c, type) and issubclass(c, Component)]
    if not classes or len(classes) != len(given):
        raise TypeError(
            "component_cls must be the component the update was rendered from: the "
            "instance, its class, or a list of classes. "
            "Use push_public_update() for an update anyone may receive."
        )
    return classes


class WebSocketConnection(ABC):
    """
    Abstract WebSocket connection.

    Subclasses set :attr:`request` to the object that identifies the caller.
    While it is None, permission classes that need a user deny access.
    """

    request: Any = None
    """Object passed to permission classes, which read ``request.user``."""

    async def has_permission(self, component_cls: type[Component]) -> bool:
        """Return True if this connection may access *component_cls*."""
        return has_component_permission(self.request, component_cls)

    @abstractmethod
    async def send(self, data: dict):
        """Send data to client."""
        raise NotImplementedError

    @abstractmethod
    async def receive(self) -> dict:
        """Receive data from client."""
        raise NotImplementedError

    @abstractmethod
    async def close(self):
        """Close connection."""
        raise NotImplementedError


class ComponentWebSocketManager:
    """
    Manages WebSocket connections for components.

    Handles:
    - Connection lifecycle
    - Message routing
    - Component updates
    - Broadcasting
    """

    def __init__(self):
        self.connections: dict[str, list[WebSocketConnection]] = {}
        self.component_subscribers: dict[str, set[str]] = {}
        # (component_id, component name) -> connections that named the component
        self.named_subscribers: dict[tuple[str, str], set[str]] = {}

    async def connect(self, connection: WebSocketConnection, connection_id: str):
        """Register new WebSocket connection."""
        if connection_id not in self.connections:
            self.connections[connection_id] = []
        self.connections[connection_id].append(connection)
        logger.info(f"WebSocket connected: {connection_id}")

    async def disconnect(self, connection_id: str):
        """Remove WebSocket connection."""
        if connection_id in self.connections:
            del self.connections[connection_id]

        # Clean up subscriptions
        for subscribers in (
            *self.component_subscribers.values(),
            *self.named_subscribers.values(),
        ):
            subscribers.discard(connection_id)

        logger.info(f"WebSocket disconnected: {connection_id}")

    def subscribe(self, connection_id: str, component_id: str, component_name: str | None = None):
        """
        Subscribe connection to component updates.

        A client's ``broadcast`` request reaches only subscribers that gave the
        registered name of the component it was sent for. Updates pushed by the
        server do not need the name.
        """
        if component_id not in self.component_subscribers:
            self.component_subscribers[component_id] = set()
        self.component_subscribers[component_id].add(connection_id)
        if component_name:
            self.named_subscribers.setdefault((component_id, component_name), set()).add(
                connection_id
            )
        logger.debug(f"Subscribed {connection_id} to component {component_id}")

    def unsubscribe(self, connection_id: str, component_id: str):
        """Unsubscribe connection from component updates."""
        if component_id in self.component_subscribers:
            self.component_subscribers[component_id].discard(connection_id)
        for (subscribed_id, _), subscribers in self.named_subscribers.items():
            if subscribed_id == component_id:
                subscribers.discard(connection_id)

    async def handle_message(
        self, connection: WebSocketConnection, connection_id: str, message: dict
    ):
        """
        Handle incoming WebSocket message.

        Message format:
        {
            "type": "component_event",
            "component": "component_name",
            "component_id": "component-123",
            "event": "event_name",
            "payload": {...},
            "state": "serialized_state"
        }
        """
        msg_type = message.get("type")

        if msg_type == "component_event":
            await self._handle_component_event(connection, connection_id, message)
        elif msg_type == "subscribe":
            component_id = message.get("component_id")
            if component_id:
                self.subscribe(connection_id, component_id, message.get("component"))
                await connection.send({"type": "subscribed", "component_id": component_id})
        elif msg_type == "unsubscribe":
            component_id = message.get("component_id")
            if component_id:
                self.unsubscribe(connection_id, component_id)
                await connection.send({"type": "unsubscribed", "component_id": component_id})
        else:
            logger.warning(f"Unknown message type: {msg_type}")

    async def _handle_component_event(
        self, connection: WebSocketConnection, connection_id: str, message: dict
    ):
        """Handle component event from WebSocket."""
        try:
            component_name: str = message.get("component", "")
            component_id: str | None = message.get("component_id")
            event: str | None = message.get("event")
            payload: dict = message.get("payload", {})
            state_str: str | dict | None = message.get("state")

            # Get component class
            component_cls = registry.get(component_name)
            if not component_cls:
                await connection.send(
                    {
                        "type": "error",
                        "error": f"Component '{component_name}' not found",
                    }
                )
                return

            # Check component-level permissions
            if not await connection.has_permission(component_cls):
                await connection.send({"type": "error", "error": "Permission denied"})
                return

            # Deserialize state (verified against the signing key when enabled)
            state = StateSerializer.load_untrusted(state_str)

            # Create and dispatch component (async to support async on_* handlers)
            params = {"component_id": component_id}
            component = component_cls(**params)
            component.permission_request = connection.request
            result = await component.async_dispatch(event=event, payload=payload, state=state)

            # Serialize state
            result["state"] = StateSerializer.serialize(result["state"])

            # Send update to requesting connection
            await connection.send({"type": "component_update", **result})

            # Broadcast to subscribers (optional)
            if message.get("broadcast", False) and component_id:
                # The client chose component_id, so deliver only to subscribers
                # that expect this component, and may see everything rendered.
                subscribers = self.named_subscribers.get((component_id, component_name), ())
                await self._deliver(subscribers, result, _source_classes(component))

        except Exception as e:
            logger.exception("Error handling component event")
            await connection.send({"type": "error", "error": str(e)})

    async def broadcast_update(self, component_id: str, update: dict, component_cls: UpdateSource):
        """
        Broadcast a component update to the subscribers allowed to see it.

        Args:
            component_id: Component to broadcast update for
            update: Update data (html, state, etc.)
            component_cls: The component the update was rendered from. Only
                connections its ``permission_classes`` allow receive it. When
                it has slot children, pass the rendered instance, or a list of
                its class and the children's classes, so that the children's
                permissions are checked too. A class alone covers only itself.

        Raises:
            TypeError: If *component_cls* is none of these.
        """
        classes = _source_classes(component_cls)
        subscribers = self.component_subscribers.get(component_id, ())
        await self._deliver(subscribers, update, classes)

    async def push_update(
        self, component_id: str, html: str, state: dict, component_cls: UpdateSource
    ):
        """
        Push a server-initiated update to the subscribers allowed to see it.

        Useful for external events (model updates, background jobs, etc.)

        *component_cls* is the component the update was rendered from: the
        instance, its class, or a list of classes. See :meth:`broadcast_update`.
        """
        await self.broadcast_update(
            component_id, self._pushed_update(component_id, html, state), component_cls
        )

    async def push_public_update(self, component_id: str, html: str, state: dict):
        """
        Push an update to **every** subscriber, with no permission check.

        Any client can subscribe to any component id, so use this only for
        content that anyone may see.
        """
        subscribers = self.component_subscribers.get(component_id, ())
        await self._deliver(subscribers, self._pushed_update(component_id, html, state), [])

    @staticmethod
    def _pushed_update(component_id: str, html: str, state: dict) -> dict:
        return {
            "component_id": component_id,
            "html": html,
            "state": StateSerializer.serialize(state),
        }

    async def _deliver(
        self,
        subscribers: Iterable[str],
        update: dict,
        component_classes: list[type[Component]],
    ) -> None:
        """Send *update* to the subscribers allowed to access every one of the classes."""
        message = {"type": "component_update", **update}
        tasks = []
        # Snapshots: permission checks may await while clients come and go.
        for connection_id in tuple(subscribers):
            for conn in tuple(self.connections.get(connection_id, ())):
                for component_cls in component_classes:
                    if not await conn.has_permission(component_cls):
                        break
                else:
                    tasks.append(conn.send(message))

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            logger.debug(f"Sent component update to {len(tasks)} connections")


# Global manager instance
ws_manager = ComponentWebSocketManager()
