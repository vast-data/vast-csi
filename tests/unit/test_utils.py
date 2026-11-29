from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
import threading
import time

import pytest
from plumbum import ProcessExecutionError

from vast_csi.plugins.block import BlockNode
from vast_csi.plugins.nfs import CsiNode
from vast_csi.utils import (
    is_ver_nfs4_present,
    generate_ip_range,
    normalize_volume_id,
    build_snapshot_name,
    wrap_ipv6,
    string_to_static_uuid,
    parse_string_parameters,
    yesno_to_bool,
    replace_path_prefix,
    get_mount,
    get_volume_mount,
    get_tmpfs_mount,
    probe_path,
    PublishPathState,
    run_with_timeout,
)
import vast_csi.plugins.block as block_plugin
import vast_csi.plugins.nfs as nfs_plugin


@pytest.mark.parametrize("volume_id, expected", [
    ("pvc-abc123",                          "pvc-abc123"),
    ("/pvc-abc123",                         "pvc-abc123"),
    ("pvc-abc123/",                         "pvc-abc123"),
    ("/pvc-abc123/",                        "pvc-abc123"),
    ("/great-kodkod/pvc-abc123",            "pvc-abc123"),
    ("/foo/bar/pvc-abc123",                 "pvc-abc123"),
    ("pvc-abc123",                          "pvc-abc123"),
    ("pvc-abc123",                          "pvc-abc123"),
    ("/great-kodkod/pvc-abc123/",           "pvc-abc123"),
    ("/great-kodkod/pvc-7a13379f-b930-4c21-8459-aef283403fdf",
     "pvc-7a13379f-b930-4c21-8459-aef283403fdf"),
])
def test_normalize_volume_id(volume_id, expected):
    assert normalize_volume_id(volume_id) == expected


@pytest.mark.parametrize(
    "options, exepected",
    [
        (["vers=4", "soft=true", "noac"], True),
        (["nfsvers=4", "soft=true", "noac"], True),
        (["vers=4.1", "soft=true", "noac"], True),
        (["vers=4.0", "soft=true", "noac"], True),
        (["soft=true", "vers=4.0", "noac"], True),
        (["soft=true", "vers=4.0"], True),
        ([], False),
        (["nfsverss=4", "soft=true", "noac"], False),
        (["vers=3", "soft=true", "noac"], False),
        (["avers=4", "soft=true", "noac"], False),
        (["nfsvers=3.4", "soft=true", "noac"], False),
        (["soft=true", "vers=3", "4noac"], False),
        (["noac", "vers= 4", "noac"], False),
        (["noac", "vers = 4", "noac"], False),
    ]
)
def test_parse_nfs4_mount_option(options, exepected):
    """Test if nfsvers|vers=4 is parsed properly"""
    assert is_ver_nfs4_present(options) == exepected


@pytest.mark.parametrize("ip_ranges, expected", [
    # IPv4 range test cases
    (
        [["15.0.0.1", "15.0.0.4"], ["10.0.0.27", "10.0.0.30"]],
        ['15.0.0.1', '15.0.0.2', '15.0.0.3', '15.0.0.4', '10.0.0.27', '10.0.0.28', '10.0.0.29', '10.0.0.30']
    ),
    (
        [["15.0.0.1", "15.0.0.1"], ["10.0.0.20", "10.0.0.20"]],
        ['15.0.0.1', '10.0.0.20']
    ),
    ([], []),
    # IPv6 range test cases
    (
        [["2001:db8::1", "2001:db8::4"]],
        ['2001:db8::1', '2001:db8::2', '2001:db8::3', '2001:db8::4']
    ),
    (
        [["::1", "::1"]],
        ['::1']
    ),
    (
        [["2001:db8::ff", "2001:db8::102"]],
        ['2001:db8::ff', '2001:db8::100', '2001:db8::101', '2001:db8::102']
    ),
    (
        [["2001:db8::a", "2001:db8::c"], ["fd00::1", "fd00::2"]],
        ['2001:db8::a', '2001:db8::b', '2001:db8::c', 'fd00::1', 'fd00::2']
    )
])
def test_generate_ip_range(ip_ranges, expected):
    ips = generate_ip_range(ip_ranges)
    assert ips == expected


@pytest.mark.parametrize(
    "addr, expected",
    [
        ("192.168.1.1", "192.168.1.1"),
        ("2001:db8::1", "[2001:db8::1]"),
        ("example.com", "example.com"),
        ("::", "[::]"),
        ("[2001:db8::1]", "[2001:db8::1]"),
        ("[::]", "[::]"),
        ("::1", "[::1]"),
        ("::ffff:192.168.1.1", "[::ffff:192.168.1.1]"),
        ("0:0:0:0:0:0:0:1", "[0:0:0:0:0:0:0:1]"),
        ("", ""),
        ("   ", "   "),
        ("[invalid::addr]", "[invalid::addr]"),
        ("2001:0db8:0000:0000:0000:ff00:0042:8329", "[2001:0db8:0000:0000:0000:ff00:0042:8329]"),
        ("example.com:8080", "example.com:8080"),
        ("192.168.1.1:2049", "192.168.1.1:2049"),
        ("[2001:db8::1]:2049", "[2001:db8::1]:2049"),
        ("2001:db8::1:2049", "[2001:db8::1:2049]"),
    ]
)
def test_wrap_ipv6(addr, expected):
    """Test if IPv6 address is wrapped in brackets"""
    assert wrap_ipv6(addr) == expected


