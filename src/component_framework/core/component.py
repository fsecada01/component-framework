"""Core component base class with lifecycle management."""

import inspect
import json
import logging
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import uuid4

from .permissions import has_component_permission

if TYPE_CHECKING:
    from .permissions import BasePermission

logger = logging.getLogger(__name__)


class ComponentError(Exception):
    """Base exception for component errors."""

    pass


class EventNotFoundError(ComponentError):
    """Raised when an event handler is not found."""

    pass


class Component:
    """
    Base component class with lifecycle management.

    Lifecycle:
        1. __init__(**params)
        2. mount() OR hydrate(state)
        3. handle_event(event, payload)
        4. before_render()
        5. render()
        6. dehydrate()

    Slots:
        Components can declare named slots via the ``slots`` class variable.
        Child components are assigned to slots with ``fill_slot()`` and their
        rendered HTML is available in the template context under ``slots``.
        A child whose ``permission_classes`` deny the request renders as ``""``.
    """

    template_name: str | None = None
    renderer = None
    permission_classes: ClassVar[list[type["BasePermission"]]] = []
    permission_request: Any = None
    """Request that slot children are checked against. The bundled adapters set it.

    Set it before ``dispatch()`` when calling a component directly. While it is
    None, children whose permission classes need a user are not rendered.
    """
    slots: ClassVar[list[str]] = []
    """Slot names this component accepts. Empty list means *any* slot name is accepted."""
    locked_fields: ClassVar[frozenset[str] | list[str] | tuple[str, ...]] = frozenset()
    """Server-trusted top-level state fields the client must never influence.

    Locked fields are excluded from :meth:`dehydrate` (they never reach the
    client) and stripped from inbound state in :meth:`hydrate` (a replayed or
    forged value is ignored, with a warning). Components must (re)establish
    locked values server-side on every request — in a ``hydrate()`` override,
    in ``before_render()``, or from server-supplied ``params``.
    See ``docs/LOCKED_FIELDS.md``.
    """

    def __init__(self, **params):
        self.params = params
        self.state: dict[str, Any] = {}
        self.errors: dict[str, str] = {}
        self.id = params.get("component_id") or self._generate_id()
        self._mounted = False
        self._slot_components: dict[str, Component] = {}
        # Child classes with permissions met while rendering: was one rendered?
        self._slot_permissions: dict[type[Component], bool] = {}

    # ---------- Lifecycle ----------

    def _generate_id(self) -> str:
        """Generate unique component ID."""
        return f"component-{uuid4().hex[:8]}"

    def mount(self):
        """Initialize component on first load. Override in subclasses."""
        self._mounted = True

    def hydrate(self, state: dict):
        """Restore component from serialized state.

        Fields declared in :attr:`locked_fields` are removed from *state*
        (in place, so ``hydrate()`` overrides that read the raw argument
        after ``super().hydrate()`` cannot see them either) and a warning is
        logged — locked fields are server-trusted and never accepted from
        the client.
        """
        self._strip_locked_fields(state)
        self.state.update(state)
        self._mounted = True

    def dehydrate(self) -> dict:
        """Serialize component state for persistence.

        Fields declared in :attr:`locked_fields` are excluded — they never
        round-trip through the client. ``self.state`` itself is untouched,
        so locked values remain available server-side for the rest of the
        request.
        """
        state = self.state.copy()
        for field in self._locked_field_set().intersection(state):
            del state[field]
        return state

    @classmethod
    def _locked_field_set(cls) -> frozenset[str]:
        """Return :attr:`locked_fields` normalized to a frozenset."""
        return frozenset(cls.locked_fields)

    def _strip_locked_fields(self, state: dict) -> None:
        """Remove locked fields from inbound client *state*, in place.

        Logs a warning naming the stripped fields (values are deliberately
        not logged). No-op when :attr:`locked_fields` is empty.
        """
        locked = self._locked_field_set()
        if not locked:
            return
        stripped = sorted(locked.intersection(state))
        if not stripped:
            return
        for field in stripped:
            del state[field]
        logger.warning(
            "Ignoring locked state field(s) %s in inbound client state for %s — "
            "locked fields are server-trusted and never accepted from the client.",
            stripped,
            self.__class__.__name__,
        )

    def before_render(self):
        """Called before rendering. Use for derived state computation."""
        pass

    # ---------- Slots / Composition ----------

    def fill_slot(self, slot_name: str, component: "Component") -> None:
        """
        Assign a child component to a named slot.

        If the component declares specific ``slots``, *slot_name* must be one of
        them.  If ``slots`` is empty (the default), any name is accepted
        (permissive mode).

        Args:
            slot_name: Target slot identifier.
            component: Child component instance to render in the slot.

        Raises:
            ComponentError: If *slot_name* is not in the declared ``slots`` list.
        """
        if self.slots and slot_name not in self.slots:
            raise ComponentError(f"Unknown slot '{slot_name}'. Available: {self.slots}")
        self._slot_components[slot_name] = component

    def render_slots(self) -> dict[str, str]:
        """
        Render all filled slot components.

        Each child's ``permission_classes`` are checked against
        :attr:`permission_request`, which is passed down to nested children.

        Returns:
            Dict mapping slot names to their rendered HTML strings, or to
            ``""`` for a child the request may not see.
        """
        rendered: dict[str, str] = {}
        for name, child in self._slot_components.items():
            if self.permission_request is not None:
                child.permission_request = self.permission_request
            child_cls = type(child)
            allowed = has_component_permission(child.permission_request, child_cls)
            if child_cls.permission_classes:
                self._note_slot_permission(child_cls, allowed)
            rendered[name] = child.render() if allowed else ""
            for nested_cls, was_rendered in child._slot_permissions.items():
                self._note_slot_permission(nested_cls, was_rendered)
        return rendered

    def _note_slot_permission(self, child_cls: type["Component"], rendered: bool) -> None:
        """Record that the output depends on *child_cls*'s permissions."""
        self._slot_permissions[child_cls] = rendered or self._slot_permissions.get(child_cls, False)

    # ---------- Optimistic UI ----------

    def get_optimistic_patch(self, event: str, payload: dict) -> dict | None:
        """
        Return the anticipated partial state dict for the given event and payload.

        When non-None, this patch is attached to the dispatch response under the
        ``optimistic`` key. Because it is delivered *alongside* the authoritative render,
        it does not by itself produce instant feedback — the full render overwrites the
        DOM in the same response cycle. It is exposed for inspection (e.g. the client's
        ``onUpdate`` callback) and for forward streaming support.

        For genuine instant feedback, use the client-side declarative prediction in
        ``component-client.js``: add ``data-optimistic='{...}'`` or
        ``data-optimistic-toggle="field"`` to the trigger element. The client applies that
        patch synchronously at click time and reconciles it with this server render.

        Override in subclasses to advertise the predicted state for specific events. Return
        None (the default) to omit the ``optimistic`` key for a given event.

        Args:
            event: The event name being dispatched (e.g., "increment").
            payload: The event payload dict.

        Returns:
            A partial state dict describing the anticipated state, or None to skip.

        Example::

            def get_optimistic_patch(self, event: str, payload: dict) -> dict | None:
                if event == "increment":
                    return {"count": self.state.get("count", 0) + payload.get("amount", 1)}
                return None
        """
        return None

    # ---------- Events ----------

    def _prepare_event(self, event: str, payload: dict) -> dict | None:
        """
        Hook run before an event handler on every path: sync, async, and streaming.

        Returns the keyword arguments for the handler, or None to skip it.
        """
        return payload

    def handle_event(self, event: str, payload: dict):
        """
        Route event to a **synchronous** handler method.

        For async handlers (``async def on_*``), use :meth:`async_handle_event`
        instead.  Calling this method with an async handler will raise
        :class:`ComponentError`.

        Args:
            event: Event name (e.g., "increment")
            payload: Event data

        Raises:
            EventNotFoundError: If handler not found
            ComponentError: If handler raises exception or is async
        """
        handler = getattr(self, f"on_{event}", None)

        if not handler:
            raise EventNotFoundError(f"No handler for event: {event}")

        if inspect.iscoroutinefunction(handler):
            raise ComponentError(
                f"Handler 'on_{event}' is async — use async_dispatch() or "
                "async_handle_event() instead of the sync variants."
            )

        try:
            kwargs = self._prepare_event(event, payload)
            if kwargs is not None:
                handler(**kwargs)
        except TypeError as e:
            raise ComponentError(f"Invalid payload for {event}: {e}") from e
        except Exception as e:
            logger.exception(f"Error handling {event} in {self.__class__.__name__}")
            raise ComponentError(f"Error handling {event}") from e

    async def async_handle_event(self, event: str, payload: dict):
        """
        Route event to handler, awaiting if the handler is async.

        Works with both ``def on_*`` and ``async def on_*`` handlers.

        Args:
            event: Event name (e.g., "increment")
            payload: Event data

        Raises:
            EventNotFoundError: If handler not found
            ComponentError: If handler raises exception
        """
        handler = getattr(self, f"on_{event}", None)

        if not handler:
            raise EventNotFoundError(f"No handler for event: {event}")

        try:
            kwargs = self._prepare_event(event, payload)
            if kwargs is not None:
                result = handler(**kwargs)
                if inspect.isawaitable(result):
                    await result
        except TypeError as e:
            raise ComponentError(f"Invalid payload for {event}: {e}") from e
        except Exception as e:
            logger.exception(f"Error handling {event} in {self.__class__.__name__}")
            raise ComponentError(f"Error handling {event}") from e

    # ---------- Rendering ----------

    def get_context(self) -> dict:
        """
        Build template context. Does not expose full component.

        Override to add custom context variables.
        The returned dict always includes a ``slots`` key containing the
        rendered HTML of any filled child components.
        """
        return {
            "state": self.state,
            "errors": self.errors,
            "component_id": self.id,
            "slots": self.render_slots(),
        }

    def render(self) -> str:
        """Render component to HTML."""
        if not self.renderer:
            raise ComponentError("No renderer configured")

        if not self.template_name:
            raise ComponentError("No template_name specified")

        self.before_render()

        return self.renderer.render(
            self.template_name,
            self.get_context(),
        )

    # ---------- Dispatch ----------

    def _prepare(self, state: dict | None) -> None:
        """Run the mount-or-hydrate step shared by ``resolve()`` and ``dispatch()``."""
        if state:
            self.hydrate(state)
        else:
            self.mount()

    def resolve(
        self,
        event: str | None = None,
        payload: dict | None = None,
        state: dict | None = None,
    ) -> dict:
        """
        Lightweight, state-only entry point: mount/hydrate + handle_event,
        **without** rendering.

        Use this when you need the resolved state to do further server-side
        work (e.g. a DB re-query driven by the new filter/page/sort value)
        before deciding what to render — the normal shape being "resolve
        state -> do expensive server-side work -> build the real render".
        ``dispatch()`` pays for a full template render whether or not the
        caller wants the HTML; ``resolve()`` stops right after
        :meth:`handle_event`.

        Note: because this returns *before* :meth:`render` runs, any state
        mutations a subclass makes in :meth:`before_render` are **not**
        reflected in the returned dict — that hook only ever runs as part of
        rendering. Call :meth:`render` yourself afterward if you need it.

        For components with ``async def on_*`` handlers, use
        :meth:`async_resolve` instead.

        Args:
            event: Event name to handle
            payload: Event data
            state: Serialized state to restore

        Returns:
            The resolved state dict (i.e. :meth:`dehydrate`'s output).
        """
        try:
            self._prepare(state)

            if event:
                self.handle_event(event, payload or {})

            return self.dehydrate()

        except Exception:
            logger.exception(f"Error in {self.__class__.__name__}.resolve()")
            raise

    async def async_resolve(
        self,
        event: str | None = None,
        payload: dict | None = None,
        state: dict | None = None,
    ) -> dict:
        """
        Async counterpart to :meth:`resolve`.

        Works with both sync and async event handlers, exactly like
        :meth:`async_dispatch` does relative to :meth:`dispatch`. See
        :meth:`resolve` for the rationale and the ``before_render`` caveat.

        Args:
            event: Event name to handle
            payload: Event data
            state: Serialized state to restore

        Returns:
            The resolved state dict (i.e. :meth:`dehydrate`'s output).
        """
        try:
            self._prepare(state)

            if event:
                await self.async_handle_event(event, payload or {})

            return self.dehydrate()

        except Exception:
            logger.exception(f"Error in {self.__class__.__name__}.async_resolve()")
            raise

    def dispatch(
        self,
        event: str | None = None,
        payload: dict | None = None,
        state: dict | None = None,
    ) -> dict:
        """
        Synchronous entry point for component execution.

        Internally this is :meth:`resolve`'s lifecycle (mount/hydrate +
        handle_event) followed by :meth:`render`. Use :meth:`resolve` instead
        when you only need the resolved state and want to skip the render.

        For components with ``async def on_*`` handlers, use
        :meth:`async_dispatch` instead.

        Args:
            event: Event name to handle
            payload: Event data
            state: Serialized state to restore

        Returns:
            Dict with 'html' and 'state' keys
        """
        try:
            self._prepare(state)

            if event:
                self.handle_event(event, payload or {})

            # Render
            html = self.render()

            return {
                "html": html,
                "state": self.dehydrate(),
                "component_id": self.id,
                "slots": self.render_slots(),
            }

        except Exception:
            logger.exception(f"Error in {self.__class__.__name__}.dispatch()")
            raise

    async def async_dispatch(
        self,
        event: str | None = None,
        payload: dict | None = None,
        state: dict | None = None,
    ) -> dict:
        """
        Async entry point for component execution.

        Works with both sync and async event handlers.  Use this from async
        adapters (FastAPI, Litestar, WebSocket) to support ``async def on_*``
        handlers. Internally this is :meth:`async_resolve`'s lifecycle
        (mount/hydrate + async_handle_event) followed by :meth:`render`. Use
        :meth:`async_resolve` instead when you only need the resolved state
        and want to skip the render.

        Args:
            event: Event name to handle
            payload: Event data
            state: Serialized state to restore

        Returns:
            Dict with 'html' and 'state' keys
        """
        try:
            self._prepare(state)

            if event:
                await self.async_handle_event(event, payload or {})

            # Render
            html = self.render()

            return {
                "html": html,
                "state": self.dehydrate(),
                "component_id": self.id,
                "slots": self.render_slots(),
            }

        except Exception:
            logger.exception(f"Error in {self.__class__.__name__}.async_dispatch()")
            raise


