"""Tests for Django model integration mixin."""

from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("django", reason="Install: pip install component-framework[django]")

from django.contrib.auth.models import Group
from django.forms import modelform_factory
from pydantic import BaseModel, Field

from component_framework.adapters.django_model import DjangoModelComponent, DjangoModelMixin
from component_framework.core import Component, ModelFormComponent, Renderer


class MockRenderer(Renderer):
    def render(self, template_name: str, context: dict) -> str:
        return f"<div>{template_name}</div>"


@pytest.fixture(autouse=True)
def _setup_renderer():
    old = Component.renderer
    Component.renderer = MockRenderer()
    yield
    Component.renderer = old


class MockModel:
    """Mock Django model for testing without database."""

    DoesNotExist = type("DoesNotExist", (Exception,), {})
    __name__ = "MockModel"

    def __init__(self, pk=None, **kwargs):
        self.pk = pk
        for k, v in kwargs.items():
            setattr(self, k, v)

    def save(self):
        if not self.pk:
            self.pk = 1

    class objects:  # noqa: N801
        @staticmethod
        def all():
            return MockQuerySet()


class MockQuerySet:
    """Mock Django QuerySet."""

    _data = {}

    def select_related(self, *fields):
        return self

    def prefetch_related(self, *fields):
        return self

    def get(self, pk=None):
        if pk in MockQuerySet._data:
            return MockQuerySet._data[pk]
        raise MockModel.DoesNotExist(f"pk={pk}")


class SampleModelComponent(DjangoModelMixin, Component):
    """Test component with model mixin."""

    model = MockModel
    template_name = "test.html"
    state_fields = ["name", "status"]
    select_related = ["related"]
    prefetch_related = ["items"]


# ---------- Instance Management ----------


class TestGetQueryset:
    def test_requires_model(self):
        class NoModelComp(DjangoModelMixin, Component):
            model = None
            template_name = "test.html"

        comp = NoModelComp()
        with pytest.raises(ValueError, match="model attribute is required"):
            comp.get_queryset()

    def test_returns_queryset(self):
        comp = SampleModelComponent()
        qs = comp.get_queryset()
        assert isinstance(qs, MockQuerySet)


class TestGetInstance:
    def test_new_instance_when_no_pk(self):
        comp = SampleModelComponent()
        instance = comp.get_instance()
        assert isinstance(instance, MockModel)
        assert instance.pk is None

    def test_load_by_pk(self):
        saved = MockModel(pk=42, name="Test")
        MockQuerySet._data[42] = saved
        try:
            comp = SampleModelComponent(pk=42)
            instance = comp.get_instance()
            assert instance.pk == 42
            assert instance.name == "Test"
        finally:
            MockQuerySet._data.clear()

    def test_load_by_id(self):
        saved = MockModel(pk=7, name="IDTest")
        MockQuerySet._data[7] = saved
        try:
            comp = SampleModelComponent(id=7)
            instance = comp.get_instance()
            assert instance.pk == 7
        finally:
            MockQuerySet._data.clear()

    def test_not_found_raises(self):
        comp = SampleModelComponent(pk=999)
        with pytest.raises(ValueError, match="pk=999 not found"):
            comp.get_instance()


class TestSaveInstance:
    def test_save_no_instance_raises(self):
        comp = SampleModelComponent()
        comp.instance = None
        with pytest.raises(ValueError, match="No instance to save"):
            comp.save_instance()

    @patch("component_framework.adapters.django_model.transaction")
    def test_save_with_commit(self, mock_txn):
        mock_txn.atomic.return_value.__enter__ = MagicMock()
        mock_txn.atomic.return_value.__exit__ = MagicMock(return_value=False)
        comp = SampleModelComponent()
        instance = MockModel(name="Test")
        comp.instance = instance
        result = comp.save_instance(commit=True)
        assert result.pk is not None

    def test_save_without_commit(self):
        comp = SampleModelComponent()
        instance = MockModel(name="Test")
        comp.instance = instance
        result = comp.save_instance(commit=False)
        assert result.pk is None


# ---------- Form Integration ----------


class TestFormIntegration:
    def test_get_form_class_default_none(self):
        comp = SampleModelComponent()
        assert comp.get_form_class() is None

    @patch("component_framework.adapters.django_model.transaction")
    def test_validate_and_save_no_form(self, mock_txn):
        mock_txn.atomic.return_value.__enter__ = MagicMock()
        mock_txn.atomic.return_value.__exit__ = MagicMock(return_value=False)
        comp = SampleModelComponent()
        comp.instance = MockModel(pk=1, name="Old", status="draft")
        success, errors = comp.validate_and_save({"name": "New", "status": "published"})
        assert success is True
        assert errors == {}
        assert comp.instance.name == "New"
        assert comp.instance.status == "published"


# ---------- State Population ----------


