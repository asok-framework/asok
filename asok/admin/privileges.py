"""Guards that stop a delegated admin user from raising their own privileges.

``users.edit`` or ``roles.edit`` is meant to let a role manage accounts, not to
become a super-admin. Everything that decides "is this account, role or field
above the current user?" lives here, so every write path (form, bulk action,
CSV import, clone, delete) applies the same rules.
"""

from __future__ import annotations

from typing import Any

from ..orm import MODELS_REGISTRY
from .access_rules import (
    LOCK_MARK,
    OWN_SUFFIX,
    _iter_user_perm_strings,
    _restriction_perms,
)
from .rbac import (
    _check_perm_match,
    _extract_user_roles,
    _is_admin_str,
    _parse_permission_list,
    _resolve_role_instance,
)

PRIVILEGE_FIELDS = (
    "is_admin",
    "is_superuser",
    "is_staff",
    "permissions",
    "role",
    "roles",
)
# Only meaningful on the auth model: elsewhere `role_id` is ordinary data.
AUTH_PRIVILEGE_FIELDS = PRIVILEGE_FIELDS + ("role_id", "role_ids")
_SECRET_COLUMNS = ("totp_secret", "backup_codes")


def is_secret_column(name: str, field: Any) -> bool:
    """True for columns whose value must never leave the admin (list, CSV, sort)."""
    if name in _SECRET_COLUMNS:
        return True
    return bool(getattr(field, "is_password", False) or getattr(field, "hidden", False))


def is_super_admin(user: Any) -> bool:
    return bool(getattr(user, "is_admin", False))


def _is_restriction(perm: str) -> bool:
    return perm.endswith(OWN_SUFFIX) or LOCK_MARK in perm


def _rights_of(user: Any) -> set[str]:
    """Permission strings of `user`; a plain ``"admin"`` role grants everything."""
    rights = set(_iter_user_perm_strings(user))
    roles = map(_resolve_role_instance, _extract_user_roles(user))
    return rights | {"*"} if any(map(_is_admin_str, roles)) else rights


def role_exceeds_user(user: Any, role: Any) -> bool:
    """True when `role` grants something `user` does not hold."""
    if is_super_admin(user):
        return False
    return _grants_more(user, _parse_permission_list(getattr(role, "permissions", None)))


def _grants_more(user: Any, granted: Any) -> bool:
    held = list(_rights_of(user))
    return any(
        not _check_perm_match(held, perm)
        for perm in granted
        if not _is_restriction(perm)
    )


def is_protected_account(user: Any, account: Any) -> bool:
    """True when `account` can do something `user` cannot.

    Changing an account's email or password is enough to take it over, so a
    delegate may only manage accounts whose rights they already hold.
    """
    if is_super_admin(user):
        return False
    if is_super_admin(account):
        return True
    theirs = _rights_of(account)
    return _grants_more(user, theirs) or _is_less_restricted(user, theirs)


def _is_less_restricted(user: Any, theirs: set[str]) -> bool:
    """True when `user` is limited (own rows, locked field) where `theirs` is not."""
    mine = _restriction_perms(user) or set()
    limited = {p.split(".", 1)[0] for p in mine - theirs if _is_restriction(p)}
    return not limited.isdisjoint(p.split(".", 1)[0] for p in theirs)


def is_role_relation(name: str, rel: Any) -> bool:
    return name == "roles" or getattr(rel, "target_model_name", None) == "Role"


def assignable_role_ids(user: Any, requested: list[int], current: list[int]) -> list[int]:
    """Role ids to store: roles above `user` can be neither granted nor removed."""
    Role = MODELS_REGISTRY.get("Role")
    if is_super_admin(user) or not Role:
        return requested
    above = _role_ids_above(user, Role, list(dict.fromkeys(requested + current)))
    kept = above.intersection(current)
    return [i for i in requested if i not in above] + sorted(kept)


def _role_ids_above(user: Any, Role: Any, ids: list[int]) -> set[int]:
    roles = Role.query().where_in("id", ids).get()
    return {r.id for r in roles if role_exceeds_user(user, r)}