@pytest.mark.parametrize("input_value, expected", [
    ("nqn.2023-01.io.vast:tenant1", "afa6c1de-cf88-5e9c-9ae9-9be476f926a3"),
    ("tenant2", "df01a830-f608-522a-9295-6d867e40f370"),
    ("example-volume", "c7b9d154-7fac-53bf-b33c-439817cad04e"),
])
def test_string_to_static_uuid_is_deterministic(input_value, expected):
    """Ensure UUID is deterministic and correctly computed."""
    assert string_to_static_uuid(input_value) == expected


class TestGetMount:
    """Tests for get_mount() function with timeout functionality."""

    def test_get_mount_found(self):
        """Test get_mount() returns mount when target path is found."""
        target_path = "/mnt/test"
        mock_mount = Mock()
        mock_mount.mountpoint = target_path
        mock_mount.device = "/dev/sda1"
        mock_mount.fstype = "ext4"

        with patch('psutil.disk_partitions') as mock_partitions:
            mock_partitions.return_value = [
                Mock(mountpoint="/", device="/dev/sda1", fstype="ext4"),
                mock_mount,
                Mock(mountpoint="/home", device="/dev/sda2", fstype="ext4"),
            ]

            result = get_mount(target_path, timeout=5)

            assert result is not None
            assert result.mountpoint == target_path
            assert result.device == "/dev/sda1"
            mock_partitions.assert_called_once_with(all=True)

    def test_get_mount_not_found(self):
        """Test get_mount() returns None when target path is not found."""
        target_path = "/mnt/nonexistent"

        with patch('psutil.disk_partitions') as mock_partitions:
            mock_partitions.return_value = [
                Mock(mountpoint="/", device="/dev/sda1", fstype="ext4"),
                Mock(mountpoint="/home", device="/dev/sda2", fstype="ext4"),
            ]

            result = get_mount(target_path, timeout=5)

            assert result is None
            mock_partitions.assert_called_once_with(all=True)

    def test_get_mount_timeout(self):
        """Test get_mount() raises TimeoutError when operation hangs."""
        target_path = "/mnt/hung"

        def slow_disk_partitions(all=True):
            # Simulate hung operation (unreachable NFS)
            time.sleep(10)
            return []

        with patch('psutil.disk_partitions', side_effect=slow_disk_partitions):
            with pytest.raises(TimeoutError) as exc_info:
                get_mount(target_path, timeout=2)

            assert "timed out after 2s" in str(exc_info.value)
            assert target_path in str(exc_info.value)
            assert "unreachable NFS" in str(exc_info.value)

    def test_get_mount_timeout_fast(self):
        """Test get_mount() timeout with very short timeout."""
        target_path = "/mnt/test"

        def slow_disk_partitions(all=True):
            time.sleep(5)
            return []

        with patch('psutil.disk_partitions', side_effect=slow_disk_partitions):
            with pytest.raises(TimeoutError) as exc_info:
                get_mount(target_path, timeout=1)

            assert "timed out after 1s" in str(exc_info.value)

    def test_get_mount_exception_propagation(self):
        """Test get_mount() propagates exceptions from psutil."""
        target_path = "/mnt/test"

        with patch('psutil.disk_partitions') as mock_partitions:
            mock_partitions.side_effect = PermissionError("Access denied")

            with pytest.raises(PermissionError) as exc_info:
                get_mount(target_path, timeout=5)

            assert "Access denied" in str(exc_info.value)

    def test_get_mount_thread_safety_multiple_calls(self):
        """Test get_mount() is thread-safe when called from multiple threads."""
        results = {}
        errors = {}

        def call_get_mount(thread_id, target_path, timeout):
            try:
                with patch('psutil.disk_partitions') as mock_partitions:
                    # Each thread gets different mock data
                    mock_mount = Mock()
                    mock_mount.mountpoint = target_path
                    mock_mount.device = f"/dev/sd{thread_id}"
                    mock_partitions.return_value = [mock_mount]

                    result = get_mount(target_path, timeout=timeout)
                    results[thread_id] = result
            except Exception as e:
                errors[thread_id] = e

        # Create multiple threads calling get_mount() simultaneously
        threads = []
        for i in range(5):
            thread = threading.Thread(
                target=call_get_mount,
                args=(i, f"/mnt/test{i}", 5)
            )
            threads.append(thread)
            thread.start()

        # Wait for all threads
        for thread in threads:
            thread.join()

        # All threads should succeed without errors
        assert len(errors) == 0, f"Errors occurred: {errors}"
        assert len(results) == 5

    def test_get_mount_empty_partitions(self):
        """Test get_mount() handles empty partition list."""
        with patch('psutil.disk_partitions') as mock_partitions:
            mock_partitions.return_value = []

            result = get_mount("/any/path", timeout=5)

            assert result is None

    def test_get_mount_matches_exact_path(self):
        """Test get_mount() matches exact path, not partial."""
        target_path = "/mnt/test"

        with patch('psutil.disk_partitions') as mock_partitions:
            mock_partitions.return_value = [
                Mock(mountpoint="/mnt", device="/dev/sda1"),
                Mock(mountpoint="/mnt/test123", device="/dev/sda2"),
                Mock(mountpoint="/mnt/testing", device="/dev/sda3"),
            ]

            result = get_mount(target_path, timeout=5)

            assert result is None  # None of the mounts match exactly

    def test_get_volume_mount_skips_helper_tmpfs(self):
        """Helper tmpfs overlay is not the volume mount."""
        target_path = "/var/lib/kubelet/pods/p/volumes/kubernetes.io~csi/eph/mount"
        tmpfs = Mock(mountpoint=target_path, device="tmpfs", fstype="tmpfs")
        nfs = Mock(
            mountpoint=target_path,
            device="172.20.16.4:/base/csi-vol",
            fstype="nfs4",
        )

        with patch("psutil.disk_partitions") as mock_partitions:
            mock_partitions.return_value = [tmpfs, nfs]
            result = get_volume_mount(target_path, timeout=5)

        assert result is nfs
        assert result.fstype == "nfs4"

    def test_get_volume_mount_only_tmpfs_is_not_a_volume_mount(self):
        """Failed publish leftover tmpfs means the volume is not mounted."""
        target_path = "/var/lib/kubelet/pods/p/volumes/kubernetes.io~csi/eph/mount"

        with patch("psutil.disk_partitions") as mock_partitions:
            mock_partitions.return_value = [
                Mock(mountpoint=target_path, device="tmpfs", fstype="tmpfs"),
            ]
            result = get_volume_mount(target_path, timeout=5)

        assert result is None

    def test_get_tmpfs_mount_finds_helper_only(self):
        """Cleanup looks up tmpfs, never the NFS volume on the same path."""
        target_path = "/var/lib/kubelet/pods/p/volumes/kubernetes.io~csi/eph/mount"
        tmpfs = Mock(mountpoint=target_path, device="tmpfs", fstype="tmpfs")
        nfs = Mock(
            mountpoint=target_path,
            device="172.20.16.4:/base/csi-vol",
            fstype="nfs4",
        )

        with patch("psutil.disk_partitions") as mock_partitions:
            mock_partitions.return_value = [tmpfs, nfs]
            result = get_tmpfs_mount(target_path, timeout=5)

        assert result is tmpfs
        assert result.fstype == "tmpfs"

    def test_get_mount_daemon_thread_cleanup(self):
        """Test that daemon threads don't prevent process exit."""
        target_path = "/mnt/test"

        def slow_disk_partitions(all=True):
            time.sleep(100)  # Very long sleep
            return []

        with patch('psutil.disk_partitions', side_effect=slow_disk_partitions):
            try:
                get_mount(target_path, timeout=0.5)
            except TimeoutError:
                pass


