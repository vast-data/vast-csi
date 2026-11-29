"""Trust boundary for CSI inline ephemeral volumes (Pod volumeAttributes).

Inline EV may create new volumes (create-time attrs from the Pod). It must not
attach to existing volumes via bucket_name / schema / export_path — put those
on a StorageClass and use a PVC or generic ephemeral volume. When strict trust
is on (Helm inlineEphemeralStrictTrust), require a non-global VMS session
(nodePublishSecretRef); chart global / multi-cluster mount is rejected.
"""

from __future__ import annotations

from typing import Mapping, Optional

from vast_csi.csi_types import INVALID_ARGUMENT, PERMISSION_DENIED
from vast_csi.exceptions import Abort

# Attach-to-existing knobs: forbidden on inline EV (create-time attrs stay allowed).
_INLINE_EV_FORBIDDEN_PARAMS = frozenset(
    {
        "bucket_name",
        "export_path",
        "schema",
    }
)

EV_REQUIRES_NODE_PUBLISH_SECRET = (
    "CSI inline ephemeral volumes require nodePublishSecretRef "
    "(a per-volume VMS credentials Secret); the chart global VMS secret is not used"
)

EV_ATTACH_FORBIDDEN = (
    "CSI inline ephemeral volumeAttributes must not attach to an existing volume "
    "({keys}); put bucket_name / export_path on a StorageClass and use a PVC "
    "or generic ephemeral volume"
)


def assert_inline_ev_attach_forbidden(params: Optional[Mapping] = None) -> None:
    """Raise Abort if *params* try to attach to an existing volume on inline EV."""
    if not params:
        return
    bad = sorted(key for key in params if key in _INLINE_EV_FORBIDDEN_PARAMS)
    if not bad:
        return
    raise Abort(
        INVALID_ARGUMENT,
        EV_ATTACH_FORBIDDEN.format(keys=", ".join(bad)),
    )


def require_ev_vms_session(vms_session) -> None:
    """Fail closed unless EV has a non-global (nodePublishSecretRef / volume-secret) session."""
    # Missing flag → reject (fail closed). Do not default False.
    if not vms_session or getattr(vms_session, "from_global_secret", True):
        raise Abort(PERMISSION_DENIED, EV_REQUIRES_NODE_PUBLISH_SECRET)


def enforce_inline_ev_trust(vms_session, params: Optional[Mapping] = None, *, strict: bool) -> None:
    """Apply both inline-EV trust gates when *strict* (Helm inlineEphemeralStrictTrust)."""
    if not strict:
        return
    require_ev_vms_session(vms_session)
    assert_inline_ev_attach_forbidden(params)
