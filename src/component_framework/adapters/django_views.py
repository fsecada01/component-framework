"""Django view adapters for component endpoints."""

import hashlib
import json
import logging
import warnings

try:
    from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
    from django.core.serializers.json import DjangoJSONEncoder
    from django.db.models import Model
    from django.http import HttpRequest, JsonResponse
    from django.utils.decorators import method_decorator
    from django.views import View
    from django.views.decorators.csrf import csrf_exempt
    from django.views.decorators.http import require_POST
    from django.views.generic import TemplateView
except ImportError as e:
    from . import _require_extra

    raise _require_extra("django", "django") from e

from ..core import Component, StateSerializer, has_component_permission, registry

logger = logging.getLogger(__name__)


@require_POST
def component_view(request: HttpRequest, name: str) -> JsonResponse:
    """
    Django view for component endpoints.

    POST /components/{name}/
    Body (JSON or form-data):
        - event: Event name
        - payload: Event data (JSON string)
        - state: Serialized state (JSON string)
        - params: Component parameters (JSON string)

    Returns:
        JSON response with html, state, and component_id
    """
    try:
        # Get component class
        component_cls = registry.get(name)
        if not component_cls:
            return JsonResponse({"error": f"Component '{name}' not found"}, status=404)

        # Check component-level permissions
        if not has_component_permission(request, component_cls):
            return JsonResponse({"error": "Permission denied"}, status=403)

        # Parse request data (supports both JSON and form-encoded)
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body)
            except json.JSONDecodeError as e:
                return JsonResponse({"error": f"Invalid JSON: {e}"}, status=400)
        else:
            data = {
                "event": request.POST.get("event"),
                "payload": request.POST.get("payload", "{}"),
                "state": request.POST.get("state"),
                "params": request.POST.get("params", "{}"),
            }

        # Extract parameters
        event = data.get("event")
        payload_str = data.get("payload", "{}")
        state_str = data.get("state")
        params_str = data.get("params", "{}")

        # Parse JSON strings
        try:
            payload = json.loads(payload_str) if isinstance(payload_str, str) else payload_str
            params = json.loads(params_str) if isinstance(params_str, str) else params_str
        except json.JSONDecodeError as e:
            return JsonResponse({"error": f"Invalid JSON in payload/params: {e}"}, status=400)

        # Deserialize state (verified against the signing key when enabled)
        try:
            state = StateSerializer.load_untrusted(state_str)
        except Exception as e:
            return JsonResponse({"error": f"Invalid state: {e}"}, status=400)

        # Compute optimistic patch BEFORE dispatch (uses pre-dispatch state).
        # Hydrate state so get_optimistic_patch can access current state values.
        optimistic_patch: dict | None = None
        if event:
            probe = component_cls(**params)
            if state:
                probe.hydrate(state)
            else:
                probe.mount()
            optimistic_patch = probe.get_optimistic_patch(event, payload or {})

        # Create and dispatch component
        component = component_cls(**params)
        component.permission_request = request
        result = component.dispatch(event=event, payload=payload, state=state)

        # Serialize state for response
        result["state"] = StateSerializer.serialize(result["state"])

        # Include optimistic patch if the component provided one
        if optimistic_patch is not None:
            result["optimistic"] = optimistic_patch

        return JsonResponse(result)

    except Exception:
        logger.exception(f"Error processing component '{name}'")
        return JsonResponse({"error": "Internal server error"}, status=500)


# CSRF-exempt version for HTMX requests (use with caution)
component_view_no_csrf = csrf_exempt(component_view)


def create_component_url_pattern():
    """
    Create URL pattern for component endpoint.

    Usage in urls.py:
        from component_framework.adapters.django_views import create_component_url_pattern

        urlpatterns = [
            create_component_url_pattern(),
        ]
    """
    from django.urls import path

    return path("components/<str:name>/", component_view, name="component_endpoint")


# ==================== Class-Based Views ====================