@pytest.mark.parametrize("value, expected", [
    # True values
    ("true", True),
    ("True", True),
    ("TRUE", True),
    ("yes", True),
    ("Yes", True),
    ("YES", True),
    ("on", True),
    ("On", True),
    ("ON", True),
    ("1", True),
    ("  true  ", True),  # with whitespace
    # False values
    ("false", False),
    ("False", False),
    ("FALSE", False),
    ("no", False),
    ("No", False),
    ("NO", False),
    ("off", False),
    ("Off", False),
    ("OFF", False),
    ("0", False),
    ("  false  ", False),  # with whitespace
    # Already boolean
    (True, True),
    (False, False),
])
def test_yesno_to_bool_valid(value, expected):
    """Test yesno_to_bool with valid inputs"""
    assert yesno_to_bool(value) == expected


@pytest.mark.parametrize("value", [
    "invalid",
    "2",
    "maybe",
    "",
    "truee",
    "falsee",
    None,
    123,
    [],
    {},
])
def test_yesno_to_bool_invalid(value):
    """Test yesno_to_bool with invalid inputs raises ValueError"""
    with pytest.raises(ValueError, match="Cannot convert"):
        yesno_to_bool(value)


def test_parse_string_parameters_booleans():
    """Test boolean parsing in parse_string_parameters"""
    params = {
        "create_dir": "true",
        "enable_snapshot": "false",
        "auto_mount": "yes",
        "allow_delete": "no",
        "verbose": "on",
        "debug": "off",
    }
    result = parse_string_parameters(params)

    assert result["create_dir"] is True
    assert result["enable_snapshot"] is False
    assert result["auto_mount"] is True
    assert result["allow_delete"] is False
    assert result["verbose"] is True
    assert result["debug"] is False


def test_parse_string_parameters_integers():
    """Test integer parsing in parse_string_parameters"""
    params = {
        "capacity": "1000",
        "replica_count": "3",
        "timeout": "30",
        "zero": "0",  # This becomes False (boolean)
        "one": "1",   # This becomes True (boolean)
        "large_number": "9223372036854775807",
        "negative": "-42",
    }
    result = parse_string_parameters(params)

    assert result["capacity"] == 1000
    assert isinstance(result["capacity"], int)
    assert result["replica_count"] == 3
    assert isinstance(result["replica_count"], int)
    assert result["timeout"] == 30
    assert isinstance(result["timeout"], int)
    assert result["zero"] is False  # "0" is treated as boolean
    assert result["one"] is True    # "1" is treated as boolean
    assert result["large_number"] == 9223372036854775807
    assert result["negative"] == -42


