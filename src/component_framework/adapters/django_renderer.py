"""Django template renderer implementation."""

import re

try:
    from django.template import Context, Template
    from django.template.loader import render_to_string
    from django.utils.html import conditional_escape
except ImportError as e:
    from . import _require_extra

    raise _require_extra("django", "django") from e

from ..core import Renderer

_COTTON_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_PROP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class DjangoRenderer(Renderer):
    """Renderer using Django template system."""

    def __init__(self, use_cotton: bool = False):
        """
        Initialize Django renderer.

        Args:
            use_cotton: Whether to use django-cotton for component rendering
        """
        self.use_cotton = use_cotton

    def render(self, template_name: str, context: dict) -> str:
        """
        Render Django template.

        Args:
            template_name: Template path (e.g., 'components/counter.html')
            context: Template context variables

        Returns:
            Rendered HTML string
        """
        return render_to_string(template_name, context)


class DjangoCottonRenderer(Renderer):
    """Renderer using django-cotton components (django-cotton 2.9 or later)."""

    def render(self, template_name: str, context: dict) -> str:
        """
        Render django-cotton component.

        Only the component name and the context's key names become template
        source. Values are passed through the template context, so they are
        never compiled. String values are HTML-escaped unless marked safe.
        Other values, such as ``state``, are passed unchanged; cotton 2.9 or
        later quotes them when a template outputs ``{{ attrs }}``.

        Args:
            template_name: Cotton component name (e.g., 'counter' or 'forms.input')
            context: Component props/context. A key that is not a valid template
                variable name is not passed as a prop.

        Returns:
            Rendered HTML string

        Raises:
            ValueError: If template_name is not a cotton component name
        """
        from django_cotton.cotton_loader import CottonCompiler

        if not _COTTON_NAME.fullmatch(template_name):
            raise ValueError(f"Invalid Cotton component name: {template_name!r}")

        props = {
            key: conditional_escape(value) if isinstance(value, str) else value
            for key, value in context.items()
            if isinstance(key, str) and _PROP_NAME.fullmatch(key)
        }
        attrs = " ".join(f':{key}="{key}"' for key in props)
        # Cotton compiles <c-...> tags in its template loader, which a template
        # built from a string does not go through.
        source = CottonCompiler().process(f"{{% load cotton %}}<c-{template_name} {attrs} />")
        return Template(source).render(Context(props))
