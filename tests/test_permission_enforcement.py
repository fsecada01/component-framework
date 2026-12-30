"""``permission_classes`` are enforced by every adapter, through one shared check."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("django")
pytest.importorskip("fastapi")
pytest.importorskip("litestar")
pytest.importorskip("flask")

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from fastapi import FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from flask import Flask
from flask import request as flask_request
from litestar import Litestar, WebSocket, websocket
from litestar.testing import TestClient as LitestarClient

from component_framework.adapters import fastapi as fastapi_adapter
from component_framework.adapters import fastapi_websocket, litestar_websocket
from component_framework.adapters import flask as flask_adapter
from component_framework.adapters import litestar as litestar_adapter
from component_framework.adapters.django_views import ComponentPageView, component_view
from component_framework.adapters.django_websocket import (
    ComponentConsumer,
    DjangoWebSocketConnection,
    ScopeRequest,
)
from component_framework.core import Component, Renderer, StreamingComponent
from component_framework.core.permissions import (
    BasePermission,
    IsAuthenticated,
    IsStaff,
    has_component_permission,
)
from component_framework.core.registry import ComponentRegistry
from component_framework.core.websocket import ComponentWebSocketManager, WebSocketConnection
from component_framework.templatetags.components import (
    cotton_component,
    htmx_component,
    live_component,
)

CONTENT = "protected-content"
STAFF = SimpleNamespace(is_authenticated=True, is_staff=True)
MEMBER = SimpleNamespace(is_authenticated=True, is_staff=False)
USERS = {"staff": STAFF, "member": MEMBER, "anonymous": AnonymousUser()}


class MockRenderer(Renderer):
    def render(self, template_name: str, context: dict) -> str:
        return template_name


class Protected(Component):
    template_name = CONTENT
    permission_classes = [IsStaff]
    calls: list[str] = []

    def on_change(self):
        self.calls.append("change")


class ProtectedStream(StreamingComponent):
    template_name = CONTENT
    permission_classes = [IsStaff]


class Public(Component):
    template_name = "public-content"


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    reg = ComponentRegistry()
    reg.register("protected")(Protected)
    reg.register("protected_stream")(ProtectedStream)
    reg.register("public")(Public)
    for module in (
        "adapters.django_views",
        "adapters.fastapi",
        "adapters.litestar",
        "adapters.flask",
        "core.websocket",
        "templatetags.components",
    ):
        monkeypatch.setattr(f"component_framework.{module}.registry", reg)
    monkeypatch.setattr(Component, "renderer", MockRenderer())
    Protected.calls.clear()
    return reg


# ---------- Host apps: the user comes from an X-Test-User header ----------


def asgi_user_middleware(app):
    """Set ``scope["user"]`` as an auth middleware would; no header means no user."""

    async def run(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            name = dict(scope["headers"]).get(b"x-test-user")
            if name:
                scope["user"] = USERS[name.decode()]
        await app(scope, receive, send)

    return run


def fastapi_client():
    app = FastAPI()
    fastapi_adapter.create_component_routes(app)
    fastapi_websocket.create_websocket_route(app)
    app.add_middleware(asgi_user_middleware)
    return FastAPIClient(app)


def litestar_client():
    @websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        await litestar_websocket.component_websocket_endpoint(socket)

    return LitestarClient(
        Litestar(
            [litestar_adapter.component_endpoint, litestar_adapter.stream_component_endpoint, ws],
            middleware=[asgi_user_middleware],
        )
    )


class FlaskClient:
    """Flask's test client with the httpx-style calls used below."""

    def __init__(self):
        app = Flask(__name__)

        @app.before_request
        def set_user():
            if name := flask_request.headers.get("X-Test-User"):
                flask_request.user = USERS[name]

        flask_adapter.register_component_routes(app)
        self.client = app.test_client()

    def post(self, url, json=None, headers=None):
        return self.client.post(url, json=json, headers=headers)


