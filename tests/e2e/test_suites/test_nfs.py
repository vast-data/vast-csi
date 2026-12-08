"""NFS / vastcsi chart test bodies."""
from datetime import datetime
import copy
import json
import os
import random
import string

import pytest
from vast_csi.common.iterables import grouped
from lib.random_names import random_nice_name
from vast_csi.common.timing import wait
from vast_csi.common.units import MINUTE, GiB
from vast_csi.utils import is_valid_ip, normalize_ip
from plumbum import FG

from lib.builders.helm.csi import VastCsiHelmValuesBuilder
from lib.builders.storage import PVCBuilder, StorageClassBuilder, VolumeSnapshotBuilder
from lib.builders.workloads import DeploymentBuilder, PodBuilder, StatefulSetBuilder
from lib.k8s.csi_metrics import CONTROLLER_APP, NODE_APP, CsiPluginPod, scrape_all
from lib.constants import (
    BUSYBOX_IMAGE,
    CSI_QUOTA_PREFIX,
    MGMT_SECRET,
    NFS_MOUNT_OPTIONS,
    ROOT_EXPORT,
    NFS_SNAPSHOT_CLASS,
    VIEW_POLICY_NAME,
    VIPPOOL_NAME,
    nfs_storage_class,
)
from lib.logging import logger

from e2e.test_suites.common import (
    assert_text_in_logs,
    container_env,
    files_in_pod,
    make_writer_pod,
    parse_iso_date,
    pod_logs,
    read_in_pod,
)


def csi_quota_for_pvc(system, pvc_claim):
    """Return the VAST quota for a bound PVC, or None if not found."""
    pvc_name = pvc_claim.metadata.name
    vol_name = getattr(pvc_claim.spec, "volumeName", None) or ""
    by_pvc = system.quotas.single(
        lambda q: q.name.startswith(CSI_QUOTA_PREFIX) and pvc_name in q.name
    )
    if by_pvc:
        return by_pvc
    if vol_name:
        return system.quotas.single(
            lambda q: q.name.startswith(CSI_QUOTA_PREFIX) and vol_name in q.name
        )
    return None


# ---------------------------------------------------------------------------
# Test bodies
# ---------------------------------------------------------------------------

