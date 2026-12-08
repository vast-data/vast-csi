"""Tests for NFS transport (xprt) metrics: plugin gating and destination matching."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from vast_csi import metrics, server
from vast_csi.filesystem_utils import MountInfo
from vast_csi.utils import normalize_ip

CSI_MOUNT_POINT = "/var/lib/kubelet/pods/uid/volumes/kubernetes.io~csi/pvc-1/mount"
DNS_SOURCE = "Z5VQ.openshift-vip.tmphx204.vastdata.lab:/openshift/nfs/pvcs/pvc-1"


def _mountinfo(source, super_options, mount_point=CSI_MOUNT_POINT, fs_type="nfs"):
    return MountInfo(f"36 35 0:50 / {mount_point} rw,relatime shared:1 - {fs_type} {source} {super_options}")


def _v3_options(addr, extra=""):
    return f"rw,vers=3,proto=tcp,mountaddr={addr},mountproto=tcp,local_lock=none,addr={addr}{extra}"


@pytest.mark.parametrize(
    "addr, expected",
    [
        ("172.21.112.4", "172.21.112.4"),
        ("172.21.112.4:2049", "172.21.112.4"),
        (" 172.21.112.4\n", "172.21.112.4"),
        ("fd00:0:0::1", "fd00::1"),
        ("[fd00::1]", "fd00::1"),
        ("[fd00::1]:2049", "fd00::1"),
        ("fe80::1%eth0", "fe80::1"),
        ("Z5VQ.VIP.example.com", "z5vq.vip.example.com"),
    ],
)
def test_normalize_ip(addr, expected):
    assert normalize_ip(addr) == expected


def test_nfs_server_addresses_resolves_dns_source_via_addr_option():
    mount = _mountinfo(DNS_SOURCE, _v3_options("172.21.112.4"))
    assert mount.server_host == "Z5VQ.openshift-vip.tmphx204.vastdata.lab"
    assert metrics._nfs_server_addresses(mount) == {"172.21.112.4"}


def test_nfs_server_addresses_includes_remoteports_ranges():
    mount = _mountinfo(
        DNS_SOURCE,
        _v3_options("172.21.112.4", ",remoteports=172.21.112.3-172.21.112.5~172.21.113.9"),
    )
    assert metrics._nfs_server_addresses(mount) == {
        "172.21.112.3", "172.21.112.4", "172.21.112.5", "172.21.113.9",
    }


@pytest.mark.parametrize(
    "remoteports",
    ["dns", "10.0.0.0-10.255.255.255", "10.0.0.9-10.0.0.1", "10.0.0.1-fd00::1"],
)
def test_nfs_server_addresses_ignores_unusable_remoteports(remoteports):
    mount = _mountinfo(DNS_SOURCE, _v3_options("172.21.112.4", f",remoteports={remoteports}"))
    assert metrics._nfs_server_addresses(mount) == {"172.21.112.4"}


def test_nfs_server_addresses_falls_back_to_source_host():
    assert metrics._nfs_server_addresses(_mountinfo("[fd00::1]:/k8s", "rw,vers=4.1")) == {"fd00::1"}
    assert metrics._nfs_server_addresses(_mountinfo("172.21.112.4:/k8s", "rw,vers=4.1")) == {"172.21.112.4"}


def test_count_nfs_mounts_per_destination_handles_dns_sources():
    mounts = [
        _mountinfo(DNS_SOURCE, _v3_options("172.21.112.4")),
        _mountinfo("AB12.openshift-vip.tmphx204.vastdata.lab:/pvc-2", _v3_options("172.21.112.4")),
        _mountinfo("CD34.openshift-vip.tmphx204.vastdata.lab:/pvc-3", "rw,vers=4.1,addr=fd00::0:1"),
        # Not CSI-managed / not NFS / /host duplicate: ignored
        _mountinfo(DNS_SOURCE, _v3_options("172.21.112.9"), mount_point="/mnt/manual"),
        _mountinfo("/dev/sda1", "rw", fs_type="ext4"),
        _mountinfo(DNS_SOURCE, _v3_options("172.21.112.9"), mount_point="/host" + CSI_MOUNT_POINT),
    ]
    with patch.object(MountInfo, "from_host", return_value=mounts):
        assert metrics._count_nfs_mounts_per_destination() == {"172.21.112.4": 2, "fd00::1": 1}


def test_update_xprt_metrics_matches_transports_of_dns_mounts():
    transports = [
        {"remote_addr": "172.21.112.4", "state_flags": ["CONNECTED", "BOUND"], "pending": 3, "backlog": 1, "healthy": True},
        {"remote_addr": "fd00::1", "state_flags": ["CONNECTED", "BOUND"], "pending": 0, "backlog": 0, "healthy": True},
        {"remote_addr": "10.0.0.50", "state_flags": ["CONNECTED"], "pending": 0, "backlog": 0, "healthy": True},
    ]
    mounts = [
        _mountinfo(DNS_SOURCE, _v3_options("172.21.112.4")),
        _mountinfo("CD34.openshift-vip.tmphx204.vastdata.lab:/pvc-3", "rw,vers=4.1,addr=fd00::1"),
    ]
    factory = MagicMock()
    with patch.object(metrics, "METRIC_FACTORY", factory), \
            patch.object(metrics, "_xprt_previous_destinations", set()), \
            patch.object(metrics, "collect_xprt_stats", return_value=transports), \
            patch.object(MountInfo, "from_host", return_value=mounts):
        metrics.update_xprt_metrics()

    factory.xprt_total.set.assert_called_once_with(2)
    factory.xprt_pending_total.set.assert_called_once_with(3)
    labelled = {call.kwargs["destination"] for call in factory.xprt_mounts.labels.call_args_list}
    assert labelled == {"172.21.112.4", "fd00::1"}


def test_update_xprt_metrics_aggregates_transports_per_destination():
    def transport(flags, pending, backlog):
        return {"remote_addr": "172.21.112.4", "state_flags": flags, "pending": pending, "backlog": backlog, "healthy": True}

    transports = [
        transport(["CONNECTED", "BOUND"], 3, 1),
        transport(["CONNECTED", "BOUND", "CONGESTED", "LOCKED"], 5, 2),
        transport(["CONNECTED"], 7, 0),
        transport(["CONNECTED", "BOUND"], 0, 4),
    ]
    factory = MagicMock()
    with patch.object(metrics, "METRIC_FACTORY", factory), \
            patch.object(metrics, "_xprt_previous_destinations", set()), \
            patch.object(metrics, "collect_xprt_stats", return_value=transports), \
            patch.object(MountInfo, "from_host", return_value=[_mountinfo(DNS_SOURCE, _v3_options("172.21.112.4"))]):
        metrics.update_xprt_metrics()

    def last_set(gauge):
        gauge.labels.assert_called_once_with(destination="172.21.112.4")
        return gauge.labels.return_value.set.call_args.args[0]

    assert last_set(factory.xprt_connected_per_dest) == 0
    assert last_set(factory.xprt_congested) == 1
    assert last_set(factory.xprt_locked) == 1
    assert last_set(factory.xprt_pending_requests) == 15
    assert last_set(factory.xprt_backlog_depth) == 7
    assert last_set(factory.xprt_mounts) == 1
    factory.xprt_total.set.assert_called_once_with(4)


@pytest.mark.parametrize(
    "plugin, expect_xprt, expect_nvme",
    [("nfs", True, False), ("block", False, True), ("cosi", False, False)],
)
def test_serve_enables_xprt_metrics_for_nfs_plugin(plugin, expect_xprt, expect_nvme):
    class Started(Exception):
        pass

    conf = SimpleNamespace(
        log_level="INFO", log_format="console", plugin_name="csi.vastdata.com", plugin_version="v0",
        git_commit="0", ssl_verify=True, metrics_enabled=True, metrics_port=9090, has_running_node=True,
    )
    start = MagicMock(side_effect=Started)
    with patch.object(server, "Config", return_value=conf), \
            patch.object(server, "init_logging"), \
            patch.object(server.metrics, "start_metrics_server", start):
        with pytest.raises(Started):
            server.serve(plugin=plugin)

    assert start.call_args.kwargs["collect_nfs_xprt"] is expect_xprt
    assert start.call_args.kwargs["collect_nvme_controller"] is expect_nvme