class ComponentView(View):
    """
    Class-based view for component endpoints.

    Usage:
        # urls.py
        from component_framework.adapters.django_views import ComponentView

        urlpatterns = [
            path("components/<str:name>/", ComponentView.as_view()),
        ]

    Or with custom configuration:
        class MyComponentView(ComponentView):
            http_method_names = ['post', 'get']  # Allow GET too

            def get_component_params(self, request, **kwargs):
                # Custom param extraction
                params = super().get_component_params(request, **kwargs)
                params['user_id'] = request.user.id
                return params
    """

    http_method_names = ["post"]

    def check_component_permissions(
        self, request: HttpRequest, component_cls: type[Component]
    ) -> JsonResponse | None:
        """
        Check component-level permission_classes.

        Returns a JsonResponse (403) if any permission class denies access,
        or None if all permissions are granted.
        """
        if not has_component_permission(request, component_cls):
            return JsonResponse({"error": "Permission denied"}, status=403)
        return None

    def post(self, request: HttpRequest, name: str, **kwargs) -> JsonResponse:
        """Handle POST request for component."""
        try:
            # Get component class
            component_cls = self.get_component_class(name)
            if not component_cls:
                return self.component_not_found(name)

            # Check component-level permissions
            perm_response = self.check_component_permissions(request, component_cls)
            if perm_response is not None:
                return perm_response

            # Parse request data
            data = self.parse_request_data(request)

            # Extract component parameters
            event = data.get("event")
            payload = self.parse_payload(data.get("payload", "{}"))
            state = self.parse_state(data.get("state"))
            params = self.parse_params(data.get("params", "{}"))

            # Add custom params
            params.update(self.get_component_params(request, **kwargs))

            # Compute optimistic patch BEFORE dispatch (uses pre-dispatch state).
            # A separate probe instance is used so the real dispatch starts clean.
            optimistic_patch: dict | None = None
            if event:
                probe = self.create_component(component_cls, params)
                if state:
                    probe.hydrate(state)
                else:
                    probe.mount()
                optimistic_patch = probe.get_optimistic_patch(event, payload)

            # Create and dispatch component
            component = self.create_component(component_cls, params)
            component.permission_request = request
            result = self.run_component(name, component, params, event, payload, state)

            # Post-process result
            result = self.post_process_result(result, component)

            # Attach optimistic patch if the component provided one
            if optimistic_patch is not None:
                result["optimistic"] = optimistic_patch

            return self.render_response(result)

        except Exception as e:
            return self.handle_error(e, name)

    def get_component_class(self, name: str) -> type[Component] | None:
        """Get component class from registry."""
        return registry.get(name)

    def parse_request_data(self, request: HttpRequest) -> dict:
        """Parse request data (JSON or form-encoded)."""
        if request.content_type == "application/json":
            try:
                return json.loads(request.body)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON: {e}")
        else:
            return {
                "event": request.POST.get("event"),
                "payload": request.POST.get("payload", "{}"),
                "state": request.POST.get("state"),
                "params": request.POST.get("params", "{}"),
            }

    def parse_payload(self, payload_str: str | dict) -> dict:
        """Parse payload JSON string."""
        if isinstance(payload_str, dict):
            return payload_str
        try:
            return json.loads(payload_str)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid payload JSON: {e}")

    def parse_state(self, state_raw: str | dict | None) -> dict | None:
        """Parse client-supplied state (signed token, JSON string, or dict).

        Routes through :meth:`StateSerializer.load_untrusted` so raw dicts
        cannot bypass signature verification when signing is enabled.
        """
        try:
            return StateSerializer.load_untrusted(state_raw)
        except Exception as e:
            raise ValueError(f"Invalid state: {e}")

    def parse_params(self, params_str: str | dict) -> dict:
        """Parse params JSON string."""
        if isinstance(params_str, dict):
            return params_str
        try:
            return json.loads(params_str)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid params JSON: {e}")

    def get_component_params(self, request: HttpRequest, **kwargs) -> dict:
        """
        Get additional component parameters.

        Override to inject custom parameters (user, session data, etc.)
        """
        return {}

    def create_component(self, component_cls: type[Component], params: dict) -> Component:
        """Create component instance."""
        return component_cls(**params)

    def run_component(
        self,
        name: str,
        component: Component,
        params: dict,
        event: str | None,
        payload: dict,
        state: dict | None,
    ) -> dict:
        """
        Return the component's result, before post-processing.

        Runs after the permission check, with the final params (including
        :meth:`get_component_params`). ``CacheMixin`` extends this step.
        """
        return self.dispatch_component(component, event, payload, state)

    def dispatch_component(
        self, component: Component, event: str | None, payload: dict, state: dict | None
    ) -> dict:
        """Dispatch component with event."""
        return component.dispatch(event=event, payload=payload, state=state)

    def post_process_result(self, result: dict, component: Component) -> dict:
        """Post-process component result. Override to add custom data."""
        result["state"] = StateSerializer.serialize(result["state"])
        return result

    def render_response(self, result: dict) -> JsonResponse:
        """Render JSON response."""
        return JsonResponse(result)

    def component_not_found(self, name: str) -> JsonResponse:
        """Handle component not found."""
        return JsonResponse({"error": f"Component '{name}' not found"}, status=404)

    def handle_error(self, error: Exception, name: str) -> JsonResponse:
        """Handle errors.

        Client input errors (bad JSON, tampered/corrupt state) map to 400;
        everything else maps to 500.
        """
        if isinstance(error, ValueError):
            logger.warning("Bad request for component '%s': %s", name, error)
            return JsonResponse({"error": str(error)}, status=400)
        logger.exception(f"Error processing component '{name}'")
        return JsonResponse({"error": "Internal server error"}, status=500)


