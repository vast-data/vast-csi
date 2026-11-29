import json
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from random import randint
from typing import final, Optional

from vast_csi.common.semver import SemVer
from vast_csi.utils import yesno_to_bool


from vast_csi.logging import logger
from vast_csi.cosi_owner import (
    OwnerConfigError,
    OwnerNotFoundError,
    OwnerSpec,
    UserUidPool,
    is_uid_collision_message,
    parse_user_uid_pool,
    resolve_existing_bucket_owner,
    resolve_owner,
)
from vast_csi.csi_types import (
    ABORTED,
    ALREADY_EXISTS,
    FAILED_PRECONDITION,
    INVALID_ARGUMENT,
    NOT_FOUND,
)
from vast_csi.exceptions import Abort, ApiError, MissingParameter
from vast_csi.quantity import parse_quantity
from vast_csi.session.resources import View
from vast_csi.session.vms_session import VmsSession

_VMS_NAME_MAX_LEN = 64

# COSI sidecar builds bucket name as BucketClass.name + BucketClaim.uid.
VAST_MAX_BUCKET_NAME_LENGTH = 63
K8S_UID_LENGTH = 36

# Random uid create retries when VMS rejects a colliding uid in the pool.
_UID_CREATE_RETRIES = 16

# Omit uid on local user create (ORION uidNumber optional). Below this → set userUidPool.
_OMIT_UID_MIN_VMS = SemVer.loads_fuzzy("5.4.0")

_LIFECYCLE_ACTION_KEYS = (
    "expiration_days",
    "expiration_date",
    "noncurrent_days",
    "newer_noncurrent_versions",
    "abort_mpu_days_after_initiation",
    "expired_obj_delete_marker",
)
_LIFECYCLE_RULE_KEYS = _LIFECYCLE_ACTION_KEYS + (
    "prefix",
    "min_size",
    "max_size",
    "enabled",
    "object_age_attr",
)
_ANNOTATION_PREFIX = "cosi.vastdata.com/"
_PARAM_SOURCE_BUCKET = f"{_ANNOTATION_PREFIX}sourceBucket"
_PARAM_BLOCKING_CLONES = f"{_ANNOTATION_PREFIX}blockingClones"
_PARAM_BUCKET_OWNER_ENFORCED = f"{_ANNOTATION_PREFIX}bucketOwnerEnforced"
_PARAM_CLAIM_MAX_SIZE = f"{_ANNOTATION_PREFIX}maxSize"
# BucketClass parameter (not a claim annotation — claims cannot enable clones).
_PARAM_ALLOW_CLONES = "allow_clones"

__all__ = [
    "BucketProvisionBase",
    "CreateBucketParams",
    "EmptyBucketBuilder",
    "CloneBucketBuilder",
    "apply_bucket_post_provision",
    "build_bucket_endpoint_id",
    "cosi_clone_resource_name",
    "cosi_clone_snap_name",
    "cosi_clone_stream_name",
    "parse_create_bucket_params",
    "parse_lifecycle_rules",
    "provision_bucket_view",
]


def cosi_clone_resource_name(prefix: str, bucket_name: str) -> str:
    candidate = f"{prefix}{bucket_name}"
    if len(candidate) <= _VMS_NAME_MAX_LEN:
        return candidate
    digest = sha256(bucket_name.encode()).hexdigest()[:10]
    tail_room = _VMS_NAME_MAX_LEN - len(prefix) - len(digest) - 1
    return f"{prefix}{bucket_name[:tail_room]}-{digest}"


def cosi_clone_snap_name(bucket_name: str) -> str:
    return cosi_clone_resource_name("cosi-snp-", bucket_name)


def cosi_clone_stream_name(bucket_name: str) -> str:
    return cosi_clone_resource_name("cosi-strm-", bucket_name)


