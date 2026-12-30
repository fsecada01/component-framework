"""Django template tags for live components."""

import json as json_module

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from ..core import StateSerializer, has_component_permission, registry

register = template.Library()

# The same characters Django's json_script escapes
_SCRIPT_ESCAPES = {ord(">"): "\\u003E", ord("<"): "\\u003C", ord("&"): "\\u0026"}


def _js_literal(value: str | None) -> str:
    """Encode a value as a JavaScript literal for use inside a script element."""
    return json_module.dumps(value).translate(_SCRIPT_ESCAPES)


@register.simple_tag(takes_context=True)
def live_component(context: dict, name: str, **params) -> str:
    """
    Render a live component.

    Usage:
        {% load components %}
        {% live_component "counter" initial=5 %}
        {% live_component "order_form" pk=order.id %}

    Renders nothing when the component's ``permission_classes`` deny the
    request. They need ``request`` in the template context.
    """
    # Get component class
    component_cls = registry.get(name)
    if not component_cls:
        return f"<!-- Component '{name}' not found -->"
    if not has_component_permission(context.get("request"), component_cls):
        return ""

    # Create component
    component = component_cls(**params)
    component.permission_request = context.get("request")

    # Dispatch (initial render)
    result = component.dispatch()

    # Return HTML
    return mark_safe(result["html"])


@register.simple_tag
def component_state(state_dict: dict) -> str:
    """
    Serialize component state for HTMX attributes.

    Usage:
        hx-vals='{"state": "{% component_state state %}"}'
    """
    return StateSerializer.serialize(state_dict)


@register.inclusion_tag("components/htmx_component.html", takes_context=True)
def htmx_component(context: dict, name: str, **params) -> dict:
    """
    Render component with HTMX wrapper.

    Usage:
        {% htmx_component "counter" initial=5 %}

    Requires template: components/htmx_component.html
    """
    component_cls = registry.get(name)
    if not component_cls:
        return {"error": f"Component '{name}' not found"}
    if not has_component_permission(context.get("request"), component_cls):
        return {"error": "Permission denied"}

    component = component_cls(**params)
    component.permission_request = context.get("request")
    result = component.dispatch()

    return {
        "name": name,
        "html": mark_safe(result["html"]),
        "state": result["state"],
        "component_id": result["component_id"],
    }


@register.filter
def component_errors(errors_dict: dict | None, field_name: str) -> list:
    """
    Get field errors from component error dict.

    Usage:
        {% if errors|component_errors:"email" %}
            {{ errors|component_errors:"email"|first }}
        {% endif %}
    """
    if isinstance(errors_dict, dict):
        return errors_dict.get(field_name, [])
    return []


@register.simple_tag
def component_js(component_id: str, name: str | None = None) -> str:
    """
    Generate JavaScript for component WebSocket connection.

    Usage:
        {% component_js component.id %}
        {% component_js component.id "counter" %}

    Pass the registered component name to also receive updates that other
    clients broadcast from that component. Without it, only updates pushed by
    the server arrive.
    """
    # Safely encode the values for embedding in JavaScript
    safe_id = _js_literal(str(component_id))
    safe_name = _js_literal(None if name is None else str(name))
    js = f"""
    <script>
    (function() {{
        const componentId = {safe_id};
        const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
        const ws = new WebSocket(proto + location.host + '/ws/');

        ws.onopen = function() {{
            // Subscribe to component updates
            ws.send(JSON.stringify({{
                type: 'subscribe',
                component: {safe_name},
                component_id: componentId
            }}));
        }};

        ws.onmessage = function(event) {{
            const data = JSON.parse(event.data);

            if (data.type === 'component_update' && data.component_id === componentId) {{
                // Update component HTML
                const element = document.getElementById(componentId);
                if (element) {{
                    element.outerHTML = data.html;
                }}
            }}
        }};

        ws.onerror = function(error) {{
            console.error('WebSocket error:', error);
        }};

        ws.onclose = function() {{
            console.log('WebSocket closed');
        }};
    }})();
    </script>
    """
    return mark_safe(js)


# Django-Cotton specific tags
@register.simple_tag(takes_context=True)
def cotton_component(context: dict, name: str, **attrs) -> str:
    """
    Render a live component as a Cotton component.

    Usage:
        {% load components %}
        {% cotton_component "counter" initial=5 class="my-counter" %}

    This renders the component and wraps it in a Cotton-compatible structure.
    """
    component_cls = registry.get(name)
    if not component_cls:
        return f"<!-- Component '{name}' not found -->"
    if not has_component_permission(context.get("request"), component_cls):
        return ""

    # Create component
    component = component_cls(**attrs)
    component.permission_request = context.get("request")

    # Dispatch
    result = component.dispatch()

    # For Cotton integration, we can pass props to Cotton components
    # or just render the component directly
    return mark_safe(result["html"])


@register.simple_tag
def component_attrs(component_id: str, state_dict: dict, **extra_attrs) -> str:
    """
    Generate HTMX attributes for component interaction.

    Usage:
        <button {% component_attrs component.id state %}>Click</button>
    """
    attrs = {
        "hx-target": f"#{component_id}",
        "hx-swap": "outerHTML",
    }

    # Add extra attributes
    attrs.update(extra_attrs)

    # Build attribute string with HTML escaping to prevent XSS
    attr_str = " ".join(f'{escape(str(k))}="{escape(str(v))}"' for k, v in attrs.items())
    return mark_safe(attr_str)