class AuthenticatedComponentView(LoginRequiredMixin, ComponentView):
    """
    Component view that requires authentication.

    Returns a JSON 401 response (not a redirect) for unauthenticated requests,
    making it safe for HTMX/fetch consumers.

    Usage:
        urlpatterns = [
            path("components/<str:name>/", AuthenticatedComponentView.as_view()),
        ]
    """

    def handle_no_permission(self) -> JsonResponse:
        """Return JSON 401 instead of redirecting to login."""
        return JsonResponse({"error": "Authentication required"}, status=401)

    def get_component_params(self, request: HttpRequest, **kwargs) -> dict:
        """Add user to component params."""
        params = super().get_component_params(request, **kwargs)
        params["user"] = request.user  # type: ignore[unresolved-attribute]  # added by AuthenticationMiddleware
        params["user_id"] = request.user.id  # type: ignore[unresolved-attribute]  # added by AuthenticationMiddleware
        return params


class PermissionComponentView(PermissionRequiredMixin, ComponentView):
    """
    Component view with permission checking.

    Returns a JSON 403 response (not a redirect) when permission is denied,
    making it safe for HTMX/fetch consumers.

    Usage:
        class MyComponentView(PermissionComponentView):
            permission_required = 'app.change_model'

        # Or dynamic permissions:
        class MyComponentView(PermissionComponentView):
            def get_permission_required(self):
                # Check component-specific permissions
                component_name = self.kwargs.get('name')
                return f'app.use_{component_name}'
    """

    def handle_no_permission(self) -> JsonResponse:
        """Return JSON 403 instead of redirecting."""
        return JsonResponse({"error": "Permission denied"}, status=403)


@method_decorator(csrf_exempt, name="dispatch")
class CSRFExemptComponentView(ComponentView):
    """
    Component view with CSRF exemption.

    Use with caution! Only for HTMX/AJAX requests with alternative CSRF protection.

    Usage:
        urlpatterns = [
            path("api/components/<str:name>/", CSRFExemptComponentView.as_view()),
        ]
    """

    pass


class SingleComponentView(ComponentView):
    """
    View for a single, specific component.

    Usage:
        class CounterView(SingleComponentView):
            component_name = "counter"

        urlpatterns = [
            path("counter/", CounterView.as_view()),
        ]
    """

    component_name: str | None = None

    def post(self, request: HttpRequest, **kwargs) -> JsonResponse:  # type: ignore[override]
        """Override to use fixed component name."""
        if not self.component_name:
            raise ValueError("component_name must be set")
        return super().post(request, self.component_name, **kwargs)


class ComponentPageView(TemplateView):
    """
    Template view that renders a page with components.

    A component whose ``permission_classes`` deny the request is left out of
    ``components`` in the template context.

    Usage:
        class MyPageView(ComponentPageView):
            template_name = "my_page.html"
            components = {
                "counter": {"initial": 5},
                "form": {"user_id": 123},
            }

            def get_component_params(self, component_name):
                # Override to add dynamic params
                params = super().get_component_params(component_name)
                if component_name == "form":
                    params["user_id"] = self.request.user.id
                return params
    """

    components: dict[str, dict] = {}

    def get_context_data(self, **kwargs):
        """Add component rendering to context."""
        context = super().get_context_data(**kwargs)
        context["components"] = {}

        for component_name, params in self.get_components().items():
            component_cls = registry.get(component_name)
            if component_cls and has_component_permission(self.request, component_cls):
                # Add custom params
                params = self.get_component_params(component_name, params)

                # Render component
                component = component_cls(**params)
                component.permission_request = self.request
                result = component.dispatch()
                context["components"][component_name] = result

        return context

    def get_components(self) -> dict[str, dict]:
        """Get components to render. Override for dynamic components."""
        return self.components

    def get_component_params(self, component_name: str, params: dict) -> dict:
        """Get parameters for a specific component. Override to add custom params."""
        return params.copy()


# ==================== Mixins ====================


class _CacheKeyEncoder(DjangoJSONEncoder):
    """Encode params for a cache key; raise if a value has no stable identity."""

    def default(self, o):
        if isinstance(o, Model):
            if o.pk is None or o._state.adding:
                raise TypeError("Unsaved model instances cannot be part of a cache key")
            return [o._meta.label_lower, str(o.pk)]
        if getattr(o, "is_anonymous", False) is True:
            return "anonymous"
        return super().default(o)