def parse_lifecycle_rules(raw, bucket_name):
    """Parse BucketClass lifecycle_rules JSON into (name, params) pairs for VMS."""
    if raw is None or raw == "":
        return []
    try:
        rules = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise Abort(INVALID_ARGUMENT, f"lifecycle_rules is not valid JSON: {exc}")
    if not isinstance(rules, list):
        raise Abort(INVALID_ARGUMENT, "lifecycle_rules must be a JSON array")

    allowed_keys = set(_LIFECYCLE_RULE_KEYS) | {"name"}
    parsed = []
    seen_names = set()
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise Abort(INVALID_ARGUMENT, f"lifecycle_rules[{i}] must be an object")
        unknown = set(rule) - allowed_keys
        if unknown:
            raise Abort(
                INVALID_ARGUMENT,
                f"lifecycle_rules[{i}] unknown key(s): {', '.join(sorted(unknown))}",
            )
        if "expiration_days" in rule and "expiration_date" in rule:
            raise Abort(
                INVALID_ARGUMENT,
                f"lifecycle_rules[{i}] cannot set both expiration_days and expiration_date",
            )
        if not any(key in rule for key in _LIFECYCLE_ACTION_KEYS):
            raise Abort(
                INVALID_ARGUMENT,
                f"lifecycle_rules[{i}] needs at least one action field "
                f"({', '.join(_LIFECYCLE_ACTION_KEYS)})",
            )
        name = rule.get("name") or f"cosi-{bucket_name}-{i}"
        if name in seen_names:
            raise Abort(INVALID_ARGUMENT, f"lifecycle_rules[{i}] duplicate name {name!r}")
        seen_names.add(name)
        params = {key: rule[key] for key in _LIFECYCLE_RULE_KEYS if key in rule}
        params.setdefault("enabled", True)
        parsed.append((name, params))
    return parsed


@dataclass
class CreateBucketParams:
    root_export: str
    scheme: str = "https"
    # Exactly one of vip_pool_name or vip_pool_fqdn (see validate_vip_pool_endpoint_params).
    vip_pool_name: Optional[str] = None
    vip_pool_fqdn: Optional[str] = None
    lifecycle_rules: list = field(default_factory=list)
    requested_capacity: Optional[int] = None
    source_bucket: str | None = None
    blocking_clones: bool = False
    bucket_owner_enforced: bool = True
    owner: OwnerSpec = field(default_factory=OwnerSpec)
    # None → omit uid (VMS assigns); set → random uid in pool range.
    uid_pool: Optional[UserUidPool] = None
    remaining_parameters: dict = field(default_factory=dict)


def validate_vip_pool_endpoint_params(vip_pool_name=None, vip_pool_fqdn=None):
    """Require exactly one of vip_pool_name or vip_pool_fqdn."""
    if vip_pool_name and vip_pool_fqdn:
        raise Abort(
            INVALID_ARGUMENT,
            "vip_pool_name and vip_pool_fqdn are mutually exclusive. Provide one of them.",
        )
    if not vip_pool_name and not vip_pool_fqdn:
        raise Abort(
            INVALID_ARGUMENT,
            "either vip_pool_name or vip_pool_fqdn must be provided.",
        )


def resolve_bucket_scheme(raw) -> str:
    """Normalize BucketClass scheme; default https. Empty/missing → https."""
    scheme = (raw or "https").strip().lower()
    if scheme not in ("http", "https"):
        raise Abort(
            INVALID_ARGUMENT,
            f"scheme must be 'http' or 'https', got {scheme!r}",
        )
    if scheme == "http":
        logger.warning(
            "COSI bucket endpoint scheme is http; S3 credentials and object data "
            "will be sent in cleartext. Set scheme to https unless the VIP pool "
            "does not serve TLS."
        )
    return scheme