@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_basic_apps_and_pvcs(system, k8s):
    replicas_rwo = 1
    replicas_rwx = 3
    labels = dict(run=random_nice_name())
    storage_class_name = nfs_storage_class()

    pvc_rwo = PVCBuilder.new(access_modes=['ReadWriteOnce'], storage_class_name=storage_class_name, storage='1Gi')
    pvc_rwx = PVCBuilder.new(access_modes=['ReadWriteMany'], storage_class_name=storage_class_name, storage='2Gi')
    k8s.pvcs.create(pvc_rwo)
    k8s.pvcs.create(pvc_rwx)
    pvcs = [pvc_rwo, pvc_rwx]

    deployment_replicas = [replicas_rwo, replicas_rwx]
    k8s.deployments.create(DeploymentBuilder.new(pvc=pvc_rwo.name, replicas=replicas_rwo, extra_labels=labels))
    k8s.deployments.create(DeploymentBuilder.new(pvc=pvc_rwx.name, replicas=replicas_rwx, extra_labels=labels))
    extra_sc = nfs_storage_class(1)
    pvc_extra = PVCBuilder.new(access_modes=['ReadWriteOnce'], storage_class_name=extra_sc, storage='1Gi')
    k8s.pvcs.create(pvc_extra)
    pvcs.append(pvc_extra)
    k8s.deployments.create(DeploymentBuilder.new(pvc=pvc_extra.name, replicas=replicas_rwo, extra_labels=labels))
    deployment_replicas.append(replicas_rwo)
    try:
        expected_apps = sum(deployment_replicas)
        apps = k8s.pods.wait(
            timeout=MINUTE * 5, labels=labels, error_msg=f"not all pods out of {expected_apps} are running.",
        )
        assert expected_apps == len(apps)
    except Exception:
        for pod in k8s.pods.get(labels=labels):
            pod_name = pod.metadata.name
            logger.info(f"--- {pod_name} ---")
            k8s.pods.describe(name=pod_name)
        raise
    finally:
        k8s.kubectl["get", "-o", "wide", "pods,pvc,events"] & FG
    claims = k8s.pvcs.get(name=[p.name for p in pvcs])
    apps_by_pvc = grouped(
        apps,
        lambda app: app.spec.volumes[0].persistentVolumeClaim.claimName,
        lambda app: app.metadata.name,
    )
    logger.info("checking volume contents via pods")
    for claim in claims:
        logger.info(f"Checking {claim.spec.volumeName}")
        app_names = set(apps_by_pvc[claim.metadata.name])
        sample_pod = next(iter(app_names))
        found = files_in_pod(k8s, sample_pod)
        missing = app_names - found
        assert not missing, (
            f"Missing app files in volume {claim.spec.volumeName}: {missing} (found {found})"
        )
        logger.info(f"  - Found {len(found)} app files - all good!")

    pvc = claims[0]
    first_quota = wait(
        MINUTE,
        lambda: csi_quota_for_pvc(system, pvc),
        message=f"no CSI quota for {pvc.metadata.name!r} (volume {pvc.spec.volumeName!r})",
    )
    logger.info(f"Checking volume expansion via {pvc.metadata.name} ({first_quota.hard_limit=})")

    assert first_quota.name.startswith('csi:')
    assert first_quota.hard_limit < 2 * GiB
    pvc.spec.resources.requests.storage = '5Gi'
    k8s.pvcs.apply([pvc])

    wait(
        MINUTE,
        lambda: (q := csi_quota_for_pvc(system, pvc)) is not None and q.hard_limit >= 5 * GiB,
        message=f"{first_quota} hasn't been expanded",
    )
    first_quota = csi_quota_for_pvc(system, pvc)
    logger.info(f"Quota expanded: {first_quota.hard_limit}")

    extra_pvc = claims[-1]
    last_quota = csi_quota_for_pvc(system, extra_pvc)
    assert last_quota is not None, f"no CSI quota for {extra_pvc.metadata.name!r}"
    assert last_quota.name.startswith('csi:2:')

    views = system.views
    assert any(first_quota.path == v.path for v in views)
    assert any(last_quota.path == v.path for v in views)


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_ephemeral_volumes(system, k8s):
    suffix = random_nice_name(max_length=24)
    pod_name = f"ev-pod-{suffix}"
    volume = {
        "name": "my-eph-vol",
        "csi": {
            "driver": "csi.vastdata.com",
            "nodePublishSecretRef": {"name": MGMT_SECRET},
            "volumeAttributes": {
                "size": "1G",
                "root_export": ROOT_EXPORT,
                "vip_pool_name": VIPPOOL_NAME,
                "view_policy": VIEW_POLICY_NAME,
                "mount_options": ",".join(NFS_MOUNT_OPTIONS),
            },
        },
    }
    k8s.pods.create(
        PodBuilder.new(name=pod_name, container_name="my-frontend",
                       image=BUSYBOX_IMAGE)
        .with_volume("my-eph-vol", "/shared", volume)
    )
    k8s.pods.wait(
        timeout=MINUTE,
        name=pod_name,
        error_msg=f"the pod {pod_name!r} was not moved to the running state within the allotted period",
    )
    quota = wait(MINUTE, lambda: system.quotas.single(lambda q: pod_name in q.name), message=f"no quota for {pod_name}")
    wait(90, lambda: quota.used_capacity > 0, message=f"{quota} is still empty")
    k8s.pods.delete(name=pod_name)
    wait(MINUTE, lambda: quota.was_removed, message=f"{quota} is still there")


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_snapshot_restore(system, k8s):
    suffix = random_nice_name(max_length=24)
    snap_name = f"snap-restore-{suffix}"
    vol_name = f"vol-restore-{suffix}"
    restore_pvc_name = f"pvc-restore-{suffix}"
    storage_class_name = nfs_storage_class()
    snap_class = NFS_SNAPSHOT_CLASS

    k8s.pvcs.create(PVCBuilder.new(name=vol_name, access_modes=["ReadWriteOnce"],
                                   storage_class_name=storage_class_name, storage="1Gi"))
    sts_name = f"test-app-{suffix}"
    k8s.sts.create(StatefulSetBuilder.new(name=sts_name, pvc=vol_name, replicas=1))

    expected_pod_name = f"{sts_name}-0"
    k8s.pods.wait(
        timeout=90,
        name=expected_pod_name,
        error_msg=f"the pod {expected_pod_name!r} was not moved to the running state within the allotted period",
    )
    logger.info("Apps deployed")

    k8s.volumesnapshots.create(VolumeSnapshotBuilder.new(
        name=snap_name, pvc_name=vol_name, snapshot_class_name=snap_class,
    ))
    with logger.indented("waiting for snapshot"):
        uid = k8s.volumesnapshots.wait(
            timeout=5 * MINUTE, name=snap_name, error_msg=f"no '{snap_name}'",
        )['metadata']['uid']
        wait(5 * MINUTE, lambda: system.snapshots.single(lambda s: uid in s.name),
             message=f"no snapshot for {uid}")

    snap_source = {"name": snap_name, "kind": "VolumeSnapshot", "apiGroup": "snapshot.storage.k8s.io"}
    k8s.pvcs.create(
        PVCBuilder.new(name=restore_pvc_name, access_modes=['ReadWriteOnce'],
                       storage_class_name=storage_class_name, storage='1Gi')
        .with_data_source(**snap_source)
    )
    restore_sts_name = f"restore-{suffix}"
    k8s.sts.create(StatefulSetBuilder.new(name=restore_sts_name, pvc=restore_pvc_name,
                                          replicas=1, command=["sleep", "600"]))
    expected_pods = [f"{restore_sts_name}-0"]

    restore_pvc2_name = f"restore-pvc2-{suffix}"
    k8s.pvcs.create(
        PVCBuilder.new(name=restore_pvc2_name, access_modes=['ReadOnlyMany'],
                       storage_class_name=storage_class_name, storage='1Gi')
        .with_data_source(**snap_source)
    )
    restore_sts2_name = f"restore2-{suffix}"
    k8s.sts.create(StatefulSetBuilder.new(name=restore_sts2_name, pvc=restore_pvc2_name,
                                          replicas=1, command=["sleep", "600"]))
    expected_pods.append(f"{restore_sts2_name}-0")

    k8s.pods.wait(
        timeout=90,
        name=tuple(expected_pods),
        error_msg=f"the pod(s) {expected_pods!r} was not moved to the running state within the allotted period",
    )

    snap_content_data = k8s.volumesnapshotcontents.get()[0]
    assert snap_content_data.status.readyToUse is True
    assert snap_content_data.spec.driver == 'csi.vastdata.com'

    for pod in expected_pods:
        date = read_in_pod(k8s, pod, f"/shared/{expected_pod_name}")
        dt = parse_iso_date(date)
        assert isinstance(dt, datetime)