class TestPopulateState:
    def test_populate_from_saved_instance(self):
        comp = SampleModelComponent()
        comp.state = {}
        comp.instance = MockModel(pk=5, name="Alice", status="active")
        comp.populate_state_from_instance()
        assert comp.state["pk"] == 5
        assert comp.state["name"] == "Alice"
        assert comp.state["status"] == "active"

    def test_populate_from_unsaved_instance(self):
        comp = SampleModelComponent()
        comp.state = {}
        comp.instance = MockModel(name="Bob", status="pending")
        comp.populate_state_from_instance()
        assert "pk" not in comp.state
        assert comp.state["name"] == "Bob"

    def test_populate_no_instance(self):
        comp = SampleModelComponent()
        comp.state = {}
        comp.instance = None
        comp.populate_state_from_instance()
        assert comp.state == {}


class TestUpdateInstanceFromState:
    def test_update_fields(self):
        comp = SampleModelComponent()
        comp.instance = MockModel(pk=1, name="Old", status="draft")
        comp.state = {"name": "New", "status": "published"}
        comp.update_instance_from_state()
        assert comp.instance.name == "New"
        assert comp.instance.status == "published"

    def test_update_no_instance(self):
        comp = SampleModelComponent()
        comp.instance = None
        comp.state = {"name": "Test"}
        comp.update_instance_from_state()  # Should not raise

    def test_update_ignores_missing_state_fields(self):
        comp = SampleModelComponent()
        comp.instance = MockModel(pk=1, name="Old", status="draft")
        comp.state = {"name": "New"}  # No status key
        comp.update_instance_from_state()
        assert comp.instance.name == "New"
        assert comp.instance.status == "draft"  # Unchanged


# ---------- Lifecycle ----------


class TestLifecycle:
    def test_hydrate_reloads_instance_from_pk(self):
        saved = MockModel(pk=10, name="Hydrated")
        MockQuerySet._data[10] = saved
        try:
            comp = SampleModelComponent()
            comp.instance = None
            comp.hydrate({"pk": 10})
            assert comp.instance.pk == 10
            assert comp.instance.name == "Hydrated"
        finally:
            MockQuerySet._data.clear()

    def test_hydrate_without_pk(self):
        comp = SampleModelComponent()
        comp.hydrate({"count": 5})
        assert comp.state["count"] == 5


# ---------- Working classes against a real model ----------


class GroupEditor(DjangoModelComponent):
    model = Group
    state_fields = ["name"]
    template_name = "group.html"

    def on_rename(self, name: str):
        self.state["name"] = name
        self.update_instance_from_state()
        self.save_instance()


class GroupSchema(BaseModel):
    name: str = Field(min_length=2)


class MixinFirstForm(DjangoModelMixin, ModelFormComponent):
    model = Group
    schema = GroupSchema
    state_fields = ["name"]
    template_name = "group.html"


class FormFirstForm(ModelFormComponent, DjangoModelMixin):
    model = Group
    schema = GroupSchema
    state_fields = ["name"]
    template_name = "group.html"


@pytest.mark.django_db
class TestDjangoModelComponent:
    def test_loads_and_saves(self):
        group = Group.objects.create(name="before")
        mounted = GroupEditor(pk=group.pk).dispatch()
        assert mounted["state"] == {"pk": group.pk, "name": "before"}

        GroupEditor().dispatch(event="rename", payload={"name": "after"}, state=mounted["state"])
        group.refresh_from_db()
        assert group.name == "after"


@pytest.mark.django_db
@pytest.mark.parametrize("form_cls", [MixinFirstForm, FormFirstForm])
class TestModelFormBaseOrders:
    def test_mount_fills_form_from_instance(self, form_cls):
        group = Group.objects.create(name="before")
        state = form_cls(pk=group.pk).dispatch()["state"]
        assert state["form_data"] == {"name": "before"}
        assert state["pk"] == group.pk

    def test_submit_updates_the_instance(self, form_cls):
        group = Group.objects.create(name="before")
        state = form_cls(pk=group.pk).dispatch()["state"]
        payload = {"form_data": {"name": "after"}}
        result = form_cls().dispatch(event="submit", payload=payload, state=state)
        group.refresh_from_db()
        assert group.name == result["state"]["name"] == "after"

    def test_invalid_submit_saves_nothing(self, form_cls):
        group = Group.objects.create(name="before")
        state = form_cls(pk=group.pk).dispatch()["state"]
        payload = {"form_data": {"name": ""}}
        form_cls().dispatch(event="submit", payload=payload, state=state)
        group.refresh_from_db()
        assert group.name == "before"

    def test_new_record_is_created_once(self, form_cls):
        state = form_cls().dispatch()["state"]
        for name in ("first", "second"):
            payload = {"form_data": {"name": name}}
            state = form_cls().dispatch(event="submit", payload=payload, state=state)["state"]
        assert [g.name for g in Group.objects.all()] == ["second"]

    def test_locked_pk_is_not_treated_as_a_new_record(self, form_cls):
        locked = type("Locked", (form_cls,), {"locked_fields": ["pk"]})
        with pytest.raises(Exception, match="submit"):
            locked().dispatch(
                event="submit", payload={"form_data": {"name": "new"}}, state={"name": "x"}
            )
        assert not Group.objects.exists()