HTTP_CLIENTS = {"fastapi": fastapi_client, "litestar": litestar_client, "flask": FlaskClient}


def as_user(name):
    return {"X-Test-User": name} if name else {}


@pytest.fixture(params=HTTP_CLIENTS)
def http_client(request):
    return HTTP_CLIENTS[request.param]()


class TestHttpAdapters:
    @pytest.mark.parametrize("user", [None, "anonymous", "member"])
    def test_denied(self, http_client, user):
        response = http_client.post(
            "/components/protected", json={"event": "change"}, headers=as_user(user)
        )
        assert response.status_code == 403
        assert CONTENT not in response.text
        assert Protected.calls == []

    def test_allowed(self, http_client):
        response = http_client.post(
            "/components/protected", json={"event": "change"}, headers=as_user("staff")
        )
        assert response.status_code == 200
        assert CONTENT in response.text
        assert Protected.calls == ["change"]

    def test_component_without_permissions_needs_no_user(self, http_client):
        assert http_client.post("/components/public", json={}).status_code == 200


@pytest.mark.parametrize("make_client", [fastapi_client, litestar_client])
class TestStreamEndpoints:
    def test_denied(self, make_client):
        response = make_client().post("/components/protected_stream/stream", json={})
        assert response.status_code == 403
        assert CONTENT not in response.text

    def test_allowed(self, make_client):
        response = make_client().post(
            "/components/protected_stream/stream", json={}, headers=as_user("staff")
        )
        assert response.status_code == 200
        assert CONTENT in response.text


def component_event(name, **extra):
    return {"type": "component_event", "component": name, "component_id": "c1", **extra}


@pytest.mark.parametrize("make_client", [fastapi_client, litestar_client])
class TestAsgiWebSockets:
    def exchange(self, make_client, user, message):
        with make_client().websocket_connect("/ws", headers=as_user(user)) as ws:
            assert ws.receive_json()["type"] == "connected"
            ws.send_json(message)
            return ws.receive_json()

    @pytest.mark.parametrize("user", [None, "anonymous", "member"])
    def test_denied(self, make_client, user):
        reply = self.exchange(make_client, user, component_event("protected", event="change"))
        assert reply == {"type": "error", "error": "Permission denied"}
        assert Protected.calls == []

    def test_allowed(self, make_client):
        reply = self.exchange(make_client, "staff", component_event("protected", event="change"))
        assert reply["html"] == CONTENT
        assert Protected.calls == ["change"]

    def test_component_without_permissions_needs_no_user(self, make_client):
        reply = self.exchange(make_client, None, component_event("public"))
        assert reply["html"] == "public-content"


class TestDjangoChannels:
    async def receive(self, scope, message):
        consumer = ComponentConsumer()
        consumer.scope = scope
        consumer.accept = AsyncMock()
        consumer.send = AsyncMock()
        await consumer.connect()
        await consumer.receive(text_data=json.dumps(message))
        await consumer.disconnect(1000)
        return json.loads(consumer.send.call_args.kwargs["text_data"])

    @pytest.mark.parametrize("scope", [{}, {"user": AnonymousUser()}, {"user": MEMBER}])
    async def test_denied(self, scope):
        reply = await self.receive(scope, component_event("protected", event="change"))
        assert reply == {"type": "error", "error": "Permission denied"}
        assert Protected.calls == []

    async def test_allowed(self):
        reply = await self.receive({"user": STAFF}, component_event("protected", event="change"))
        assert reply["html"] == CONTENT
        assert Protected.calls == ["change"]

    async def test_check_may_do_blocking_work(self):
        """The check runs outside the event loop, where Django permits queries."""
        from django.utils.asyncio import async_unsafe

        class Queries(BasePermission):
            @async_unsafe
            def has_permission(self, request, component_cls):
                return request.user is STAFF

        class Comp(Component):
            permission_classes = [Queries]

        connection = DjangoWebSocketConnection(SimpleNamespace(scope={"user": STAFF}))
        assert isinstance(connection.request, ScopeRequest)
        assert await connection.has_permission(Comp) is True