@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_long_snapshot_name_truncates(system, k8s):
    """Long project + snapshot names must still create a VMS snap (name <= 128)."""
    suffix = random_nice_name(max_length=16)
    # Pad with a random letter so each run gets a unique truncated quota name.
    # A fixed filler like "n"*50 always collides on VAST after a failed run.
    pad = random.choice(string.ascii_lowercase)
    ns = ("e2e-long-snap-" + pad * 50)[:63]
    snap_name = ("long-snap-" + pad * 60)[:63]
    vol_name = f"vol-long-{suffix}"
    storage_class_name = nfs_storage_class()
    snap_class = NFS_SNAPSHOT_CLASS

    # Formatted default name csi:{id}:{namespace}:{name} would exceed VMS 128-char limit.
    assert len(ns) + len(snap_name) + len("csi-") + 36 + 2 > 128

    k8s.namespaces.ensure(ns)
    k8s.namespaces.allow_privileged(ns)

    k8s.pvcs.create(
        PVCBuilder.new(
            name=vol_name,
            access_modes=["ReadWriteOnce"],
            storage_class_name=storage_class_name,
            storage="1Gi",
        ).with_namespace(ns)
    )
    sts_name = f"app-long-{suffix}"
    k8s.sts.create(
        StatefulSetBuilder.new(name=sts_name, pvc=vol_name, replicas=1).with_namespace(ns)
    )
    expected_pod_name = f"{sts_name}-0"
    k8s.pods.wait(
        timeout=90,
        name=expected_pod_name,
        namespace=ns,
        error_msg=f"the pod {expected_pod_name!r} was not moved to the running state within the allotted period",
    )

    k8s.volumesnapshots.create(
        VolumeSnapshotBuilder.new(
            name=snap_name, pvc_name=vol_name, snapshot_class_name=snap_class,
        ).with_namespace(ns)
    )
    with logger.indented("waiting for long-named snapshot"):
        uid = k8s.volumesnapshots.wait(
            timeout=5 * MINUTE,
            name=snap_name,
            namespace=ns,
            error_msg=f"no '{snap_name}'",
        )["metadata"]["uid"]
        vms_snap = wait(
            5 * MINUTE,
            lambda: system.snapshots.single(lambda s: uid in s.name),
            message=f"no snapshot for {uid}",
        )

    assert vms_snap is not None
    assert len(vms_snap.name) <= 128, (
        f"VMS snapshot name length {len(vms_snap.name)} exceeds 128: {vms_snap.name!r}"
    )



