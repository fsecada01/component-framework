# Component permissions

A component that declares `permission_classes` is served only to requests that
every listed class allows:

```python
from component_framework.core import Component, IsStaff, registry


@registry.register("report")
class Report(Component):
    template_name = "report.html"
    permission_classes = [IsStaff]
```

The check runs before the component is created, on every path:

| Path | When denied |
|---|---|
| FastAPI, Litestar, Flask, and Django endpoints, including `/stream` | HTTP 403 |
| WebSocket `component_event` | `{"type": "error", "error": "Permission denied"}` |
| WebSocket broadcast or push of an update | That subscriber is skipped |
| Child component in a slot | The slot is an empty string |
| `{% live_component %}`, `{% cotton_component %}` | Renders nothing |
| `ComponentPageView` | The component is left out of `components` |

An empty `permission_classes`, the default, allows any request. Permissions are
per component class: use the event handler or `get_instance()` to check access
to a particular record.

## Supplying the user

The built-in classes read `request.user` and its `is_authenticated`,
`is_staff`, or `is_superuser` attribute. The framework does not authenticate
anyone, so the host app must set the user. If it is missing, or lacks the
attribute, access is denied.

| Host | `request` passed to the permission class | How to set the user |
|---|---|---|
| Django views | `HttpRequest` | `AuthenticationMiddleware` |
| Django render tags | `request` from the template context | The `request` context processor |
| Django Channels | An object with `user`, `session`, and `scope` | `AuthMiddlewareStack` around the `URLRouter` |
| FastAPI, HTTP and WebSocket | `Request` or `WebSocket` | Middleware that sets `scope["user"]`, such as Starlette's `AuthenticationMiddleware` |
| Litestar, HTTP and WebSocket | `Request` or `WebSocket` | Authentication middleware |
| Flask | `flask.request` | Set `request.user` in a `before_request` function |

In FastAPI a dependency can also set it:

```python
from fastapi import Depends, FastAPI, Request

from component_framework.adapters.fastapi import component_endpoint


async def current_user(request: Request):
    user = await load_user(request)  # your own lookup
    request.scope["user"] = user


app = FastAPI()
app.add_api_route(
    "/components/{name}",
    component_endpoint,
    methods=["POST"],
    dependencies=[Depends(current_user)],
)
```

A WebSocket keeps the user it connected with. Close the socket when that user
logs out or loses access.

## Custom permission classes

```python
from component_framework.core import BasePermission


class IsEditor(BasePermission):
    def has_permission(self, request, component_cls):
        return request.user.is_authenticated and request.user.role == "editor"
```

`has_permission` must be synchronous and return `True` to allow access. Any
other result denies it, including other truthy values. Access is also denied if
the class does not implement the method or if it raises. `DjangoModelPermission`
denies when the component has no `permission_required`.

## Children in slots

A child placed with `fill_slot()` or `compose()` is checked against the same
request as its parent when the slot is rendered. If you dispatch a component
yourself, set the request first, otherwise children that need a user are left
out:

```python
component = Dashboard()
component.permission_request = request
result = component.dispatch()
```

`CacheMixin` does not cache a component that has a child with
`permission_classes`. HTML that a component renders by calling a child's
`render()` or `dispatch()` itself is not checked.

On a WebSocket, slot children are checked in the event loop. With Django, a
check that queries the database there raises, so the child is left out.

## WebSocket updates

Any client can subscribe to any component id. What it receives depends on who
sends the update:

- **From the server:** `push_update()`, `broadcast_update()`, and
  `broadcast_component_update()` require `component_cls`, the component the
  HTML was rendered from, and skip subscribers it does not allow. If the
  component has slot children, pass the instance that rendered the HTML, or a
  list of its class and the children's classes. A class alone does not cover
  the children. For content
  anyone may see, `push_public_update()` and
  `broadcast_public_component_update()` send to every subscriber.
- **From another client,** through `"broadcast": true` on an event: only
  subscribers that named the same component receive it, and only if they may
  see it and every slot child in it. Name the component when subscribing:

```json
{"type": "subscribe", "component_id": "order-1", "component": "order"}
```

`{% component_js component_id "order" %}` sends that message.