class FakeConnection(WebSocketConnection):
    def __init__(self, user=None):
        self.request = SimpleNamespace(user=user)
        self.sent: list[dict] = []

    async def send(self, data):
        self.sent.append(data)

    async def receive(self):
        raise NotImplementedError

    async def close(self):
        pass


class TestBroadcast:
    @pytest.fixture
    async def subscribed(self):
        manager = ComponentWebSocketManager()
        staff, member = FakeConnection(STAFF), FakeConnection(MEMBER)
        for connection, connection_id in ((staff, "staff"), (member, "member")):
            await manager.connect(connection, connection_id)
            manager.subscribe(connection_id, "c1")
        return manager, staff, member

    async def test_event_broadcast_reaches_only_permitted_subscribers(self, subscribed):
        manager, staff, member = subscribed
        await manager.handle_message(staff, "staff", component_event("protected", broadcast=True))
        assert [m["type"] for m in staff.sent] == ["component_update"] * 2
        assert member.sent == []

    async def test_push_update_with_component_class_is_filtered(self, subscribed):
        manager, staff, member = subscribed
        await manager.push_update("c1", "<p>x</p>", {}, component_cls=Protected)
        assert len(staff.sent) == 1
        assert member.sent == []

    async def test_push_update_without_component_class_reaches_all(self, subscribed):
        manager, staff, member = subscribed
        await manager.push_update("c1", "<p>x</p>", {})
        assert len(staff.sent) == len(member.sent) == 1


class TestServerSideRendering:
    def page(self, user):
        request = RequestFactory().get("/")
        request.user = user
        view = ComponentPageView()
        view.components = {"protected": {}, "public": {}}
        view.setup(request)
        return view.get_context_data()["components"]

    def test_page_view_omits_denied_component(self):
        assert set(self.page(AnonymousUser())) == {"public"}
        assert set(self.page(STAFF)) == {"public", "protected"}

    @pytest.mark.parametrize("tag", [live_component, cotton_component])
    def test_render_tags(self, tag):
        assert tag({}, "protected") == ""
        assert tag({"request": SimpleNamespace(user=MEMBER)}, "protected") == ""
        assert tag({"request": SimpleNamespace(user=STAFF)}, "protected") == CONTENT
        assert tag({}, "public") == "public-content"

    def test_htmx_tag(self):
        assert htmx_component({}, "protected") == {"error": "Permission denied"}
        allowed = htmx_component({"request": SimpleNamespace(user=STAFF)}, "protected")
        assert allowed["html"] == CONTENT


# ---------- The shared check fails closed ----------


class MisnamedMethod(BasePermission):
    def has_permision(self, request, component_cls):
        return True


class Raises(BasePermission):
    def has_permission(self, request, component_cls):
        raise RuntimeError("backend unavailable")


class AsyncCheck(BasePermission):
    async def has_permission(self, request, component_cls):
        return True


class TestSharedCheck:
    def test_base_permission_is_abstract(self):
        with pytest.raises(TypeError):
            BasePermission()

    @pytest.mark.parametrize("permission", [MisnamedMethod, Raises, AsyncCheck])
    def test_unusable_permission_denies(self, permission):
        class Comp(Component):
            permission_classes = [permission]

        assert has_component_permission(SimpleNamespace(user=STAFF), Comp) is False

    def test_every_class_must_allow(self):
        class Comp(Component):
            permission_classes = [IsAuthenticated, IsStaff]

        assert has_component_permission(SimpleNamespace(user=STAFF), Comp) is True
        assert has_component_permission(SimpleNamespace(user=MEMBER), Comp) is False

    def test_django_view_denies_unusable_permission(self, registry):
        @registry.register("misnamed")
        class Comp(Component):
            template_name = CONTENT
            permission_classes = [MisnamedMethod]

        request = RequestFactory().post("/", data="{}", content_type="application/json")
        assert component_view(request, "misnamed").status_code == 403