@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_retain_policy(k8s):
    storage_class_name = nfs_storage_class(1)

    suffix = random_nice_name(max_length=24)
    pvc1_name = f"vast-pvc-{suffix}-1"
    pvc2_name = f"vast-pvc-{suffix}-2"

    k8s.pvcs.create(PVCBuilder.new(name=pvc1_name, access_modes=['ReadWriteOnce'],
                                   storage_class_name=storage_class_name, storage='1Gi'))
    pvc = k8s.pvcs.wait(name=pvc1_name, error_msg="The Bound status was not attained by the PVC.")
    k8s.pvcs.delete(name=pvc1_name)
    k8s.pvcs.wait(name=pvc1_name, condition="Deleted")
    pv = k8s.pvs.get(name=pvc.spec.volumeName)
    assert pv.status.phase == "Released"

    k8s.kubectl["patch", "pv", pv.metadata.name, "-p", '{"spec":{"claimRef": null}}'] & FG
    assert k8s.pvs.get(name=pvc.spec.volumeName).status.phase == "Available"

    k8s.pvcs.create(
        PVCBuilder.new(name=pvc2_name, access_modes=['ReadWriteOnce'],
                       storage_class_name=storage_class_name, storage='1Gi')
        .with_volume_name(pv.metadata.name)
    )
    k8s.pvcs.wait(name=pvc2_name, error_msg="The Bound status was not attained by the PVC.")
    assert k8s.pvs.get(name=pv.metadata.name).status.phase == "Bound"

    sts_name = f"retain-app-{suffix}"
    k8s.sts.create(StatefulSetBuilder.new(name=sts_name, pvc=pvc2_name, replicas=1))
    expected_pod_name = f"{sts_name}-0"
    k8s.pods.wait(
        timeout=90,
        name=expected_pod_name,
        error_msg=f"the pod {expected_pod_name!r} was not moved to the running state within the allotted period",
    )

    # Pod Ready can race the first date write on a rebound Retain volume.
    date = wait(
        MINUTE,
        lambda: read_in_pod(k8s, expected_pod_name, f"/shared/{expected_pod_name}"),
        message=f"pod {expected_pod_name!r} wrote nothing to its retained volume",
    )
    dt = parse_iso_date(date)
    assert isinstance(dt, datetime)


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_clone_volume(k8s):
    storage_class_name = nfs_storage_class(1)

    suffix = random_nice_name(max_length=24)
    pvc_name = f"pvc-clone-{suffix}"
    sts_name = f"sts-clone-{suffix}"

    k8s.pvcs.create(PVCBuilder.new(name=pvc_name, access_modes=["ReadWriteOnce"],
                                   storage_class_name=storage_class_name, storage="1Gi"))
    k8s.sts.create(StatefulSetBuilder.new(name=sts_name, pvc=pvc_name, replicas=1))
    source_pod_name = f"{sts_name}-0"
    k8s.pods.wait(
        timeout=90,
        name=source_pod_name,
        error_msg=f"the pod {source_pod_name!r} was not moved to the running state within the allotted period",
    )
    logger.info("Apps deployed")

    k8s.sts.delete(name=sts_name)
    k8s.pods.wait(
        name=source_pod_name,
        error_msg=f"the pod {source_pod_name!r} was not deleted within the allotted period",
        condition="Deleted",
    )

    clone_pvc_name = f"pvc-clone-{suffix}-copy"
    k8s.pvcs.create(
        PVCBuilder.new(name=clone_pvc_name, access_modes=["ReadWriteOnce"],
                       storage_class_name=storage_class_name, storage="1Gi")
        .with_data_source(name=pvc_name, kind="PersistentVolumeClaim")
    )
    k8s.pvcs.wait(name=clone_pvc_name, error_msg="The Bound status was not attained by the PVC.")

    clone_sts_name = f"sts-clone-{suffix}-copy"
    k8s.sts.create(StatefulSetBuilder.new(name=clone_sts_name, pvc=clone_pvc_name,
                                          replicas=1, command=["sleep", "600"]))
    clone_pod_name = f"{clone_sts_name}-0"
    k8s.pods.wait(
        timeout=90,
        name=clone_pod_name,
        error_msg=f"the pod {clone_pod_name!r} was not moved to the running state within the allotted period",
    )

    date = read_in_pod(k8s, clone_pod_name, f"/shared/{source_pod_name}")
    dt = parse_iso_date(date)
    assert isinstance(dt, datetime)


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_reschedule_normal(k8s):
    """Reschedule an NFS RWO volume node A → node B under continuous IO (VCSI-591).

    Writer keeps the mount busy so NodeUnpublishVolume may briefly hit umount
    EBUSY (exit 16).  Kubelet must retry until the volume detaches and the pod
    reaches Running on the target node within 3 minutes.  Final outcome must be
    success — transient EBUSY alone is not a failure.
    """
    storage_class = nfs_storage_class()
    suffix = random_nice_name(max_length=24)
    pvc_name = f"nfs-pvc-{suffix}"
    pod_name = f"nfs-pod-{suffix}"

    node_names = k8s.nodes.names()
    if len(node_names) < 2:
        pytest.skip(f"Expected 2+ nodes for reschedule test, found: {node_names}")

    k8s.pvcs.create(PVCBuilder.new(
        name=pvc_name,
        access_modes=["ReadWriteOnce"],
        storage_class_name=storage_class,
        storage="2Gi",
    ))
    k8s.pvcs.wait(timeout=3 * MINUTE, name=pvc_name, error_msg=f"PVC {pvc_name!r} did not bind")

    write_cmd = [
        "sh", "-c",
        "while true; do "
        "dd if=/dev/zero of=/shared/stress bs=1M count=32 conv=notrunc oflag=dsync 2>&1 || exit 1; "
        "done",
    ]
    pod_builder = (
        PodBuilder.new(
            name=pod_name,
            container_name="writer",
            image=BUSYBOX_IMAGE,
            command=write_cmd,
        )
        .with_volume(
            "nfs-data", "/shared",
            {"name": "nfs-data", "persistentVolumeClaim": {"claimName": pvc_name}},
        )
        .with_spec(nodeSelector={"kubernetes.io/hostname": node_names[0]})
    )
    k8s.pods.create(pod_builder)
    k8s.pods.wait(timeout=5 * MINUTE, name=pod_name, error_msg=f"Pod {pod_name!r} did not start")
    logger.info(f"Pod running on {node_names[0]!r}, rescheduling to {node_names[1]!r}")

    # Delete without waiting; immediately recreate on target (EBUSY overlap path).
    k8s.pods.delete(name=pod_name)
    pod_builder = pod_builder.with_spec(nodeSelector={"kubernetes.io/hostname": node_names[1]})
    k8s.pods.create(pod_builder)
    second_pod = k8s.pods.wait(
        timeout=3 * MINUTE,
        name=pod_name,
        error_msg=(
            f"Pod {pod_name!r} did not reschedule to {node_names[1]!r} within 3 min "
            f"(possible NodeUnpublishVolume / umount hang regression)"
        ),
    )
    assert second_pod.spec.nodeName == node_names[1], (
        f"Expected pod on {node_names[1]!r}, got {second_pod.spec.nodeName!r}"
    )
    logger.info(f"Normal NFS reschedule verified: {node_names[0]!r} -> {node_names[1]!r}")


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_local_volume_deletion(system, k8s):
    """DeleteVolume local-mount path (trash REST off).

    Helm ``dontUseTrashApi`` plus a temporarily disabled VMS trash folder force
    the controller to mount a temporary NFS alias and rmdir the volume instead
    of REST ``folders/delete_folder``. Mount flags are the chart default
    ``vers=3,nolock`` (NFS aliases are not visible over NFSv4).
    """
    chart = k8s.helmvalues.vastcsi
    original_values = copy.deepcopy(chart.memoized_values)
    original_values.setdefault("dontUseTrashApi", False)

    overridden_values = (
        VastCsiHelmValuesBuilder(copy.deepcopy(original_values))
        .with_local_deletion()
        .result()
    )

    controller_labels = {
        "app": "csi-vast-controller",
        "app.kubernetes.io/name": "vastcsi",
    }

    system.clusters.ensure_trash_state(False)
    try:
        chart.upgrade(overridden_values)

        def _local_deletion_env():
            return container_env(
                k8s,
                container="csi-vast-plugin",
                labels=controller_labels,
            )

        # Confirm the rolled controller actually carries the override (not a
        # stale Terminating pod still labeled Ready during helm reinstall).
        env = wait(
            2 * MINUTE,
            lambda: (
                e
                if (e := _local_deletion_env()).get("X_CSI_DONT_USE_TRASH_API") == "true"
                else None
            ),
            message="vastcsi controller never got X_CSI_DONT_USE_TRASH_API=true after helm upgrade",
        )
        assert env.get("X_CSI_DELETION_MOUNT_OPTIONS") == "vers=3,nolock"
        assert env.get("X_CSI_DELETION_VIP_POOL_NAME") == VIPPOOL_NAME
        assert env.get("X_CSI_DELETION_VIEW_POLICY") == VIEW_POLICY_NAME

        suffix = random_nice_name(max_length=24)
        pvc_name = f"pvc-localdel-{suffix}"
        sts_name = f"sts-localdel-{suffix}"
        storage_class_name = nfs_storage_class()

        k8s.pvcs.create(PVCBuilder.new(
            name=pvc_name,
            access_modes=["ReadWriteOnce"],
            storage_class_name=storage_class_name,
            storage="1Gi",
        ))
        k8s.sts.create(StatefulSetBuilder.new(name=sts_name, pvc=pvc_name, replicas=1))
        pod_name = f"{sts_name}-0"
        k8s.pods.wait(
            timeout=2 * MINUTE,
            name=pod_name,
            error_msg=f"the pod {pod_name!r} did not start",
        )
        pvc = k8s.pvcs.wait(name=pvc_name, error_msg=f"PVC {pvc_name!r} did not bind")
        quota = wait(
            MINUTE,
            lambda: csi_quota_for_pvc(system, pvc),
            message=f"no CSI quota for {pvc_name!r}",
        )
        volume_path = quota.path
        logger.info(f"Local-delete volume path {volume_path} quota {quota.name}")

        k8s.sts.delete(name=sts_name)
        k8s.pods.wait(
            name=pod_name,
            condition="Deleted",
            error_msg=f"the pod {pod_name!r} was not deleted",
        )
        k8s.pvcs.delete(name=pvc_name, wait=False)
        k8s.pvcs.wait(
            timeout=5 * MINUTE,
            name=pvc_name,
            condition="Deleted",
            error_msg=f"PVC {pvc_name!r} did not finish DeleteVolume (local NFS4 mount)",
        )
        wait(
            2 * MINUTE,
            lambda: csi_quota_for_pvc(system, pvc) is None,
            message=f"CSI quota {quota.name!r} still present after local delete",
        )
        wait(
            MINUTE,
            lambda: not any(v.path == volume_path for v in system.views),
            message=f"VAST view {volume_path} still present after local delete",
        )
        assert_text_in_logs(
            k8s,
            "Use local mounting to delete",
            labels=controller_labels,
            container="csi-vast-plugin",
        )
        logger.info("Local NFS4 DeleteVolume verified")
    except Exception:
        try:
            logger.error(
                "controller plugin logs before helm restore:\n%s",
                pod_logs(
                    k8s,
                    labels=controller_labels,
                    container="csi-vast-plugin",
                ),
            )
        except Exception:
            logger.exception("could not dump controller plugin logs")
        raise
    finally:
        try:
            chart.upgrade(original_values)
        finally:
            system.clusters.ensure_trash_state(True)