def test_parse_string_parameters_floats():
    """Test float parsing in parse_string_parameters"""
    params = {
        "ratio": "1.5",
        "timeout": "30.5",
        "percentage": "99.99",
        "scientific": "1.5e10",
        "negative_float": "-3.14",
        "with_decimal": "100.0",
    }
    result = parse_string_parameters(params)

    assert result["ratio"] == 1.5
    assert isinstance(result["ratio"], float)
    assert result["timeout"] == 30.5
    assert isinstance(result["timeout"], float)
    assert result["percentage"] == 99.99
    assert result["scientific"] == 1.5e10
    assert result["negative_float"] == -3.14
    assert result["with_decimal"] == 100.0


def test_parse_string_parameters_strings():
    """Test that strings stay as strings"""
    params = {
        "name": "my-volume",
        "policy": "s3_default_policy",
        "path": "/exports/bucket",
        "description": "This is a test volume",
        "protocols": "NFS,SMB",
        "empty": "",
    }
    result = parse_string_parameters(params)

    assert result["name"] == "my-volume"
    assert isinstance(result["name"], str)
    assert result["policy"] == "s3_default_policy"
    assert result["path"] == "/exports/bucket"
    assert result["description"] == "This is a test volume"
    assert result["protocols"] == "NFS,SMB"
    assert result["empty"] == ""


def test_parse_string_parameters_mixed():
    """Test mixed types in parse_string_parameters"""
    params = {
        "create_dir": "true",
        "capacity": "1000",
        "ratio": "1.5",
        "name": "test-volume",
        "replicas": "3",
        "enabled": "yes",
        "path": "/data/volumes",
    }
    result = parse_string_parameters(params)

    assert result == {
        "create_dir": True,
        "capacity": 1000,
        "ratio": 1.5,
        "name": "test-volume",
        "replicas": 3,
        "enabled": True,
        "path": "/data/volumes",
    }


def test_parse_string_parameters_edge_cases():
    """Test edge cases in parse_string_parameters"""
    # Empty dict
    assert parse_string_parameters({}) == {}

    # Values with whitespace
    params = {
        "bool_with_space": "  true  ",
        "number_with_space": "  100  ",
    }
    result = parse_string_parameters(params)
    assert result["bool_with_space"] is True
    assert result["number_with_space"] == 100

    # Mixed case booleans
    params = {
        "upper": "TRUE",
        "lower": "false",
        "mixed": "Yes",
    }
    result = parse_string_parameters(params)
    assert result["upper"] is True
    assert result["lower"] is False
    assert result["mixed"] is True


def test_parse_string_parameters_non_string_values():
    """Test that non-string values are kept as-is"""
    params = {
        "already_bool": True,
        "already_int": 42,
        "already_float": 3.14,
        "string_value": "test",
    }
    result = parse_string_parameters(params)

    assert result["already_bool"] is True
    assert result["already_int"] == 42
    assert result["already_float"] == 3.14
    assert result["string_value"] == "test"


def test_parse_string_parameters_ambiguous_strings():
    """Test strings that could be confused with numbers or booleans"""
    params = {
        "looks_like_bool": "truee",  # Not exactly "true"
        "looks_like_number": "123abc",  # Has letters
        "looks_like_float": "1.2.3",  # Invalid float
        "version": "4.0.1",  # Could be mistaken for float
    }
    result = parse_string_parameters(params)

    # All should remain as strings since they don't match patterns
    assert result["looks_like_bool"] == "truee"
    assert isinstance(result["looks_like_bool"], str)
    assert result["looks_like_number"] == "123abc"
    assert isinstance(result["looks_like_number"], str)
    assert result["looks_like_float"] == "1.2.3"
    assert isinstance(result["looks_like_float"], str)
    assert result["version"] == "4.0.1"
    assert isinstance(result["version"], str)


@pytest.mark.parametrize("base_path, replacement_path, expected", [
    # Basic replacement - replace 2 segments with 2 segments
    ("/foo/bar/biz", "/zoo/rar", "/zoo/rar/biz"),

    # Replace 1 segment with 2 segments (replacement is longer)
    ("/k8s", "/replication/volumes", "/replication/volumes"),

    # Replace 2 segments with 2 segments in deep hierarchy
    ("/production/team-a/app1/data", "/backup/dr-site", "/backup/dr-site/app1/data"),

    # Replace 1 segment with 1 segment
    ("/k8s/volumes", "/replication", "/replication/volumes"),

    # Replace 1 segment with 1 segment (keeps b/c/d/e)
    ("/a/b/c/d/e", "/x", "/x/b/c/d/e"),

    # Replacement path equals base path length
    ("/a/b/c", "/x/y/z", "/x/y/z"),

    # Replacement path longer than base path
    ("/a/b", "/x/y/z/w", "/x/y/z/w"),

    # Single segment paths
    ("/data", "/backup", "/backup"),

    # Deep hierarchies (replaces first 2 segments: var, lib)
    ("/var/lib/kubernetes/volumes/pvc-123", "/mnt/replication", "/mnt/replication/kubernetes/volumes/pvc-123"),

    # Root paths
    ("/", "/backup", "/backup"),

    # Trailing slashes (should be handled same as without)
    ("/foo/bar/", "/zoo", "/zoo/bar"),

    # Mixed trailing slashes
    ("/foo/bar/biz/", "/zoo/rar/", "/zoo/rar/biz"),
])
def test_replace_path_prefix_valid_cases(base_path, replacement_path, expected):
    """Test replace_path_prefix with various valid inputs"""
    result = replace_path_prefix(base_path, replacement_path)
    assert result == expected


