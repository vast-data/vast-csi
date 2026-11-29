"""Single Kubernetes cluster for CSI e2e (the kubeconfig current-context)."""
from __future__ import annotations

import json
import os

from plumbum import local

from lib.builders.helm import FleetHelmValuesBuilder
from lib.constants import CHARTS_DIR, CSI_NAMESPACE, MGMT_SECRET, csi_plugin_image
from vast_csi.logging import logger
from lib.features import Features
from lib.k8s import K8S, make_k8s as make_k8s_client

_CHART_BY_MARK = {
    "nfs": ["vastcsi"],
    "mtls": ["vastcsi"],
    "block": ["vastblock"],
    "cosi": ["vastcosi"],
}

_FEATURE_BY_MARK = {
    "mtls": Features.MTLS,
}


def charts_for_session(session) -> list[str]:
    override = os.environ.get("E2E_CHARTS")
    if override:
        return [c.strip() for c in override.split(",") if c.strip()]
    charts: list[str] = []
    seen: set[str] = set()
    for item in session.items:
        for mark, names in _CHART_BY_MARK.items():
            if item.get_closest_marker(mark):
                for name in names:
                    if name not in seen:
                        seen.add(name)
                        charts.append(name)
    return charts or ["vastcsi"]


def features_for_session(session) -> Features:
    """Build enabled features from markers on the collected tests."""
    return Features(
        feature
        for mark, feature in _FEATURE_BY_MARK.items()
        if any(item.get_closest_marker(mark) for item in session.items)
    )


_SNAPSHOT_PREREQ_HINT = "Install them with: make install-snapshost-crds"
_COSI_PREREQ_HINT = "Install them with: make install-cosi-crds"


def _require_snapshot_prereqs(kube_cmd) -> None:
    """Fail before helm if snapshot CRDs / controller are missing. Tests never install them."""
    rc, _, _ = kube_cmd["get", "crd", "volumesnapshots.snapshot.storage.k8s.io"].run(retcode=None)
    if rc != 0:
        raise RuntimeError(
            f"Snapshot CRDs are not installed on this cluster. {_SNAPSHOT_PREREQ_HINT}"
        )

    rc, stdout, _ = kube_cmd["get", "deploy", "-A", "-o", "name"].run(retcode=None)
    if rc != 0 or "snapshot-controller" not in (stdout or ""):
        raise RuntimeError(
            "Snapshot CRDs are installed, but snapshot-controller is not. "
            f"VolumeSnapshots will not reconcile until the controller is running. {_SNAPSHOT_PREREQ_HINT}"
        )
    logger.info("Snapshot CRDs and snapshot-controller are present.")


def _require_cosi_prereqs(kube_cmd) -> None:
    """Fail before helm if COSI CRDs / controller are missing. Tests never install them."""
    rc, _, _ = kube_cmd["get", "crd", "bucketclaims.objectstorage.k8s.io"].run(retcode=None)
    if rc != 0:
        raise RuntimeError(
            f"COSI CRDs are not installed on this cluster. {_COSI_PREREQ_HINT}"
        )

    rc, stdout, _ = kube_cmd["get", "deploy", "-A", "-o", "name"].run(retcode=None)
    if rc != 0 or "objectstorage-controller" not in (stdout or ""):
        raise RuntimeError(
            "COSI CRDs are installed, but objectstorage-controller is not. "
            f"BucketClaims will not reconcile until the controller is running. {_COSI_PREREQ_HINT}"
        )
    logger.info("COSI CRDs and objectstorage-controller are present.")


def _is_openshift(kube_cmd) -> bool:
    """Detect OpenShift from its API group, independent of context naming."""
    rc, _, _ = kube_cmd["get", "--raw", "/apis/config.openshift.io/v1"].run(
        retcode=None
    )
    return rc == 0


def _selinux_mount_feature_enabled(kube_cmd) -> bool:
    """True when OpenShift FeatureGate status lists SELinuxMount as enabled."""
    rc, stdout, _ = kube_cmd["get", "featuregate", "cluster", "-o", "json"].run(
        retcode=None
    )
    if rc != 0 or not stdout:
        return False
    data = json.loads(stdout)
    for item in data.get("status", {}).get("featureGates") or []:
        for entry in item.get("enabled") or []:
            if entry.get("name") == "SELinuxMount":
                return True
        for entry in item.get("disabled") or []:
            if entry.get("name") == "SELinuxMount":
                return False
    return False


def install_csi_driver(
    k8s: K8S, system, charts: list[str], *, features: Features
) -> None:
    """helm upgrade --install charts/<chart> -f <generated overlay> -n default."""
    if any(chart in ("vastcsi", "vastblock") for chart in charts):
        _require_snapshot_prereqs(k8s.kubectl)
    if "vastcosi" in charts:
        _require_cosi_prereqs(k8s.kubectl)
    openshift = _is_openshift(k8s.kubectl)
    k8s.selinux_mount = bool(openshift and _selinux_mount_feature_enabled(k8s.kubectl))
    if "vastblock" in charts and openshift:
        if k8s.selinux_mount:
            logger.info("OpenShift FeatureGate SELinuxMount is enabled.")
        else:
            logger.info(
                "OpenShift FeatureGate SELinuxMount is off; "
                "ReadOnlyMany block tests that need MountOption labeling will skip."
            )
    k8s.namespaces.allow_privileged(CSI_NAMESPACE)
    if features.enabled(Features.MTLS) and "vastcsi" in charts:
        k8s.nodes.ensure_tlshd_conf()
    image = csi_plugin_image()
    logger.info(f"CSI plugin image: {image or '(chart default)'}")
    k8s.secrets.ensure(
        name=MGMT_SECRET,
        namespace=CSI_NAMESPACE,
        username=system.username,
        password=system.password,
        endpoint=system.endpoint,
    )

    builder = FleetHelmValuesBuilder.for_fleet(
        system,
        csi_image=csi_plugin_image(),
        features=features,
    )
    if "vastblock" in charts and k8s.selinux_mount:
        logger.info(
            "OpenShift detected; enabling CSIDriver seLinuxMount for vastblock"
        )
        builder.block.with_selinux_mount()

    k8s.helmvalues.install(
        charts_dir=local.path(str(CHARTS_DIR)),
        namespace=CSI_NAMESPACE,
        subst_values_by_chart=builder.result_by_chart(),
        charts=charts,
    )


def _check_cluster_reachable(kube_cmd) -> None:
    """Fail fast with a clear message when the Kubernetes API server is unreachable."""
    rc, _, stderr = kube_cmd["get", "nodes"].run(retcode=None)
    if rc != 0:
        context = local["kubectl"]["config", "current-context"].run(retcode=None)[1].strip()
        raise RuntimeError(
            f"Kubernetes cluster is not reachable (context: {context!r}).\n"
            f"Details: {stderr.strip()}"
        )


def make_k8s() -> K8S:
    k8s = make_k8s_client(helm=True)
    _check_cluster_reachable(k8s.kubectl)
    return k8s