# ---------------------------------------------------------------------------
# Prometheus metrics (docs/METRICS_REFERENCE.md)
# ---------------------------------------------------------------------------

METRICS_TIMEOUT = 2 * MINUTE

XPRT_AGGREGATE_METRICS = {
    "csi_node_nfs_xprt_total",
    "csi_node_nfs_xprt_connected",
    "csi_node_nfs_xprt_pending_requests_total",
    "csi_node_nfs_xprt_backlog_total",
    "csi_node_nfs_xprt_unhealthy",
}
XPRT_PER_DESTINATION_METRICS = (
    "csi_node_nfs_xprt_connected_state",
    "csi_node_nfs_xprt_congested_state",
    "csi_node_nfs_xprt_locked_state",
    "csi_node_nfs_xprt_pending_requests",
    "csi_node_nfs_xprt_backlog_depth",
    "csi_node_nfs_xprt_mounts",
)


def _wait_counter_increase(pods, name, before, what, **labels):
    """Wait until *name* (summed over *pods*) rises above its value in the *before* snapshot."""
    baseline = before.value(name, **labels)

    def increased():
        current = scrape_all(pods).value(name, **labels)
        return current if current > baseline else False

    return wait(
        METRICS_TIMEOUT, increased,
        message=f"{name}{labels} never rose above {baseline} after {what}",
    )