@pytest.mark.parametrize("base_path, replacement_path, expected", [
    # None replacement path - should return base path unchanged
    ("/foo/bar/biz", None, "/foo/bar/biz"),

    # Empty string replacement - should return base path unchanged
    ("/k8s/volumes", "", "/k8s/volumes"),

    # Base path with None replacement
    ("/production/data", None, "/production/data"),
])
def test_replace_path_prefix_none_or_empty_replacement(base_path, replacement_path, expected):
    """Test replace_path_prefix when replacement is None or empty"""
    result = replace_path_prefix(base_path, replacement_path)
    assert result == expected


def test_replace_path_prefix_preserves_structure():
    """Test that relative hierarchy is preserved after replacement"""
    # Multi-level structure preservation
    base = "/production/us-east/team-alpha/app/volumes/data"
    replacement = "/backup/dr"
    result = replace_path_prefix(base, replacement)

    # Should replace first 2 segments (/production/us-east) with /backup/dr
    # and keep the rest (team-alpha/app/volumes/data)
    assert result == "/backup/dr/team-alpha/app/volumes/data"


def test_replace_path_prefix_kubernetes_example():
    """Test typical Kubernetes volume replication scenario"""
    # Primary cluster path
    base = "/k8s/pvc-6c5315db-5855-4ab2-a5a0-e4119718baa8"

    # Replicate to /replication prefix
    replacement = "/replication"
    result = replace_path_prefix(base, replacement)

    # Should replace /k8s with /replication
    assert result == "/replication/pvc-6c5315db-5855-4ab2-a5a0-e4119718baa8"


def test_replace_path_prefix_same_depth():
    """Test replacement with same number of segments"""
    base = "/primary/data/volumes"
    replacement = "/secondary/backup/replicated"
    result = replace_path_prefix(base, replacement)

    # All segments replaced (same depth)
    assert result == "/secondary/backup/replicated"


def test_replace_path_prefix_edge_cases():
    """Test edge cases in path replacement"""
    # Multiple leading slashes (normalized to single)
    base = "///foo///bar///biz"
    replacement = "/zoo/rar"
    result = replace_path_prefix(base, replacement)
    assert result == "/zoo/rar/biz"

    # Path with only slashes
    assert replace_path_prefix("/", "/backup") == "/backup"

    # Empty base path segments
    base = "/foo//bar/biz"  # Double slash creates empty segment
    replacement = "/zoo"
    result = replace_path_prefix(base, replacement)
    # Empty segments are filtered out
    assert result == "/zoo/bar/biz"


@pytest.mark.parametrize(
    "name_fmt, namespace, name, snap_id, truncate_to, expected",
    [
        (
            "csi:{id}:{namespace}:{name}",
            "ns",
            "snap",
            "id-1",
            None,
            "csi-id-1-ns-snap",
        ),
        (
            "csi:{id}/{namespace}/{name}",
            "ns",
            "snap",
            "id-1",
            None,
            "csi-id-1-ns-snap",
        ),
        (
            "csi:{id}:{namespace}:{name}",
            "ns",
            "snap",
            "id-1",
            128,
            "csi-id-1-ns-snap",
        ),
        (
            "csi:{id}:{namespace}:{name}",
            "n" * 50,
            "s" * 50,
            "snapcontent-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            128,
            (
                "csi-snapcontent-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee-"
                + "n" * 50
                + "-"
                + "s" * 50
            )[:128],
        ),
    ],
)
def test_build_snapshot_name(
    name_fmt, namespace, name, snap_id, truncate_to, expected
):
    assert (
        build_snapshot_name(
            name_fmt=name_fmt,
            namespace=namespace,
            name=name,
            snap_id=snap_id,
            truncate_to=truncate_to,
        )
        == expected
    )


def test_build_snapshot_name_preserves_leading_id_when_truncated():
    snap_id = "snapcontent-11111111-2222-3333-4444-555555555555"
    result = build_snapshot_name(
        name_fmt="csi:{id}:{namespace}:{name}",
        namespace="n" * 60,
        name="s" * 60,
        snap_id=snap_id,
        truncate_to=128,
    )
    assert len(result) == 128
    assert result.startswith(f"csi-{snap_id}-")


