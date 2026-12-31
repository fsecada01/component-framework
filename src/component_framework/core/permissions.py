"""Framework-agnostic permission classes for component access control."""

import inspect
import logging
from abc import ABC, abstractmethod
from typing import Any

logger = logging.getLogger(__name__)


class BasePermission(ABC):
    """
    Base permission class. All permission classes must inherit from this.

    Subclasses must implement `has_permission` as a synchronous method. A
    subclass that does not is abstract, and :func:`has_component_permission`
    denies access when it cannot be instantiated.
    """

    @abstractmethod
    def has_permission(self, request: Any, component_cls: type) -> bool:
        """
        Return True if the request has permission to access the component.

        Args:
            request: The incoming request object.
            component_cls: The component class being accessed.

        Returns:
            True if permission is granted, False otherwise.
        """
        return False


class AllowAny(BasePermission):
    """Allow unrestricted access. Default permission class."""

    def has_permission(self, request: Any, component_cls: type) -> bool:
        return True


class IsAuthenticated(BasePermission):
    """Allow access only to authenticated users."""

    def has_permission(self, request: Any, component_cls: type) -> bool:
        return bool(getattr(request, "user", None) and request.user.is_authenticated)


class IsStaff(BasePermission):
    """Allow access only to staff users."""

    def has_permission(self, request: Any, component_cls: type) -> bool:
        return bool(getattr(request, "user", None) and request.user.is_staff)


class IsSuperuser(BasePermission):
    """Allow access only to superusers."""

    def has_permission(self, request: Any, component_cls: type) -> bool:
        return bool(getattr(request, "user", None) and request.user.is_superuser)


class DjangoModelPermission(BasePermission):
    """
    Allow access based on a specific Django model permission.

    Set `permission_required` on the component class:

        @registry.register("my_component")
        class MyComponent(Component):
            permission_classes = [DjangoModelPermission]
            permission_required = "myapp.change_mymodel"

    Access is denied when `permission_required` is missing or empty.
    """

    def has_permission(self, request: Any, component_cls: type) -> bool:
        permission = getattr(component_cls, "permission_required", "")
        if not permission:
            logger.error(
                "Denying access to %s: DjangoModelPermission needs permission_required",
                component_cls.__name__,
            )
            return False
        user = getattr(request, "user", None)
        if not user:
            return False
        if isinstance(permission, str):
            return user.has_perm(permission)
        # Iterable of permission strings — all must be held
        return all(user.has_perm(p) for p in permission)


def has_component_permission(request: Any, component_cls: type) -> bool:
    """
    Return True if every one of the component's ``permission_classes`` allows *request*.

    This is the single place component permissions are evaluated. Every HTTP
    adapter, WebSocket connection, and server-side render helper calls it. An
    empty ``permission_classes`` allows any request.

    It fails closed: access is denied, and the reason logged, when a permission
    class cannot be instantiated, raises (for example because the host app set
    no user on the request), or returns anything other than ``True``.

    Args:
        request: The object permission classes read the caller from. Built-in
            classes use ``request.user``.
        component_cls: The component class being accessed.
    """
    for perm_class in getattr(component_cls, "permission_classes", None) or []:
        try:
            allowed = perm_class().has_permission(request, component_cls)
        except Exception:
            logger.warning(
                "Denying access to %s: permission check %r failed",
                component_cls.__name__,
                perm_class,
                exc_info=True,
            )
            return False
        if inspect.iscoroutine(allowed):
            allowed.close()
        if allowed is not True:
            if allowed:
                logger.error(
                    "Denying access to %s: %r.has_permission must be synchronous and "
                    "return a bool, got %s",
                    component_cls.__name__,
                    perm_class,
                    type(allowed).__name__,
                )
            return False
    return True