def resolve_vip_pool_endpoint(
    vms_session,
    *,
    vip_pool_name=None,
    vip_pool_fqdn=None,
    tenant_id=None,
):
    """Resolve S3 endpoint host from vip pool name or bare FQDN.

    Call validate_vip_pool_endpoint_params first.
    COSI does not support NFS-style ``{prefix}.{fqdn}`` (VAST S3 treats the
    left label as a virtual-hosted bucket name).
    """
    if vip_pool_fqdn:
        return vip_pool_fqdn
    return vms_session.vippools.get_vip(vip_pool_name=vip_pool_name, tenant_id=tenant_id)


def parse_create_bucket_params(name: str, parameters: dict) -> CreateBucketParams:
    # protobuf ScalarMapContainer.pop(missing, default) ignores default and
    # returns "" for string maps — copy to a real dict first.
    parameters = dict(parameters)

    if (root_export := parameters.pop("root_export", None)) is None:
        raise MissingParameter(param="root_export")
    vip_pool_name = parameters.pop("vip_pool_name", None) or None
    vip_pool_fqdn = parameters.pop("vip_pool_fqdn", None) or None
    validate_vip_pool_endpoint_params(vip_pool_name, vip_pool_fqdn)
    scheme = resolve_bucket_scheme(parameters.pop("scheme", None))
    lifecycle_rules_raw = parameters.pop("lifecycle_rules", None)

    try:
        owner = resolve_owner(parameters, bucket_name=name)
        uid_pool = parse_user_uid_pool(parameters)
    except OwnerConfigError as exc:
        raise Abort(INVALID_ARGUMENT, str(exc)) from exc

    # Claim annotation (via bucket-params webhook) overrides BucketClass max_size.
    claim_max_size = parameters.pop(_PARAM_CLAIM_MAX_SIZE, None) or None
    class_max_size = parameters.pop("max_size", None) or None
    max_size = claim_max_size or class_max_size

    requested_capacity = None
    if max_size:
        try:
            requested_capacity = int(parse_quantity(max_size))
        except ValueError as exc:
            raise Abort(INVALID_ARGUMENT, f"Invalid max_size {max_size!r}: {exc}")
        if requested_capacity <= 0:
            raise Abort(INVALID_ARGUMENT, f"max_size must be positive, got {max_size!r}")

    if len(name) > VAST_MAX_BUCKET_NAME_LENGTH:
        class_max = VAST_MAX_BUCKET_NAME_LENGTH - K8S_UID_LENGTH
        raise Abort(
            INVALID_ARGUMENT,
            f"Bucket name {name!r} has {len(name)} characters; "
            f"maximum allowed is {VAST_MAX_BUCKET_NAME_LENGTH}. "
            f"COSI builds the name as BucketClass name + BucketClaim UID ({K8S_UID_LENGTH} chars). "
            f"Use a BucketClass name of at most {class_max} characters.",
        )

    lifecycle_rules = parse_lifecycle_rules(lifecycle_rules_raw, name)

    source_bucket = parameters.pop(_PARAM_SOURCE_BUCKET, None)
    blocking_raw = parameters.pop(_PARAM_BLOCKING_CLONES, None)
    owner_raw = parameters.pop(_PARAM_BUCKET_OWNER_ENFORCED, None)
    allow_clones_raw = parameters.pop(_PARAM_ALLOW_CLONES, None)
    allow_clones = False
    if allow_clones_raw is not None and str(allow_clones_raw).strip() != "":
        allow_clones = yesno_to_bool(str(allow_clones_raw))

    blocking_clones = False
    bucket_owner_enforced = True
    if source_bucket:
        if not allow_clones:
            raise Abort(
                INVALID_ARGUMENT,
                f"bucket clones require BucketClass parameter {_PARAM_ALLOW_CLONES}=true",
            )
        if blocking_raw is not None:
            blocking_clones = yesno_to_bool(str(blocking_raw))
        if owner_raw is not None:
            bucket_owner_enforced = yesno_to_bool(str(owner_raw))
    elif blocking_raw is not None or owner_raw is not None:
        raise Abort(
            INVALID_ARGUMENT,
            "clone parameters (cosi.vastdata.com/blockingClones, "
            "cosi.vastdata.com/bucketOwnerEnforced) "
            f"require {_PARAM_SOURCE_BUCKET}",
        )

    # Namespaced driver params (vastdata.com/*) must not leak into ensure_s3view kwargs.
    remaining = {
        key: value
        for key, value in parameters.items()
        if "vastdata.com" not in key
    }

    return CreateBucketParams(
        root_export=root_export,
        vip_pool_name=vip_pool_name,
        vip_pool_fqdn=vip_pool_fqdn,
        scheme=scheme,
        lifecycle_rules=lifecycle_rules,
        requested_capacity=requested_capacity,
        source_bucket=source_bucket,
        blocking_clones=blocking_clones,
        bucket_owner_enforced=bucket_owner_enforced,
        owner=owner,
        uid_pool=uid_pool,
        remaining_parameters=remaining,
    )