class TestProbePath:
    """Bounded stat: only ENOENT is gone; other mount errnos are corrupted."""

    def test_missing_enoent(self, tmp_path):
        assert probe_path(tmp_path / "no-such-path", timeout=2) is PublishPathState.MISSING

    def test_present(self, tmp_path):
        p = tmp_path / "here"
        p.mkdir()
        assert probe_path(p, timeout=2) is PublishPathState.PRESENT

    @pytest.mark.parametrize("err", [
        OSError(5, "Input/output error"),       # EIO
        OSError(116, "Stale file handle"),      # ESTALE
        OSError(107, "Transport endpoint is not connected"),  # ENOTCONN
        OSError(112, "Host is down"),           # EHOSTDOWN
        OSError(19, "No such device"),          # ENODEV
        OSError(110, "Connection timed out"),   # ETIMEDOUT
        OSError(13, "Permission denied"),       # EACCES
        OSError(11, "Resource temporarily unavailable"),  # EWOULDBLOCK
    ])
    def test_corrupted_errnos(self, err):
        with patch("vast_csi.utils.os.stat", side_effect=err):
            assert probe_path("/mnt/dead-nfs", timeout=2) is PublishPathState.CORRUPTED

    def test_other_errno_is_error(self):
        with patch("vast_csi.utils.os.stat", side_effect=OSError(1, "Operation not permitted")):
            assert probe_path("/mnt/dead-nfs", timeout=2) is PublishPathState.ERROR

    def test_timeout(self):
        with patch("vast_csi.utils.run_with_timeout", side_effect=TimeoutError("timed out")) as rwt:
            assert probe_path("/mnt/hard-nfs", timeout=1) is PublishPathState.TIMED_OUT
        assert rwt.call_args.args[1] == 1


class TestNfsNodeUnpublish:
    """NodeUnpublish decides umount from mount table; lazy escape hatch under flag."""

    def _conf(self, **kwargs):
        defaults = dict(
            unmount_attempts=3,
            mount_umount_timeout=5,
            force_lazy_umount_on_timeout=False,
        )
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def test_umount_when_mount_present_even_if_path_not_enoent(self, monkeypatch, tmp_path):
        """Soft-EIO style: mount table has entry; path is present — still umount."""
        target = tmp_path / "publish"
        target.mkdir()
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf())

        with (
            patch.object(nfs_plugin, "resource_locked", return_value=nullcontext()),
            patch.object(nfs_plugin, "get_volume_mount", side_effect=[MagicMock(), None]) as gvm,
            patch.object(nfs_plugin, "umount") as umount,
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.PRESENT),
            patch.object(nfs_plugin, "umount_tmpfs"),
            patch.object(nfs_plugin.os, "rmdir") as rmdir,
        ):
            CsiNode().NodeUnpublishVolume(
                volume_id="vol-1",
                target_path=str(target),
                exit_stack=ExitStack(),
            )

        assert gvm.call_count == 2
        umount.assert_called_once()
        assert umount.call_args.kwargs.get("lazy") is not True
        rmdir.assert_called_once()

    def test_lazy_umount_on_process_error_when_flag_set(self, monkeypatch, tmp_path):
        target = tmp_path / "publish"
        target.mkdir()
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf(force_lazy_umount_on_timeout=True))
        busy = ProcessExecutionError(
            argv=["umount", str(target)], retcode=32, stdout="", stderr="device is busy",
        )

        with (
            patch.object(nfs_plugin, "resource_locked", return_value=nullcontext()),
            patch.object(nfs_plugin, "get_volume_mount", side_effect=[MagicMock(), None]),
            patch.object(nfs_plugin, "umount", side_effect=[busy, True]) as umount,
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.MISSING),
            patch.object(nfs_plugin, "umount_tmpfs"),
        ):
            CsiNode().NodeUnpublishVolume(
                volume_id="vol-1",
                target_path=str(target),
                exit_stack=ExitStack(),
            )

        assert umount.call_count == 2
        assert umount.call_args_list[1].kwargs.get("lazy") is True

    def test_corrupted_stat_lazy_unmounts_and_skips_rmdir(self, monkeypatch, tmp_path):
        """Unreachable path: lazy umount, no exists()/rmdir."""
        target = tmp_path / "publish"
        target.mkdir()
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf())

        with (
            patch.object(nfs_plugin, "resource_locked", return_value=nullcontext()),
            patch.object(nfs_plugin, "get_volume_mount", return_value=None),
            patch.object(nfs_plugin, "umount") as umount,
            patch.object(
                nfs_plugin, "probe_path",
                side_effect=[PublishPathState.CORRUPTED, PublishPathState.TIMED_OUT],
            ),
            patch.object(nfs_plugin, "umount_tmpfs") as umount_tmpfs,
            patch.object(nfs_plugin.os, "rmdir") as rmdir,
        ):
            CsiNode().NodeUnpublishVolume(
                volume_id="vol-1",
                target_path=str(target),
                exit_stack=ExitStack(),
            )

        umount.assert_called_once()
        assert umount.call_args.kwargs.get("lazy") is True
        umount_tmpfs.assert_called_once()
        rmdir.assert_not_called()


