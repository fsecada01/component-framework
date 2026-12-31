"""Tests for Django renderer implementations."""

import json
from html.parser import HTMLParser

import pytest

pytest.importorskip("django", reason="Install: pip install component-framework[django]")

from django.template import Template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from component_framework.adapters import django_renderer
from component_framework.adapters.django_renderer import DjangoCottonRenderer, DjangoRenderer
from component_framework.adapters.django_views import component_view
from component_framework.core import Component
from component_framework.core.registry import ComponentRegistry

# ---------- DjangoRenderer ----------


class TestDjangoRenderer:
    def test_init_defaults(self):
        renderer = DjangoRenderer()
        assert renderer.use_cotton is False

    def test_init_with_cotton(self):
        renderer = DjangoRenderer(use_cotton=True)
        assert renderer.use_cotton is True


# ---------- DjangoCottonRenderer ----------

WIDGET = "<p id='{{ component_id }}'>{{ state.name }} {{ count }}{% if active %} on{% endif %}</p>"
COTTON_TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "OPTIONS": {
            "loaders": [
                (
                    "django.template.loaders.locmem.Loader",
                    {
                        "cotton/widget.html": WIDGET,
                        "cotton/forms/attrs.html": "<p {{ attrs }}></p>",
                    },
                )
            ],
            "libraries": {"cotton": "django_cotton.templatetags.cotton"},
        },
    }
]
# Template syntax and markup that must reach the page as plain text
TEXT = "{{ secret }}{% now 'Y' %}{# note #}\"><b>"


class QuotedName:
    """An object, such as a model instance, whose text starts and ends with a quote."""

    def __str__(self):
        return f'"{TEXT}"'


def tags_in(html: str) -> list[str]:
    tags = []
    parser = HTMLParser()
    parser.handle_starttag = lambda tag, attrs: tags.append(tag)
    parser.feed(html)
    return tags


@pytest.fixture
def cotton(settings):
    pytest.importorskip("django_cotton")
    settings.TEMPLATES = COTTON_TEMPLATES
    return DjangoCottonRenderer()


class TestDjangoCottonRenderer:
    def test_renders_the_component_template(self, cotton):
        context = {"component_id": "c1", "state": {"name": "Ann"}, "count": 3, "active": True}
        assert cotton.render("widget", context) == "<p id='c1'>Ann 3 on</p>"
        assert "on" not in cotton.render("widget", {"active": False})

    def test_dotted_name(self, cotton):
        assert cotton.render("forms.attrs", {"title": "x"}) == '<p title="x"></p>'

    @pytest.mark.parametrize("isolate", [False, True])
    def test_values_are_output_as_escaped_text(self, cotton, settings, isolate):
        settings.COTTON_ISOLATE_BY_DEFAULT = isolate
        context = {"component_id": TEXT, "state": {"name": TEXT}, "secret": "SECRET"}
        html = cotton.render("widget", context)
        assert html == f"<p id='{escape(TEXT)}'>{escape(TEXT)} </p>"

    def test_values_are_escaped_in_the_attribute_string(self, cotton):
        html = cotton.render("forms.attrs", {"title": TEXT, "secret": "SECRET"})
        assert f'title="{escape(TEXT)}"' in html

    @pytest.mark.parametrize("value", [{"name": TEXT}, {"a": [{"b": TEXT}]}, [TEXT], QuotedName()])
    def test_other_values_stay_inside_their_attribute(self, cotton, value):
        assert tags_in(cotton.render("forms.attrs", {"state": value})) == ["p"]

    def test_safe_strings_are_not_escaped_again(self, cotton):
        html = cotton.render("widget", {"component_id": mark_safe("a&amp;b")})
        assert "id='a&amp;b'" in html

    def test_no_context_value_is_compiled(self, cotton, monkeypatch):
        sources = []

        class RecordingTemplate(Template):
            def __init__(self, template_string, *args, **kwargs):
                sources.append(str(template_string))
                super().__init__(template_string, *args, **kwargs)

        monkeypatch.setattr(django_renderer, "Template", RecordingTemplate)
        cotton.render("widget", {"component_id": "value-1", "count": 12345, "state": {}})
        assert sources
        assert not any("value-1" in source or "12345" in source for source in sources)

    @pytest.mark.parametrize("name", [TEXT, "a b", "a-b", "", "_a", 1])
    def test_context_key_that_is_not_a_plain_name_is_left_out(self, cotton, name):
        html = cotton.render("widget", {name: "x", "component_id": "c1", "secret": "SECRET"})
        assert html == "<p id='c1'> </p>"

    @pytest.mark.parametrize("name", ["", "widget a=1", "widget />", "{{ secret }}", "a/b"])
    def test_invalid_template_name_is_refused(self, cotton, name):
        with pytest.raises(ValueError, match="Cotton component name"):
            cotton.render(name, {"secret": "SECRET"})

    def test_component_id_from_a_request(self, cotton, rf, monkeypatch):
        registry = ComponentRegistry()

        @registry.register("widget")
        class Widget(Component):
            template_name = "widget"
            renderer = cotton

        monkeypatch.setattr("component_framework.adapters.django_views.registry", registry)
        body = json.dumps({"params": {"component_id": TEXT}})
        response = component_view(rf.post("/", body, content_type="application/json"), "widget")
        assert response.status_code == 200
        assert json.loads(response.content)["html"] == f"<p id='{escape(TEXT)}'> </p>"