def provision_bucket_view(vms_session: VmsSession, name: str, params: CreateBucketParams):
    if params.source_bucket:
        return CloneBucketBuilder(
            vms_session=vms_session,
            name=name,
            root_export=params.root_export,
            source_bucket=params.source_bucket,
            blocking_clones=params.blocking_clones,
            bucket_owner_enforced=params.bucket_owner_enforced,
            owner=params.owner,
            uid_pool=params.uid_pool,
            remaining_parameters=params.remaining_parameters,
        ).build()
    return EmptyBucketBuilder(
        vms_session=vms_session,
        name=name,
        root_export=params.root_export,
        owner=params.owner,
        uid_pool=params.uid_pool,
        remaining_parameters=params.remaining_parameters,
    ).build()


def apply_bucket_post_provision(
    vms_session: VmsSession, name: str, view, params: CreateBucketParams
):
    for rule_name, rule_params in params.lifecycle_rules:
        vms_session.s3lifecyclerules.ensure(name=rule_name, view_id=view.id, **rule_params)

    if not params.requested_capacity:
        return
    if existing := vms_session.quotas.one(path=view.path, tenant_id=view.tenant_id):
        if existing.hard_limit not in (None, params.requested_capacity):
            raise Abort(
                ALREADY_EXISTS,
                f"Bucket already exists with different max_size ({existing.hard_limit})",
            )
    else:
        vms_session.quotas.ensure(
            volume_id=name,
            view_path=view.path,
            tenant_id=view.tenant_id,
            requested_capacity=params.requested_capacity,
        )


def build_bucket_endpoint_id(
    vms_session: VmsSession, name: str, view, params: CreateBucketParams
) -> str:
    port = 443 if params.scheme == "https" else 80
    vip = resolve_vip_pool_endpoint(
        vms_session,
        vip_pool_name=params.vip_pool_name,
        vip_pool_fqdn=params.vip_pool_fqdn,
        tenant_id=view.tenant_id,
    )
    return f"{name}@{view.tenant_id}@{params.scheme}://{vip}:{port}"