class TestNfsNodeGetVolumeStats:
    """NodeGetVolumeStats must not block a gRPC worker on a dead hard NFS mount."""

    def _abort_code(self, excinfo):
        return excinfo.value.args[0]

    def _conf(self, **kwargs):
        defaults = dict(mount_umount_timeout=90)
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def test_healthy_mount_returns_stats(self, monkeypatch, tmp_path):
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf())
        with (
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.PRESENT),
            patch.object(nfs_plugin, "get_volume_mount", return_value=MagicMock()),
        ):
            resp = CsiNode().NodeGetVolumeStats(volume_id="vol-1", volume_path=str(tmp_path))
        assert len(resp.usage) == 2

    def test_missing_path_is_not_found(self, monkeypatch, tmp_path):
        with (
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.MISSING),
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodeGetVolumeStats(volume_id="vol-1", volume_path=str(tmp_path))
        assert self._abort_code(excinfo) is nfs_plugin.NOT_FOUND

    @pytest.mark.parametrize("state", [PublishPathState.CORRUPTED, PublishPathState.TIMED_OUT])
    def test_unreachable_stat_is_unavailable_without_statvfs(self, monkeypatch, tmp_path, state):
        """Dead server: fail fast with UNAVAILABLE, never reach ismount/statvfs."""
        with (
            patch.object(nfs_plugin, "probe_path", return_value=state),
            patch.object(nfs_plugin, "get_volume_mount") as gvm,
            patch.object(nfs_plugin.os, "statvfs") as statvfs,
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodeGetVolumeStats(volume_id="vol-1", volume_path=str(tmp_path))
        assert self._abort_code(excinfo) is nfs_plugin.UNAVAILABLE
        gvm.assert_not_called()
        statvfs.assert_not_called()

    def test_not_in_mount_table_is_not_found(self, monkeypatch, tmp_path):
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf())
        with (
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.PRESENT),
            patch.object(nfs_plugin, "get_volume_mount", return_value=None),
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodeGetVolumeStats(volume_id="vol-1", volume_path=str(tmp_path))
        assert self._abort_code(excinfo) is nfs_plugin.NOT_FOUND

    def test_hung_statvfs_returns_within_timeout(self, monkeypatch, tmp_path):
        """statvfs stuck in the kernel: the RPC returns UNAVAILABLE after the bound."""
        monkeypatch.setattr(nfs_plugin, "CONF", self._conf(mount_umount_timeout=10))
        release = threading.Event()

        def hung_statvfs(path):
            release.wait(10)
            raise AssertionError("statvfs should have been abandoned")

        def fast_run_with_timeout(func, timeout, *args, **kwargs):
            assert timeout == nfs_plugin.CONF.mount_umount_timeout
            return run_with_timeout(func, 1, *args, **kwargs)

        with (
            patch.object(nfs_plugin, "probe_path", return_value=PublishPathState.PRESENT),
            patch.object(nfs_plugin, "get_volume_mount", return_value=MagicMock()),
            patch.object(nfs_plugin.os, "statvfs", side_effect=hung_statvfs),
            patch.object(nfs_plugin, "run_with_timeout", side_effect=fast_run_with_timeout),
        ):
            started = time.monotonic()
            with pytest.raises(nfs_plugin.Abort) as excinfo:
                CsiNode().NodeGetVolumeStats(volume_id="vol-1", volume_path=str(tmp_path))
            elapsed = time.monotonic() - started
        release.set()

        assert self._abort_code(excinfo) is nfs_plugin.UNAVAILABLE
        assert elapsed < 5


