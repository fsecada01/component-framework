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
from django.core.cache import cache
from django.test import RequestFactory
from fastapi import FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from flask import Flask
from flask import request as flask_request
from litestar import Litestar, WebSocket, websocket
from litestar.testing import TestClient as LitestarClient

from component_framework.adapters import django_websocket, fastapi_websocket, litestar_websocket
from component_framework.adapters import fastapi as fastapi_adapter
from component_framework.adapters import flask as flask_adapter
from component_framework.adapters import litestar as litestar_adapter
from component_framework.adapters.django_views import (
    CacheMixin,
    ComponentPageView,
    ComponentView,
    component_view,
)
from component_framework.adapters.django_websocket import (
    ComponentConsumer,
    DjangoWebSocketConnection,
    ScopeRequest,
    broadcast_component_update,
)
from component_framework.core import Component, Renderer, StreamingComponent
from component_framework.core.permissions import (
    BasePermission,
    DjangoModelPermission,
    IsAuthenticated,
    IsStaff,
    has_component_permission,
)
from component_framework.core.registry import ComponentRegistry
from component_framework.core.websocket import ComponentWebSocketManager, WebSocketConnection
from component_framework.templatetags.components import (
    component_js,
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
        return template_name + "".join(context["slots"].values())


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


class Middle(Component):
    template_name = "middle-content"

    def mount(self):
        super().mount()
        self.fill_slot("inner", Protected())


class Parent(StreamingComponent):
    """A public component with a protected child, directly and one level down."""

    template_name = "parent-content"

    def mount(self):
        super().mount()
        middle = Middle()
        middle.mount()
        self.fill_slot("direct", Protected())
        self.fill_slot("nested", middle)


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    reg = ComponentRegistry()
    reg.register("protected")(Protected)
    reg.register("protected_stream")(ProtectedStream)
    reg.register("public")(Public)
    reg.register("parent")(Parent)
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
            manager.subscribe(connection_id, "c1", "protected")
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

    @pytest.mark.parametrize("args", [(), (None,), ("protected",), ([],), ([Protected, None],)])
    async def test_push_update_requires_a_component_class(self, subscribed, args):
        manager, staff, member = subscribed
        with pytest.raises(TypeError):
            await manager.push_update("c1", "<p>x</p>", {}, *args)
        with pytest.raises(TypeError):
            await manager.broadcast_update("c1", {"html": "<p>x</p>"}, *args)
        with pytest.raises(TypeError):
            await broadcast_component_update("c1", "<p>x</p>", {}, *args)
        assert staff.sent == member.sent == []

    async def test_public_update_reaches_all(self, subscribed, monkeypatch):
        manager, staff, member = subscribed
        monkeypatch.setattr("component_framework.adapters.django_websocket.ws_manager", manager)
        await manager.push_public_update("c1", "<p>x</p>", {})
        await django_websocket.broadcast_public_component_update("c1", "<p>x</p>", {})
        assert len(staff.sent) == len(member.sent) == 2

    async def test_event_broadcast_reaches_only_subscribers_of_that_component(self, subscribed):
        manager, staff, member = subscribed
        await manager.handle_message(member, "member", component_event("public", broadcast=True))
        assert staff.sent == []
        assert len(member.sent) == 1  # the reply

    async def test_subscribe_message_names_the_component(self):
        manager = ComponentWebSocketManager()
        named, unnamed, left = FakeConnection(), FakeConnection(), FakeConnection()
        subscribe = {"type": "subscribe", "component_id": "c1"}
        for connection, connection_id, message in (
            (named, "named", {**subscribe, "component": "public"}),
            (unnamed, "unnamed", subscribe),
            (left, "left", {**subscribe, "component": "public"}),
        ):
            await manager.connect(connection, connection_id)
            await manager.handle_message(connection, connection_id, message)
            connection.sent.clear()
        await manager.handle_message(left, "left", {**subscribe, "type": "unsubscribe"})
        left.sent.clear()

        await manager.handle_message(named, "named", component_event("public", broadcast=True))
        assert [m["type"] for m in named.sent] == ["component_update"] * 2
        assert unnamed.sent == left.sent == []

    async def test_disconnect_removes_the_named_subscription(self, subscribed):
        manager, staff, _ = subscribed
        await manager.disconnect("staff")
        await manager.connect(staff, "staff")
        manager.subscribe("staff", "c1")
        await manager.broadcast_update("c1", {"html": "x"}, Protected)
        assert len(staff.sent) == 1
        staff.sent.clear()
        await manager.handle_message(staff, "staff", component_event("protected", broadcast=True))
        assert len(staff.sent) == 1  # the reply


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


class Truthy(BasePermission):
    def has_permission(self, request, component_cls):
        return "yes"


class AsyncGenerator(BasePermission):
    async def has_permission(self, request, component_cls):
        yield True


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

    @pytest.mark.parametrize(
        "permission",
        [MisnamedMethod, Raises, AsyncCheck, AsyncGenerator, Truthy, DjangoModelPermission],
    )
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


# ---------- Children in slots ----------


class TestSlots:
    """A child is rendered only when its own permissions allow the request."""

    ALLOWED = f"parent-content{CONTENT}middle-content{CONTENT}"
    DENIED = "parent-contentmiddle-content"

    @pytest.mark.parametrize("user", [None, "member"])
    def test_http_denied(self, http_client, user):
        response = http_client.post("/components/parent", json={}, headers=as_user(user))
        assert response.status_code == 200
        assert "parent-content" in response.text
        assert CONTENT not in response.text

    def test_http_allowed(self, http_client):
        response = http_client.post("/components/parent", json={}, headers=as_user("staff"))
        assert self.ALLOWED in response.text

    @pytest.mark.parametrize("make_client", [fastapi_client, litestar_client])
    def test_stream(self, make_client):
        url = "/components/parent/stream"
        assert CONTENT not in make_client().post(url, json={}).text
        allowed = make_client().post(url, json={}, headers=as_user("staff"))
        assert self.ALLOWED in allowed.text

    @pytest.mark.parametrize("make_view", [lambda: component_view, ComponentView.as_view])
    def test_django_views(self, make_view):
        for user, html in ((MEMBER, self.DENIED), (STAFF, self.ALLOWED)):
            request = RequestFactory().post("/", data="{}", content_type="application/json")
            request.user = user
            result = json.loads(make_view()(request, name="parent").content)
            assert result["html"] == html
            assert result["slots"]["direct"] == (CONTENT if user is STAFF else "")

    def test_render_tags_and_page_view(self):
        for user, html in ((MEMBER, self.DENIED), (STAFF, self.ALLOWED)):
            request = RequestFactory().get("/")
            request.user = user
            assert live_component({"request": request}, "parent") == html
            assert cotton_component({"request": request}, "parent") == html
            assert htmx_component({"request": request}, "parent")["html"] == html
            view = ComponentPageView()
            view.components = {"parent": {}}
            view.setup(request)
            assert view.get_context_data()["components"]["parent"]["html"] == html

    def test_without_a_request_the_child_is_denied(self):
        assert Parent().dispatch()["html"] == self.DENIED

    async def test_broadcast_skips_subscribers_who_may_not_see_a_rendered_child(self):
        manager = ComponentWebSocketManager()
        staff, member = FakeConnection(STAFF), FakeConnection(MEMBER)
        for connection, connection_id in ((staff, "staff"), (member, "member")):
            await manager.connect(connection, connection_id)
            manager.subscribe(connection_id, "c1", "parent")

        await manager.handle_message(staff, "staff", component_event("parent", broadcast=True))
        assert [m["html"] for m in staff.sent] == [self.ALLOWED] * 2
        assert member.sent == []

        staff.sent.clear()
        await manager.handle_message(member, "member", component_event("parent", broadcast=True))
        assert [m["html"] for m in staff.sent] == [self.DENIED]
        assert [m["html"] for m in member.sent] == [self.DENIED] * 2

    @pytest.mark.parametrize("as_list", [False, True])
    async def test_push_skips_subscribers_who_may_not_see_a_rendered_child(self, as_list):
        manager = ComponentWebSocketManager()
        staff, member = FakeConnection(STAFF), FakeConnection(MEMBER)
        for connection, connection_id in ((staff, "staff"), (member, "member")):
            await manager.connect(connection, connection_id)
            manager.subscribe(connection_id, "c1")

        component = Parent()
        component.permission_request = SimpleNamespace(user=STAFF)
        html = component.dispatch()["html"]
        assert html == self.ALLOWED
        source = [Parent, Protected] if as_list else component
        await manager.push_update("c1", html, {}, source)
        await manager.broadcast_update("c1", {"html": html}, source)
        assert [m["html"] for m in staff.sent] == [html] * 2
        assert member.sent == []

    async def test_push_of_a_component_with_a_denied_child_reaches_all(self):
        manager = ComponentWebSocketManager()
        member = FakeConnection(MEMBER)
        await manager.connect(member, "member")
        manager.subscribe("member", "c1")
        component = Parent()
        await manager.push_update("c1", component.dispatch()["html"], {}, component)
        assert [m["html"] for m in member.sent] == [self.DENIED]

    def test_result_with_a_protected_child_is_not_cached(self):
        class SharedView(CacheMixin, ComponentView):
            def get_cache_identity(self, request):
                return None

        cache.clear()
        for user, html in ((STAFF, self.ALLOWED), (MEMBER, self.DENIED), (STAFF, self.ALLOWED)):
            request = RequestFactory().post("/", data="{}", content_type="application/json")
            request.user = user
            result = json.loads(SharedView.as_view()(request, name="parent").content)
            assert result["html"] == html


def test_component_js_names_the_component():
    assert 'component: "public"' in component_js("c1", "public")
    assert "component: null" in component_js("c1")