class ParamsFromBase(Component):
    def mount(self):
        super().mount()
        self.params["pk"] = Group.objects.get(name="found").pk


class LoadsAfterBaseMount(DjangoModelMixin, ParamsFromBase):
    model = Group
    state_fields = ["name"]
    template_name = "group.html"


@pytest.mark.django_db
class TestInstanceLoading:
    def test_base_mount_may_set_the_pk(self):
        Group.objects.create(name="found")
        assert LoadsAfterBaseMount().dispatch()["state"]["name"] == "found"

    def test_new_record_after_a_mount_round_trip(self):
        state = GroupEditor().dispatch()["state"]
        for name in ("first", "second"):
            state = GroupEditor().dispatch(event="rename", payload={"name": name}, state=state)[
                "state"
            ]
        assert [g.name for g in Group.objects.all()] == ["second"]

    def test_locked_pk_is_not_replaced_by_a_new_record(self):
        class Locked(GroupEditor):
            locked_fields = ["pk"]

        with pytest.raises(Exception, match="rename"):
            Locked(pk=1).dispatch(event="rename", payload={"name": "x"}, state={"name": "y"})
        assert not Group.objects.exists()


class DefaultPkGroup(Group):
    """A record whose pk is set before it is saved, as with a UUID default."""

    class Meta:
        proxy = True
        app_label = "auth"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.pk is None:
            self.pk = 4242


@pytest.mark.django_db
@pytest.mark.parametrize("form_cls", [MixinFirstForm, FormFirstForm])
def test_create_when_the_pk_has_a_default(form_cls):
    form = type("DefaultPkForm", (form_cls,), {"model": DefaultPkGroup})
    state = form().dispatch()["state"]
    assert "pk" not in state
    for name in ("first", "second"):
        payload = {"form_data": {"name": name}}
        state = form().dispatch(event="submit", payload=payload, state=state)["state"]
    assert state["pk"] == 4242
    assert [g.name for g in Group.objects.all()] == ["second"]


@pytest.mark.django_db
def test_validate_and_save_keeps_the_new_pk():
    component = GroupEditor()
    component.form_class = modelform_factory(Group, fields=["name"])
    component.mount()
    assert component.validate_and_save({"name": "made"}) == (True, {})
    assert component.state["pk"] == Group.objects.get(name="made").pk


@pytest.mark.django_db
@pytest.mark.parametrize("key", ["pk", "id"])
def test_state_without_a_pk_does_not_load_the_record_named_in_params(key):
    group = Group.objects.create(name="before")
    component = GroupEditor(**{key: group.pk})
    with pytest.raises(Exception, match="rename"):
        component.dispatch(event="rename", payload={"name": "x"}, state={"name": "y"})
    assert [g.name for g in Group.objects.all()] == ["before"]


@pytest.mark.django_db
@pytest.mark.parametrize("with_form", [True, False])
@pytest.mark.parametrize("reason", ["locked pk", "record named in params"])
def test_validate_and_save_without_an_instance_is_refused(reason, with_form):
    group = Group.objects.create(name="before")
    component = GroupEditor(pk=group.pk)
    if reason == "locked pk":
        component = GroupEditor()
        component.locked_fields = ["pk"]
    if with_form:
        component.form_class = modelform_factory(Group, fields=["name"])
    component.hydrate({"name": "y"})
    with pytest.raises(ValueError, match="No instance to save"):
        component.validate_and_save({"name": "x"})
    assert [g.name for g in Group.objects.all()] == ["before"]


class CustomPopulate:
    """Chooses its own state fields, without the pk."""

    def populate_state_from_instance(self):
        self.state["label"] = self.instance.name


@pytest.mark.django_db
def test_edit_with_a_custom_populate_updates_the_record():
    editor = type("Editor", (CustomPopulate, GroupEditor), {})
    group = Group.objects.create(name="before")
    state = editor(pk=group.pk).dispatch()["state"]
    assert state == {"label": "before", "pk": group.pk}
    editor().dispatch(event="rename", payload={"name": "after"}, state=state)
    assert [g.name for g in Group.objects.all()] == ["after"]


@pytest.mark.django_db
@pytest.mark.parametrize("form_cls", [MixinFirstForm, FormFirstForm])
def test_form_edit_with_a_custom_populate_updates_the_record(form_cls):
    form = type("Form", (CustomPopulate, form_cls), {})
    group = Group.objects.create(name="before")
    state = form(pk=group.pk).dispatch()["state"]
    payload = {"form_data": {"name": "after"}}
    form().dispatch(event="submit", payload=payload, state=state)
    assert [g.name for g in Group.objects.all()] == ["after"]


class PrefilledForm(ModelFormComponent):
    def mount(self):
        super().mount()
        self.state["form_data"] = {"name": "suggested"}


@pytest.mark.django_db
def test_form_data_set_by_a_base_mount_is_kept():
    form = type(
        "Form",
        (DjangoModelMixin, PrefilledForm),
        {"model": Group, "state_fields": ["name"], "template_name": "group.html"},
    )
    assert form().dispatch()["state"]["form_data"] == {"name": "suggested"}