class TestNfsNodeExpandVolume:
    """NodeExpandVolume must not stat the publish path."""

    def test_mounted_returns_requested_capacity(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "CONF", SimpleNamespace(mount_umount_timeout=90))
        capacity = SimpleNamespace(required_bytes=4096)
        with (
            patch.object(nfs_plugin, "get_volume_mount", return_value=MagicMock()),
            patch("os.path.ismount", side_effect=AssertionError("ismount")),
        ):
            resp = CsiNode().NodeExpandVolume(volume_id="vol-1", volume_path="/mnt/vol", capacity_range=capacity)
        assert resp.capacity_bytes == 4096

    def test_not_mounted_is_not_found(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "CONF", SimpleNamespace(mount_umount_timeout=90))
        with (
            patch.object(nfs_plugin, "get_volume_mount", return_value=None),
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodeExpandVolume(volume_id="vol-1", volume_path="/mnt/vol")
        assert excinfo.value.args[0] is nfs_plugin.NOT_FOUND

    def test_mount_table_timeout_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "CONF", SimpleNamespace(mount_umount_timeout=90))
        with (
            patch.object(nfs_plugin, "get_volume_mount", side_effect=TimeoutError("stuck")),
            patch("os.path.ismount", side_effect=AssertionError("ismount")),
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodeExpandVolume(volume_id="vol-1", volume_path="/mnt/vol")
        assert excinfo.value.args[0] is nfs_plugin.UNAVAILABLE


class TestNfsNodePublishDoesNotStat:
    """A dead publish path must fail from the mount table, before is_dir/exists."""

    def test_mount_table_timeout_does_not_stat(self, monkeypatch, tmp_path):
        monkeypatch.setattr(nfs_plugin, "CONF", SimpleNamespace(mount_umount_timeout=1))
        with (
            patch.object(nfs_plugin, "resource_locked", return_value=nullcontext()),
            patch.object(nfs_plugin, "_validate_capabilities"),
            patch.object(nfs_plugin, "get_volume_mount", side_effect=TimeoutError("stuck")),
            patch("os.path.isdir", side_effect=AssertionError("isdir")),
            patch("os.path.exists", side_effect=AssertionError("exists")),
            pytest.raises(nfs_plugin.Abort) as excinfo,
        ):
            CsiNode().NodePublishVolume(
                volume_id="vol-1",
                target_path=str(tmp_path),
                exit_stack=ExitStack(),
                mtls_manager=MagicMock(),
                publish_context={"nfs_server_ip": "172.16.0.5", "export_path": "/export"},
                volume_capability=MagicMock(),
                volume_context={},
            )
        assert excinfo.value.args[0] is nfs_plugin.UNAVAILABLE


def test_call_bounded_returns_before_hung_stat():
    release = threading.Event()

    def hang():
        release.wait(10)
        raise AssertionError("syscall should have been abandoned")

    started = time.monotonic()
    with pytest.raises(nfs_plugin.Abort) as excinfo:
        nfs_plugin._call_bounded(hang, "stat of /mnt/vol", timeout=1)
    elapsed = time.monotonic() - started
    release.set()

    assert excinfo.value.args[0] is nfs_plugin.UNAVAILABLE
    assert elapsed < 5


class TestBlockBrokenMount:
    """Filesystem mounts on a dead NVMe target must not pin a gRPC worker."""

    def _conf(self, monkeypatch):
        monkeypatch.setattr(
            block_plugin, "CONF",
            SimpleNamespace(resolve_mount_symlinks=False, mount_umount_timeout=1),
        )

    def test_remove_path_refuses_timed_out_stat(self, monkeypatch, tmp_path):
        self._conf(monkeypatch)
        target = tmp_path / "publish"
        target.mkdir()
        with (
            patch.object(block_plugin.MountInfo, "get_mount_by_destination", return_value=None),
            patch.object(block_plugin, "probe_path", return_value=PublishPathState.TIMED_OUT),
            pytest.raises(block_plugin.Abort) as excinfo,
        ):
            block_plugin.remove_path_if_not_mounted(str(target))
        assert excinfo.value.args[0] is block_plugin.UNAVAILABLE

    def test_remove_path_skips_missing(self, monkeypatch, tmp_path):
        self._conf(monkeypatch)
        with (
            patch.object(block_plugin.MountInfo, "get_mount_by_destination", return_value=None),
            patch.object(block_plugin, "probe_path", return_value=PublishPathState.MISSING),
            patch("os.path.exists", side_effect=AssertionError("exists")),
        ):
            block_plugin.remove_path_if_not_mounted(str(tmp_path / "gone"))

    def test_unpublish_skips_meta_when_path_is_dead(self, monkeypatch, tmp_path):
        self._conf(monkeypatch)
        with (
            patch.object(block_plugin.MountInfo, "get_volume_mount_by_destination", return_value=None),
            patch.object(block_plugin, "probe_path", return_value=PublishPathState.CORRUPTED),
            patch.object(block_plugin, "umount_tmpfs") as umount_tmpfs,
            patch.object(block_plugin, "remove_path_if_not_mounted") as remove,
            patch("os.path.exists", side_effect=AssertionError("exists")),
        ):
            BlockNode().NodeUnpublishVolume(
                volume_id="vol-1",
                target_path=str(tmp_path),
                luks_manager=MagicMock(),
                exit_stack=ExitStack(),
            )
        umount_tmpfs.assert_called_once()
        remove.assert_not_called()

    def test_fs_stats_unavailable_without_statvfs(self, monkeypatch, tmp_path):
        mount = SimpleNamespace(has_blockdev_root=False)
        luks = MagicMock()
        luks.luks_device_exists.return_value = False
        with (
            patch.object(block_plugin.MountInfo, "get_volume_mount_by_destination", return_value=mount),
            patch.object(block_plugin, "probe_path", return_value=PublishPathState.TIMED_OUT),
            patch.object(block_plugin.os, "statvfs", side_effect=AssertionError("statvfs")),
            pytest.raises(block_plugin.Abort) as excinfo,
        ):
            BlockNode().NodeGetVolumeStats(
                volume_id="vol-1", volume_path=str(tmp_path), luks_manager=luks,
            )
        assert excinfo.value.args[0] is block_plugin.UNAVAILABLE

    def test_hung_statvfs_returns_within_timeout(self, monkeypatch, tmp_path):
        self._conf(monkeypatch)
        mount = SimpleNamespace(has_blockdev_root=False)
        luks = MagicMock()
        luks.luks_device_exists.return_value = False
        release = threading.Event()

        def hung_statvfs(path):
            release.wait(10)
            raise AssertionError("statvfs should have been abandoned")

        def fast_run_with_timeout(func, timeout, *args, **kwargs):
            assert timeout == block_plugin.CONF.mount_umount_timeout
            return run_with_timeout(func, 1, *args, **kwargs)

        with (
            patch.object(block_plugin.MountInfo, "get_volume_mount_by_destination", return_value=mount),
            patch.object(block_plugin, "probe_path", return_value=PublishPathState.PRESENT),
            patch.object(block_plugin, "run_with_timeout", side_effect=fast_run_with_timeout),
            patch("vast_csi.plugins.base.os.statvfs", side_effect=hung_statvfs),
            pytest.raises(block_plugin.Abort) as excinfo,
        ):
            started = time.monotonic()
            BlockNode().NodeGetVolumeStats(
                volume_id="vol-1", volume_path=str(tmp_path), luks_manager=luks,
            )
        elapsed = time.monotonic() - started
        release.set()
        assert excinfo.value.args[0] is block_plugin.UNAVAILABLE
        assert elapsed < 5
