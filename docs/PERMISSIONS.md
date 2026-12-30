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
| WebSocket broadcast of a component event | That subscriber is skipped |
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

`has_permission` must be synchronous. Access is denied, and the reason logged,
if the class does not implement it, if it raises, or if it is `async`.

## Server-initiated updates

`push_update()` and `broadcast_component_update()` do not know which component
the HTML came from. Pass `component_cls` for a component with permissions,
otherwise every subscriber to that component id receives the update.