class CacheMixin:
    """
    Mixin to add caching to component responses via Django's cache framework.

    Caches the result of component dispatches (mount/hydrate only). On
    subsequent requests by the same user with the same component name, params,
    and state, the cached result is used without re-dispatching the component.

    The cache is consulted only after the component's ``permission_classes``
    have been checked, on every request.

    Cache bypass rules:
    - **Event requests** (requests that carry an ``event`` field) are never
      served from or written to the cache. Events mutate component state, so
      caching them would cause stale state to be returned on the next request.
    - **Failed requests** are not stored in the cache. Errors, 404s, and
      permission denials must always go through the full request cycle.
    - **Params without a stable identity** (arbitrary objects, unsaved model
      instances) cannot be turned into a key, so the request is not cached.
    - **Slot children with ``permission_classes``** are checked on every
      request, so a component that has any is not cached.

    Attributes:
        cache_timeout: Cache TTL in seconds. Defaults to 60.

    Customising the cache key:
        Override ``get_cache_key`` to produce application-specific keys.
        ``params`` includes the values added by ``get_component_params``::

            class MyComponentView(CacheMixin, ComponentView):
                cache_timeout = 300  # 5 minutes

                def get_cache_key(self, name, params, state):
                    return f"component:{name}:{params.get('id')}"

        Entries are kept separate per authenticated user whatever the key is.
        Override ``get_cache_identity`` to change that. Anything else the
        output depends on (tenant, language) must be in the params or the key.

    MRO note:
        Always place ``CacheMixin`` *before* ``ComponentView`` (or a subclass
        of it) in the class bases. In the other order nothing is cached, and a
        ``RuntimeWarning`` is issued when the class is defined::

            class CachedView(CacheMixin, ComponentView):
                pass
    """

    cache_timeout: int = 60

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        mro = cls.__mro__
        if ComponentView in mro and mro.index(ComponentView) < mro.index(CacheMixin):
            warnings.warn(
                f"{cls.__name__} caches nothing: list CacheMixin before the "
                "ComponentView class in its bases.",
                RuntimeWarning,
                stacklevel=2,
            )

    def get_cache_key(self, name: str, params: dict, state: dict | None) -> str:
        """Generate cache key. Override for custom keys."""
        key_data = json.dumps([name, params, state or {}], sort_keys=True, cls=_CacheKeyEncoder)
        return f"component:{hashlib.sha256(key_data.encode()).hexdigest()}"

    def get_cache_identity(self, request: HttpRequest) -> str | None:
        """
        Return the identity a cached result belongs to, or None for a shared one.

        Defaults to the authenticated user's type and primary key. Anonymous
        requests share entries. Override to return None only when the output is the same
        for every user allowed to see the component.
        """
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        pk = getattr(user, "pk", None)
        if pk is None:
            pk = getattr(user, "id", None)
        if pk is None:
            raise TypeError("Authenticated user has no primary key to cache under")
        if isinstance(user, Model):
            label = user._meta.label_lower
        else:
            label = f"{type(user).__module__}.{type(user).__qualname__}"
        return f"{label}:{pk}"

    def run_component(
        self,
        name: str,
        component: Component,
        params: dict,
        event: str | None,
        payload: dict,
        state: dict | None,
    ) -> dict:
        """Use a cached result when there is one. Event requests bypass the cache entirely."""
        from django.core.cache import cache

        def run() -> dict:
            return super(CacheMixin, self).run_component(  # type: ignore[unresolved-attribute]  # cooperative mixin
                name, component, params, event, payload, state
            )

        # Event requests mutate state and must never be served from or stored
        # in the cache.
        if event:
            return run()

        # Built before dispatch, which may change params and state in place.
        try:
            cache_key = self.get_cache_key(name, params, state)
            identity = self.get_cache_identity(self.request)  # type: ignore[unresolved-attribute]  # set by View.setup()
        except (TypeError, ValueError) as e:
            logger.warning("Not caching component '%s': %s", name, e)
            return run()
        if identity is not None:
            digest = hashlib.sha256(json.dumps([identity, cache_key]).encode()).hexdigest()
            cache_key = f"component-user:{digest}"

        cached = cache.get(cache_key)
        # Entries hold the state as a dict. Releases up to 0.6.0 stored it
        # serialized, without a permission check, so those are ignored.
        if isinstance(cached, dict) and isinstance(cached.get("state"), dict):
            return cached

        result = run()
        # Slot children have their own permissions, which a cache hit would skip.
        if component._slot_permissions:
            return result
        cache.set(cache_key, json.loads(json.dumps(result, default=str)), self.cache_timeout)
        return result
