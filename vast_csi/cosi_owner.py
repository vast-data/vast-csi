# Copyright 2026 VAST Data Inc.
# All Rights Reserved.
from dataclasses import dataclass

# Customer BucketClass contexts only. ``aggregated`` is used internally for
# origins checks (see resolve_existing_bucket_owner), not as a public value.
_VALID_CONTEXTS = frozenset({"ad", "ldap", "local", "nis"})

# POSIX UID is a signed 32-bit int on VAST local users.
_UID_MAX = 2_147_483_647

# VMS 400 body substring when create rejects a colliding POSIX uid.
UID_COLLISION_NEEDLE = "user with the same uid already exists"


class OwnerConfigError(ValueError):
    pass


class OwnerNotFoundError(OwnerConfigError):
    pass


@dataclass(frozen=True)
class OwnerSpec:
    """Managed owner when username is None; else existing VMS/AD user."""

    username: str | None = None
    context: str | None = None  # required when username is set

    @property
    def is_managed(self) -> bool:
        return self.username is None


@dataclass(frozen=True)
class UserUidPool:
    """Optional random POSIX UID range for managed local bucket owners.

    UIDs are drawn from ``[min, min + count)`` (``hi`` is inclusive max).
    """

    min: int
    count: int

    @property
    def hi(self) -> int:
        return self.min + self.count - 1


def resolve_owner(parameters: dict, *, bucket_name: str) -> OwnerSpec:
    owner = (parameters.pop("bucket_owner", None) or "").strip()
    context = (parameters.pop("bucket_owner_context", None) or "").strip().lower()
    if not owner:
        if context:
            raise OwnerConfigError(
                "bucket_owner_context requires bucket_owner"
            )
        return OwnerSpec()
    if not context:
        raise OwnerConfigError(
            "bucket_owner_context is required when bucket_owner is set"
        )
    if context not in _VALID_CONTEXTS:
        raise OwnerConfigError(f"invalid bucket_owner_context: {context!r}")
    # Delete uses view.bucket_owner == bucket name as the managed-user signal.
    # Existing owners must not collide with that bit.
    if owner == bucket_name:
        raise OwnerConfigError(
            f"bucket_owner {owner!r} must differ from the bucket name"
        )
    return OwnerSpec(username=owner, context=context)


def parse_user_uid_pool(parameters: dict) -> UserUidPool | None:
    """Parse optional managed-owner UID pool from BucketClass parameters.

    Both ``user_uid_min`` and ``user_uid_count`` must be set together, or both
    omitted. Omitted → create local user without uid (modern VMS). Set → random
    uid in ``[min, min + count)``.
    """
    raw_min = parameters.pop("user_uid_min", None) or None
    raw_count = parameters.pop("user_uid_count", None) or None
    if raw_min is None and raw_count is None:
        return None
    if raw_min is None or raw_count is None:
        raise OwnerConfigError(
            "user_uid_min and user_uid_count must both be set, or both omitted"
        )
    try:
        uid_min = int(raw_min)
        uid_count = int(raw_count)
    except (TypeError, ValueError) as exc:
        raise OwnerConfigError(
            f"user_uid_min and user_uid_count must be integers, got "
            f"user_uid_min={raw_min!r}, user_uid_count={raw_count!r}"
        ) from exc
    if uid_min < 0:
        raise OwnerConfigError(f"user_uid_min must be >= 0, got {uid_min}")
    if uid_count < 1:
        raise OwnerConfigError(f"user_uid_count must be >= 1, got {uid_count}")
    last_uid = uid_min + uid_count - 1
    if last_uid > _UID_MAX:
        raise OwnerConfigError(
            f"user_uid_min + user_uid_count - 1 exceeds {_UID_MAX} "
            f"(got last uid {last_uid})"
        )
    return UserUidPool(min=uid_min, count=uid_count)


def is_uid_collision_message(text: str) -> bool:
    """True when VMS rejected user create because the POSIX uid is taken."""
    return UID_COLLISION_NEEDLE in (text or "").lower()


def resolve_existing_bucket_owner(vms_session, owner: OwnerSpec, tenant_id) -> str:
    queried = vms_session.users.query_user(
        username=owner.username,
        tenant_id=tenant_id,
        context=owner.context,
    )
    if not (owner_name := getattr(queried, "name", None)):
        raise OwnerNotFoundError(
            f"bucket owner {owner.username!r} not found in "
            f"bucket_owner_context={owner.context!r}",
        )
    # Lowercase aggregated (see User.query_user): uppercase AGGREGATED
    # returns empty origins on VMS 5.5.x.
    aggregated = vms_session.users.query_user(
        username=owner.username,
        tenant_id=tenant_id,
        context="aggregated",
    )
    if not getattr(aggregated, "name", None):
        raise OwnerNotFoundError(
            f"bucket owner {owner.username!r} not found",
        )
    assert_owner_origin(
        aggregated,
        owner.context,
        explicit_context_resolved=True,
    )
    # VMS S3 views store login_name for LDAP/AD (e.g. user1@domain), not
    # the short users/query name. Prefer login_name so ensure_s3view create
    # and idempotent owner compare stay aligned with the view.
    login_name = (getattr(queried, "login_name", None) or "").strip()
    return login_name or owner_name


def assert_owner_origin(
    aggregated_query,
    context: str,
    *,
    explicit_context_resolved: bool = False,
) -> None:
    """Fail if VMS origins do not match explicit bucket_owner_context.

    Call with users/query using lowercase ``context=aggregated`` (or omit
    context). Explicit-context queries (``local`` / ``ad`` / ``ldap`` / …)
    never populate ``origins`` on VMS 5.5+ — only the aggregated/default
    merge response carries ``origins.name`` (VAST user-query docs).

    Wire quirk (lab 5.5.0.1): ``context=AGGREGATED`` (uppercase) returns
    ``origins: {}`` for every local user; ``context=aggregated`` or omitting
    context returns ``origins.name=LOCAL``. ``User.query_user`` therefore
    keeps ``aggregated`` lowercase so this check can actually run.

    Soft-pass: if ``origins.name`` is still empty after that correct query,
    and the caller already got a ``name`` from
    ``users/query(context=bucket_owner_context)``
    (``explicit_context_resolved=True``), accept the owner. Hedge for VMS
    cases still seen empty on LDAP-primary tenants / flaky merge (prior
    VCSI-328 e2e). Non-empty mismatch (e.g. ``LDAP`` vs ``local``) still
    fails — soft-pass is empty-only, not a wrong-origin bypass.
    """
    expected = context.upper()
    actual = (getattr(aggregated_query, "origins", {}) or {}).get("name", "")
    if str(actual).upper() == expected:
        return
    if not actual and explicit_context_resolved:
        return
    raise OwnerConfigError(
        f"bucket owner origins.name={actual!r} does not match "
        f"bucket_owner_context={context!r}"
    )
