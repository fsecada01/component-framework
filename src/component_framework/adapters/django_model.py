"""Django model integration mixin."""

from typing import Any, ClassVar

try:
    from django.db import transaction
    from django.db.models import Model, QuerySet
except ImportError as e:
    from . import _require_extra

    raise _require_extra("django", "django") from e

from ..core import Component


class DjangoModelMixin:
    """
    Mixin for Django model integration with components.

    Provides:
    - Instance loading with query optimization
    - Save with transaction support
    - Validation integration
    - Related object prefetching

    Designed for use with ``Component`` which provides ``params`` and ``state``.
    """

    # Django model class
    model: ClassVar[type[Model] | None] = None

    # Query optimization
    select_related: ClassVar[list[str]] = []
    prefetch_related: ClassVar[list[str]] = []

    # Form/validation
    form_class: ClassVar[type | None] = None

    # Fields to sync between model instance and component state
    state_fields: ClassVar[list[str]] = []

    # Provided by cooperating Component base class
    params: dict
    state: dict[str, Any]
    locked_fields: ClassVar[frozenset[str] | list[str] | tuple[str, ...]]

    # Class default, because Component does not call this __init__ when the
    # mixin is listed after it
    instance: Any = None

    def __init__(self, **params):
        super().__init__(**params)
        self.instance = None

    # ---------- Instance Management ----------

    def get_queryset(self) -> QuerySet:
        """
        Get base queryset with optimizations.

        Override to add filters, annotations, etc.
        """
        if not self.model:
            raise ValueError("model attribute is required")

        qs = self.model.objects.all()  # type: ignore[unresolved-attribute]  # Django Manager descriptor

        if self.select_related:
            qs = qs.select_related(*self.select_related)

        if self.prefetch_related:
            qs = qs.prefetch_related(*self.prefetch_related)

        return qs

    def get_instance(self) -> Model:
        """
        Load model instance.

        Looks for 'pk' or 'id' in params.
        Returns new instance if not found.
        """
        if not self.model:
            raise ValueError("model attribute is required")

        pk = self.params.get("pk") or self.params.get("id")

        if pk:
            try:
                return self.get_queryset().get(pk=pk)
            except self.model.DoesNotExist:  # type: ignore[unresolved-attribute]  # Django metaclass attr
                raise ValueError(f"{self.model.__name__} with pk={pk} not found")

        return self.model()

    def save_instance(self, commit: bool = True) -> Model:
        """
        Save model instance.

        Args:
            commit: Whether to save to database

        Returns:
            Saved or unsaved model instance
        """
        if not self.instance:
            raise ValueError("No instance to save")

        if commit:
            with transaction.atomic():
                self.instance.save()
            # A new record gets its pk here; later requests reload by it
            self.state["pk"] = self.instance.pk

        return self.instance

    # ---------- Form Integration ----------

    def get_form_class(self) -> type | None:
        """Get form class for validation."""
        return self.form_class

    def validate_and_save(self, data: dict) -> tuple[bool, dict]:
        """
        Validate data and save instance.

        Args:
            data: Form data to validate

        Returns:
            Tuple of (success, errors_dict)

        Raises:
            ValueError: If no instance is loaded. A form would create a record.
        """
        if self.instance is None:
            raise ValueError("No instance to save")

        form_class = self.get_form_class()
        if not form_class:
            # No form validation, update instance directly
            for key, value in data.items():
                if hasattr(self.instance, key):
                    setattr(self.instance, key, value)
            self.save_instance()
            return True, {}

        # Use Django form for validation
        form = form_class(data, instance=self.instance)
        if form.is_valid():
            self.instance = form.save()
            self.state["pk"] = self.instance.pk
            return True, {}
        else:
            return False, form.errors.as_dict()

    # ---------- Lifecycle Integration ----------

    def mount(self):
        """Load instance on mount."""
        # The base class's mount() runs first: it may set the params used to load
        self._call_next("mount")
        self.instance = self.get_instance()
        self.populate_state_from_instance()
        # Set here too, because an override of the method above may leave it out.
        # hydrate() takes state without a pk to mean an unsaved record.
        if self._instance_is_saved():
            self.state["pk"] = self.instance.pk
        # ModelFormComponent.mount() has already run when it follows this mixin.
        # Keep form data that a base class filled in.
        populate_form = getattr(self, "populate_form_from_instance", None)
        if populate_form is not None and not self.state.get("form_data"):
            populate_form()

    def hydrate(self, state: dict):
        """Load instance on hydrate."""
        self._call_next("hydrate", state)
        # Reload instance if PK in state
        if "pk" in state:
            self.params["pk"] = state["pk"]
            self.instance = self.get_instance()
        elif (
            self.model
            and "pk" not in self.locked_fields
            and not (self.params.get("pk") or self.params.get("id"))
        ):
            # No pk means an unsaved record. When pk is locked, or params (which
            # may come from the client) name a record, the state does not match
            # that, so no instance is set and save_instance() refuses.
            self.instance = self.get_instance()

    def _call_next(self, method_name: str, *args) -> None:
        """Continue the ``super()`` chain, which ends here if the mixin is listed last."""
        method = getattr(super(), method_name, None)
        if method is not None:
            method(*args)

    def _instance_is_saved(self) -> bool:
        """Return True for a stored record. An unsaved one may have a default pk, e.g. uuid4."""
        if not self.instance or not self.instance.pk:
            return False
        model_state = getattr(self.instance, "_state", None)
        return not (model_state and model_state.adding)

    def populate_state_from_instance(self) -> None:
        """
        Populate component state from model instance.

        Override to customize which fields are included.
        """
        if not self.instance:
            return

        # Add PK if instance is saved
        if self._instance_is_saved():
            self.state["pk"] = self.instance.pk

        # Add fields defined in state_fields
        for field_name in self.state_fields:
            value = getattr(self.instance, field_name, None)
            self.state[field_name] = value

    def update_instance_from_state(self) -> None:
        """
        Update model instance from component state.

        Override to customize field mapping.
        """
        if not self.instance:
            return

        for field_name in self.state_fields:
            if field_name in self.state:
                setattr(self.instance, field_name, self.state[field_name])


class DjangoModelComponent(DjangoModelMixin, Component):
    """
    Complete model-bound component.

    Usage:
        @registry.register("order_form")
        class OrderForm(DjangoModelComponent):
            model = Order
            state_fields = ["status", "customer", "total"]
            select_related = ["customer"]
            template_name = "components/order_form.html"

            def on_save(self):
                self.update_instance_from_state()
                self.save_instance()
    """

    pass