@dataclass(kw_only=True)
class BucketProvisionBase:
    """Common builder with shared methods/attributes for COSI buckets."""

    vms_session: VmsSession
    name: str
    root_export: str
    owner: OwnerSpec = field(default_factory=OwnerSpec)
    uid_pool: Optional[UserUidPool] = None
    remaining_parameters: dict = field(default_factory=dict)

    def _ensure_bucket_user(self, tenant_id):
        # Cluster-admin secrets omit tenant:. Pin UDB user to view_policy
        # tenant so keys resolve on the same tenant as the view.
        # No pool → omit uid (VAST ≥ 5.4). Pool → random in [min, min+count),
        # skip UIDs already tried this call so retries do not re-roll the same.
        ensure_kwargs = dict(name=self.name, tenant_id=tenant_id)
        if self.uid_pool is None:
            sw_version = self.vms_session.versions.get_sw_version()
            if sw_version < _OMIT_UID_MIN_VMS:
                raise Abort(
                    FAILED_PRECONDITION,
                    "Creating managed bucket owner without uid requires "
                    f"VAST >= 5.4.0 (got {sw_version.dumps()}); set BucketClass "
                    "user_uid_min/user_uid_count (Helm userUidPool) on older clusters",
                )
            self.vms_session.users.ensure(**ensure_kwargs)
            return

        pool = self.uid_pool
        tried: set[int] = set()
        last_error = None
        attempts = min(_UID_CREATE_RETRIES, pool.count)
        for _ in range(attempts):
            uid = randint(pool.min, pool.hi)
            while uid in tried:
                uid = randint(pool.min, pool.hi)
            tried.add(uid)
            try:
                self.vms_session.users.ensure(uid=uid, **ensure_kwargs)
                return
            except ApiError as exc:
                response = exc.response
                if (
                    response is None
                    or response.status_code != 400
                    or not is_uid_collision_message(response.text or "")
                ):
                    raise
                last_error = exc
        raise Abort(
            ABORTED,
            f"Failed to create user {self.name!r}: uid collision in "
            f"[{pool.min}, {pool.hi + 1}) after {len(tried)} attempts",
        ) from last_error

    def _resolve_bucket_owner(self, tenant_id) -> str:
        if self.owner.is_managed:
            self._ensure_bucket_user(tenant_id)
            return self.name
        try:
            return resolve_existing_bucket_owner(self.vms_session, self.owner, tenant_id)
        except OwnerNotFoundError as exc:
            raise Abort(NOT_FOUND, str(exc)) from exc
        except OwnerConfigError as exc:
            raise Abort(INVALID_ARGUMENT, str(exc)) from exc
        except ApiError as exc:
            response = exc.response
            if response is not None:
                message = (response.text or "").strip() or str(exc)
                if response.status_code == 404:
                    raise Abort(NOT_FOUND, message) from exc
                if response.status_code == 400:
                    raise Abort(INVALID_ARGUMENT, message) from exc
            raise

    def _ensure_s3view(self, *, bucket_owner: str, **kwargs):
        view = self.vms_session.views.ensure_s3view(
            bucket_name=self.name,
            root_export=self.root_export,
            bucket_owner=bucket_owner,
            **kwargs,
        )
        existing = getattr(view, "bucket_owner", None)
        if existing not in (None, bucket_owner):
            raise Abort(
                ALREADY_EXISTS,
                f"view {self.name!r} already exists with bucket_owner "
                f"{existing!r}, requested {bucket_owner!r}",
            )
        return view


@final
@dataclass(kw_only=True)
class EmptyBucketBuilder(BucketProvisionBase):
    """Builder for a regular empty COSI bucket (S3 view + bucket owner user)."""

    def build(self):
        remaining = dict(self.remaining_parameters)
        view_policy_name = remaining.pop("view_policy", "s3_default_policy")
        view_policy = self.vms_session.viewpolicies.one(
            name=view_policy_name, fail_if_missing=True
        )
        bucket_owner = self._resolve_bucket_owner(view_policy.tenant_id)
        return self._ensure_s3view(
            bucket_owner=bucket_owner,
            policy_id=view_policy.id,
            tenant_id=view_policy.tenant_id,
            **remaining,
        )