class StateSerializer:
    """Handles safe serialization/deserialization of component state.

    When state signing is enabled (see
    :class:`~component_framework.core.signing.StateSigner`), outbound state is
    HMAC-signed into a ``cfs1`` token and inbound state MUST be a valid signed
    token — plain JSON strings and raw dicts from the client are rejected with
    :class:`~component_framework.core.signing.CorruptStateError`. When signing
    is disabled, legacy plain-JSON behavior applies (with a one-time warning).

    Class attributes:
        warn_bytes: Emit a warning when serialised state exceeds this size
            (default 64 KB).  Set to ``0`` to disable warnings.
        max_bytes: Raise :class:`ComponentError` when serialised state exceeds
            this size (default 512 KB).  Set to ``0`` to disable the hard limit.
    """

    warn_bytes: int = 64 * 1024  # 64 KB
    max_bytes: int = 512 * 1024  # 512 KB

    @staticmethod
    def serialize(state: dict) -> str:
        """Serialize state to a JSON string, signing it when enabled.

        Emits a warning if the raw JSON exceeds :attr:`warn_bytes` and raises
        :class:`ComponentError` if it exceeds :attr:`max_bytes` (size guards
        always operate on the unsigned JSON).
        """
        # Local import: signing imports ComponentError from this module.
        from .signing import StateSigner

        serialized = json.dumps(state, default=str)
        size = len(serialized)

        if StateSerializer.max_bytes and size > StateSerializer.max_bytes:
            raise ComponentError(
                f"Component state is {size:,} bytes "
                f"(hard limit: {StateSerializer.max_bytes:,}). "
                "Move large data out of state — store IDs/keys instead of "
                "full objects, or use server-side caching."
            )

        if StateSerializer.warn_bytes and size > StateSerializer.warn_bytes:
            logger.warning(
                "Component state is %s bytes (threshold: %s). "
                "Consider moving large data out of state.",
                f"{size:,}",
                f"{StateSerializer.warn_bytes:,}",
            )

        if StateSigner.enabled():
            return StateSigner.sign(serialized)

        StateSigner.warn_unsigned_once()
        return serialized

    @staticmethod
    def deserialize(data: str) -> dict:
        """Deserialize state from a JSON string or signed ``cfs1`` token.

        When signing is enabled, *data* must be a valid signed token;
        anything else raises
        :class:`~component_framework.core.signing.CorruptStateError`.
        """
        from .signing import CorruptStateError, StateSigner

        if not data:
            return {}

        if StateSigner.enabled():
            payload = StateSigner.verify(data)
            try:
                parsed = json.loads(payload)
            except (json.JSONDecodeError, ValueError) as e:
                raise CorruptStateError("Signed state payload is not valid JSON") from e
            if not isinstance(parsed, dict):
                raise CorruptStateError("Signed state payload is not a JSON object")
            return parsed

        return json.loads(data)

    @classmethod
    def load_untrusted(cls, raw: "str | dict | None") -> dict | None:
        """Single inbound entry point for client-supplied state.

        Adapters MUST route all inbound state through this method so that raw
        dicts cannot bypass signature verification.

        Args:
            raw: Client-supplied state — a signed token, a JSON string, a raw
                dict (legacy clients only), or None/empty.

        Returns:
            The state dict, or None when *raw* is empty/absent.

        Raises:
            CorruptStateError: When signing is enabled and *raw* is not a
                valid signed token (including raw dicts and plain JSON).
            json.JSONDecodeError: When signing is disabled and *raw* is an
                invalid JSON string (legacy behavior).
        """
        from .signing import CorruptStateError, StateSigner

        if not raw:
            return None

        if StateSigner.enabled():
            if not isinstance(raw, str):
                raise CorruptStateError(
                    "State signing is enabled: state must be a signed token "
                    f"string, got {type(raw).__name__}"
                )
            return cls.deserialize(raw)

        # Legacy (unsigned) behavior: dicts pass through, strings are parsed.
        if isinstance(raw, dict):
            return raw
        return cls.deserialize(raw)