def _assert_histogram_consistent(snapshot, name, **labels):
    count = snapshot.value(f"{name}_count", **labels)
    assert count > 0, f"{name}{labels} has no observations"
    assert snapshot.value(f"{name}_bucket", le="+Inf", **labels) == count, (
        f"{name}{labels}: +Inf bucket != _count"
    )
    assert snapshot.value(f"{name}_sum", **labels) >= 0


def _wait_rpc_recorded(pods, before, method, what, grpc_status_code="OK", **labels):
    """csi_plugin_operations_total and csi_plugin_operations_seconds both record *method*."""
    labels = dict(method_name=method, grpc_status_code=grpc_status_code, **labels)
    _wait_counter_increase(pods, "csi_plugin_operations_total", before, what, **labels)
    _wait_counter_increase(pods, "csi_plugin_operations_seconds_count", before, what, **labels)
    _assert_histogram_consistent(scrape_all(pods), "csi_plugin_operations_seconds", **labels)


def _wait_mount_op_recorded(node, before, op, what):
    """csi_node_{mount,umount}_* record a successful NFS operation on this node."""
    labels = dict(operation_type="nfs", hostname=node.node_name)
    _wait_counter_increase([node], f"csi_node_{op}_operations_total", before, what, status="success", **labels)
    _wait_counter_increase([node], f"csi_node_{op}_duration_seconds_count", before, what, **labels)
    _assert_histogram_consistent(node.scrape(), f"csi_node_{op}_duration_seconds", **labels)


def _xprt_flags(state: str) -> set[str]:
    return set(state.removeprefix("state=").split())


def _wait_xprt_destination(node, vip):
    """Wait for per-destination xprt gauges for *vip* that agree with the node's CSI mounts."""
    def ready():
        snap = node.scrape()
        expected_mounts = sum(1 for m in node.csi_nfs_mounts() if m.addr == vip)
        reported = snap.value("csi_node_nfs_xprt_mounts", destination=vip)
        if expected_mounts and reported == expected_mounts:
            return snap
        logger.info(
            f"xprt destination {vip}: mounts reported={reported} expected={expected_mounts}, "
            f"destinations={sorted(snap.label_values('csi_node_nfs_xprt_mounts', 'destination'))}"
        )
        return False

    snap = wait(
        METRICS_TIMEOUT, ready,
        message=f"csi_node_nfs_xprt_mounts{{destination={vip!r}}} never matched the CSI mounts on {node.node_name}",
    )
    for name in XPRT_PER_DESTINATION_METRICS:
        assert len(snap.series(name, destination=vip)) == 1, f"expected one {name} series for {vip}"
    assert snap.value("csi_node_nfs_xprt_connected_state", destination=vip) == 1, (
        f"a transport to {vip} is not CONNECTED+BOUND"
    )
    assert snap.value("csi_node_nfs_xprt_congested_state", destination=vip) in (0, 1)
    assert snap.value("csi_node_nfs_xprt_locked_state", destination=vip) in (0, 1)
    assert snap.value("csi_node_nfs_xprt_pending_requests", destination=vip) >= 0
    assert snap.value("csi_node_nfs_xprt_backlog_depth", destination=vip) >= 0

    assert snap.value("csi_node_nfs_xprt_total") >= 1
    assert snap.value("csi_node_nfs_xprt_connected") >= 1
    _assert_xprt_snapshot_consistent(snap)
    return snap


def _assert_xprt_snapshot_consistent(snap):
    """Aggregate and per-destination xprt gauges come from the same transports in one scrape, so they must agree exactly."""
    destinations = snap.label_values("csi_node_nfs_xprt_mounts", "destination")
    non_ip = sorted(d for d in destinations if not is_valid_ip(d))
    assert not non_ip, f"xprt destination labels must be resolved IPs, got {non_ip}"
    for name in XPRT_PER_DESTINATION_METRICS:
        assert snap.label_values(name, "destination") == destinations, (
            f"{name} destinations {sorted(snap.label_values(name, 'destination'))} != {sorted(destinations)}"
        )

    for total_name, per_dest_name in (
        ("csi_node_nfs_xprt_pending_requests_total", "csi_node_nfs_xprt_pending_requests"),
        ("csi_node_nfs_xprt_backlog_total", "csi_node_nfs_xprt_backlog_depth"),
    ):
        assert snap.value(total_name) == snap.value(per_dest_name), (
            f"{total_name}={snap.value(total_name)} != sum of {per_dest_name}={snap.value(per_dest_name)}"
        )

    total = snap.value("csi_node_nfs_xprt_total")
    connected = snap.value("csi_node_nfs_xprt_connected")
    unhealthy = snap.value("csi_node_nfs_xprt_unhealthy")
    assert 0 <= connected <= total, f"xprt_connected={connected} outside [0, xprt_total={total}]"
    assert 0 <= unhealthy <= total, f"xprt_unhealthy={unhealthy} outside [0, xprt_total={total}]"
    assert total >= len(destinations), f"xprt_total={total} < {len(destinations)} destinations"
    if all(snap.value("csi_node_nfs_xprt_connected_state", destination=d) == 1 for d in destinations):
        assert connected == total, (
            f"every destination reports connected_state=1 but xprt_connected={connected} != xprt_total={total}"
        )