@final
@dataclass(kw_only=True)
class CloneBucketBuilder(BucketProvisionBase):
    """Writable COSI bucket clone via snapshot + GSS + S3 view.

    Snap/stream VMS names are derived from the claim bucket name only
    (cosi-snp-{name}, cosi-strm-{name}). globalsnapstreams.ensure is
    idempotent by name and does not re-validate destination_path on
    retry — same contract as NFS clone builders; one name per bucket claim.

    On partial failure, CreateBucket retry reuses existing snap/GSS by name;
    do not roll them back on transient errors. Full cleanup is
    DriverDeleteBucket (GSS + snap + view + user) or snap expiry (5 min).
    """

    source_bucket: str
    blocking_clones: bool = False
    bucket_owner_enforced: bool = True

    @property
    def dest_path(self) -> str:
        return View.bucket_path(self.root_export, self.name)

    def _assert_source_driver_provisioned(self, source_view):
        """Reject sources whose path is not the driver path for this class root_export."""
        expected_path = View.bucket_path(self.root_export, self.source_bucket)
        actual = (getattr(source_view, "path", None) or "").rstrip("/")
        if actual != expected_path.rstrip("/"):
            raise Abort(
                INVALID_ARGUMENT,
                f"source bucket {self.source_bucket!r} path {actual!r} is not "
                f"the driver path for root_export {self.root_export!r} "
                f"(expected {expected_path!r})",
            )

    def _assert_source_bucket_owner_context(self, source_view):
        """Require source view owner to match this class's bucket-owner mode."""
        src_owner = (getattr(source_view, "bucket_owner", None) or "").strip()
        if self.owner.is_managed:
            # Driver-managed COSI buckets use bucket_owner == S3 bucket name.
            if src_owner != self.source_bucket:
                raise Abort(
                    INVALID_ARGUMENT,
                    f"source bucket {self.source_bucket!r} bucket_owner {src_owner!r} "
                    f"is not in driver-managed owner context "
                    f"(expected {self.source_bucket!r})",
                )
            return
        if src_owner != self.owner.username:
            raise Abort(
                INVALID_ARGUMENT,
                f"source bucket {self.source_bucket!r} bucket_owner {src_owner!r} "
                f"does not match BucketClass bucket_owner {self.owner.username!r}",
            )

    def build(self):
        source_view = self.vms_session.views.one(bucket=self.source_bucket)
        if not source_view:
            raise Abort(NOT_FOUND, f"Unknown source bucket: {self.source_bucket}")

        self._assert_source_driver_provisioned(source_view)
        self._assert_source_bucket_owner_context(source_view)

        remaining = dict(self.remaining_parameters)
        view_policy_name = remaining.pop("view_policy", "s3_default_policy")
        dest_view_policy = self.vms_session.viewpolicies.one(
            name=view_policy_name, fail_if_missing=True
        )
        if dest_view_policy.tenant_id != source_view.tenant_id:
            raise Abort(
                INVALID_ARGUMENT,
                f"view_policy tenant_id {dest_view_policy.tenant_id} does not match "
                f"source bucket tenant_id {source_view.tenant_id}",
            )

        tenant_id = source_view.tenant_id
        source_path = source_view.path

        bucket_owner = self._resolve_bucket_owner(tenant_id)
        try:
            snapshot = self.vms_session.snapshots.ensure(
                name=cosi_clone_snap_name(self.name),
                path=source_path,
                tenant_id=tenant_id,
                expiration_delta=timedelta(minutes=5),
            )
            self.vms_session.globalsnapstreams.ensure(
                name=cosi_clone_stream_name(self.name),
                snapshot_id=snapshot.id,
                destination_path=self.dest_path,
                tenant_id=tenant_id,
                wait=self.blocking_clones,
            )

            remaining.pop("create_dir", None)
            if self.bucket_owner_enforced:
                remaining["s3_object_ownership_rule"] = "BucketOwnerEnforced"

            view = self._ensure_s3view(
                bucket_owner=bucket_owner,
                policy_id=dest_view_policy.id,
                tenant_id=dest_view_policy.tenant_id,
                **remaining,
                create_dir=False,
            )
            if view.path.rstrip("/") != self.dest_path.rstrip("/"):
                raise Abort(
                    ALREADY_EXISTS,
                    f"Bucket {self.name!r} already exists at {view.path!r}, expected {self.dest_path!r}",
                )
            return view
        except Abort:
            raise  # keep bucket owner; existing view may already use it
        except Exception:
            if self.owner.is_managed:
                self.vms_session.users.delete(name=self.name, tenant_id=tenant_id)
            raise