def _wait_xprt_totals_match_sysfs(node):
    """xprt_total / xprt_connected and per-destination connected_state agree with live sunrpc sysfs.

    connected_state is 1 only when every live transport to the destination is CONNECTED and BOUND.
    Returns the live transports, or None when the kernel has no xprt-switches sysfs.
    """
    if node.sunrpc_transports() is None:
        logger.warning(f"{node.node_name}: no /sys/kernel/sunrpc/xprt-switches; sysfs cross-check skipped")
        return None

    def matches():
        snap = node.scrape()
        destinations = snap.label_values("csi_node_nfs_xprt_mounts", "destination")
        live = [
            t for t in node.sunrpc_transports()
            if t["dstaddr"] and "CLOSED" not in _xprt_flags(t["state"])
            and normalize_ip(t["dstaddr"]) in destinations
        ]
        connected = sum(1 for t in live if "CONNECTED" in _xprt_flags(t["state"]))
        total, reported_connected = snap.value("csi_node_nfs_xprt_total"), snap.value("csi_node_nfs_xprt_connected")
        expected_state = {
            dest: int(all(
                {"CONNECTED", "BOUND"} <= _xprt_flags(t["state"])
                for t in live if normalize_ip(t["dstaddr"]) == dest
            ))
            for dest in destinations
        }
        reported_state = {
            dest: snap.value("csi_node_nfs_xprt_connected_state", destination=dest) for dest in destinations
        }
        if total == len(live) and reported_connected == connected and reported_state == expected_state:
            _assert_xprt_snapshot_consistent(snap)
            return live
        logger.info(
            f"xprt metrics differ from sysfs: total={total}/{len(live)} connected={reported_connected}/{connected} "
            f"connected_state={reported_state}/{expected_state}"
        )
        return False

    return wait(METRICS_TIMEOUT, matches, message=f"xprt totals on {node.node_name} never matched sunrpc sysfs")


def _wait_xprt_destination_released(node, vip, mounts_before):
    """After an unmount the destination's mount count drops; at zero all its series are removed."""
    def released():
        snap = node.scrape()
        if mounts_before > 1:
            return snap.value("csi_node_nfs_xprt_mounts", destination=vip) < mounts_before
        return not any(snap.series(name, destination=vip) for name in XPRT_PER_DESTINATION_METRICS)

    wait(METRICS_TIMEOUT, released,
         message=f"xprt series for {vip} were not updated/removed after unmount (had {mounts_before} mounts)")


def _run_metrics_volume_lifecycle(k8s, storage_class_name, suffix):
    """Provision, mount, unmount and delete one volume, checking every metric along the way.

    Returns (mount, live sunrpc transports to the mount's destination or None).
    """
    node_name = k8s.nodes.names()[0]
    node = CsiPluginPod.find(k8s, NODE_APP, node_name=node_name)
    controllers = CsiPluginPod.find_all(k8s, CONTROLLER_APP)
    pvc_name = f"pvc-metrics-{suffix}"
    pod_name = f"metrics-{suffix}"

    node_before, ctrl_before = node.scrape(), scrape_all(controllers)
    k8s.pvcs.create(PVCBuilder.new(name=pvc_name, access_modes=["ReadWriteOnce"],
                                   storage_class_name=storage_class_name, storage="1Gi"))
    k8s.pods.create(make_writer_pod(pod_name, pvc_name, node_name=node_name))
    k8s.pods.wait(timeout=3 * MINUTE, name=pod_name, error_msg=f"pod {pod_name!r} did not start on {node_name!r}")
    pv_name = k8s.pvcs.get(name=pvc_name).spec.volumeName

    with logger.indented("checking provision/publish metrics"):
        _wait_rpc_recorded(controllers, ctrl_before, "CreateVolume", "PVC create")
        _wait_rpc_recorded(controllers, ctrl_before, "ControllerPublishVolume", "pod start")
        _wait_rpc_recorded([node], node_before, "NodePublishVolume", "pod start", hostname=node_name)
        _wait_mount_op_recorded(node, node_before, "mount", "NodePublishVolume")

    mount = wait(MINUTE, lambda: next(iter(node.csi_nfs_mounts(pv_name)), None),
                 message=f"no CSI NFS mount for {pv_name} on {node_name}")
    vip = mount.addr
    assert vip and is_valid_ip(vip), f"mount {mount} has no kernel-resolved addr="
    logger.info(f"{pv_name} mounted from {mount.source} (addr={vip})")

    with logger.indented(f"checking xprt metrics for {vip}"):
        snap = _wait_xprt_destination(node, vip)
        live = _wait_xprt_totals_match_sysfs(node)
        mounts_before = snap.value("csi_node_nfs_xprt_mounts", destination=vip)
        to_vip = None if live is None else [t for t in live if normalize_ip(t["dstaddr"]) == vip]

    with logger.indented("checking unpublish metrics"):
        node_before, ctrl_before = node.scrape(), scrape_all(controllers)
        k8s.pods.delete(name=pod_name)
        _wait_rpc_recorded([node], node_before, "NodeUnpublishVolume", "pod delete", hostname=node_name)
        _wait_mount_op_recorded(node, node_before, "umount", "NodeUnpublishVolume")
        _wait_xprt_destination_released(node, vip, mounts_before)

    with logger.indented("checking unprovision metrics"):
        k8s.pvcs.delete(name=pvc_name, wait=False)
        k8s.pvcs.wait(timeout=5 * MINUTE, name=pvc_name, condition="Deleted",
                      error_msg=f"PVC {pvc_name!r} was not deleted")
        _wait_rpc_recorded(controllers, ctrl_before, "ControllerUnpublishVolume", "pod delete")
        _wait_rpc_recorded(controllers, ctrl_before, "DeleteVolume", "PVC delete")

    return mount, to_vip


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_metrics_endpoints(k8s):
    """Health endpoints respond and each service exposes only its own metric families.

    The NFS node must expose xprt metrics and no NVMe metrics;
    the controller must expose no csi_node_* metrics.
    """
    nodes = CsiPluginPod.find_all(k8s, NODE_APP)
    controllers = CsiPluginPod.find_all(k8s, CONTROLLER_APP)

    for pod in nodes + controllers:
        status, body = pod.http_get("/health")
        assert status == 200 and json.loads(body) == {"status": "ok"}, f"{pod.name} /health: {status} {body!r}"
        assert pod.http_get("/healthz")[0] == 200, f"{pod.name} /healthz"
        assert pod.http_get("/no-such-path")[0] == 404, f"{pod.name} unknown path"

    for node in nodes:
        names = node.scrape().names()
        missing = XPRT_AGGREGATE_METRICS - names
        assert not missing, f"{node.name}: xprt metrics not collected, missing {sorted(missing)}"
        nvme = sorted(n for n in names if n.startswith("csi_node_nvme_"))
        assert not nvme, f"{node.name}: NFS node must not expose NVMe metrics: {nvme}"

    for controller in controllers:
        node_only = sorted(n for n in controller.scrape().names() if n.startswith("csi_node_"))
        assert not node_only, f"{controller.name}: controller exposes node metrics: {node_only}"


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_metrics_volume_lifecycle(k8s):
    """RPC, mount/umount and xprt metrics through a full volume lifecycle on a VIP-pool (IP) mount."""
    _run_metrics_volume_lifecycle(k8s, nfs_storage_class(), random_nice_name(max_length=24))


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_metrics_xprt_dns_mount(system, k8s):
    """xprt metrics for a volume mounted by random-prefixed VIP DNS name over several transports.

    The mount source looks like 'Z5VQ.<vip-fqdn>:/path'. The name must resolve on the nodes:
    by default '<vip-with-dashes>.sslip.io' (public wildcard DNS); override with E2E_NFS_VIP_FQDN, which
    must be a wildcard name, since the driver prepends a random prefix.
    """
    vip = system.vippools.list_ips()[-1]
    if not is_valid_ip(vip) or ":" in vip:
        pytest.skip(f"sslip.io names need an IPv4 VIP, got {vip!r}")
    fqdn = os.environ.get("E2E_NFS_VIP_FQDN") or f"{vip.replace('.', '-')}.sslip.io"
    suffix = random_nice_name(max_length=24)

    node = CsiPluginPod.find(k8s, NODE_APP, node_name=k8s.nodes.names()[0])
    probe = f"probe{suffix[:8]}.{fqdn}"
    if not node.resolve(probe):
        pytest.skip(f"{probe!r} does not resolve on {node.node_name}; set E2E_NFS_VIP_FQDN to a wildcard VIP name")

    storage_class_name = f"nfs-dns-metrics-{suffix}"
    k8s.storageclasses.create(
        StorageClassBuilder.new(name=storage_class_name, vip_pool_name=VIPPOOL_NAME)
        .with_vip_pool_fqdn(fqdn)
        .with_vip_pool_fqdn_random_prefix(True)
        .with_mount_options("nconnect=2")
    )

    mount, to_vip = _run_metrics_volume_lifecycle(k8s, storage_class_name, suffix)

    host = mount.server_host
    assert not is_valid_ip(host) and host.lower().endswith(f".{fqdn.lower()}"), (
        f"expected a random-prefixed DNS mount source under {fqdn!r}, got {mount.source!r}"
    )
    if "E2E_NFS_VIP_FQDN" not in os.environ:
        assert mount.addr == vip, f"{mount.source!r} resolved to {mount.addr}, expected {vip}"
    if to_vip is not None:
        logger.info(f"{len(to_vip)} transport(s) to {mount.addr} aggregated into one destination series")
        assert to_vip, f"no live sunrpc transport to {mount.addr}"


@pytest.mark.e2e
@pytest.mark.nfs
def test_nfs_metrics_failed_operation(k8s):
    """A failing CreateVolume is recorded with its gRPC status code, not as OK."""
    controllers = CsiPluginPod.find_all(k8s, CONTROLLER_APP)
    suffix = random_nice_name(max_length=24)
    storage_class_name = f"nfs-bad-metrics-{suffix}"
    pvc_name = f"pvc-bad-metrics-{suffix}"

    before = scrape_all(controllers)
    # vip_pool_name and vip_pool_fqdn together are rejected by CreateVolume with InvalidArgument.
    k8s.storageclasses.create(
        StorageClassBuilder.new(name=storage_class_name, vip_pool_name=VIPPOOL_NAME)
        .with_vip_pool_fqdn("invalid.example.com", keep_vip_pool_name=True)
    )
    k8s.pvcs.create(PVCBuilder.new(name=pvc_name, access_modes=["ReadWriteOnce"],
                                   storage_class_name=storage_class_name, storage="1Gi"))

    _wait_rpc_recorded(controllers, before, "CreateVolume", "invalid StorageClass",
                       grpc_status_code="InvalidArgument")
    assert k8s.pvcs.get(name=pvc_name).status.phase == "Pending"
