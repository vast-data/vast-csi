# Copyright 2026 VAST Data Inc.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""
Metrics module for CSI operations.

This module provides comprehensive Prometheus metrics for the CSI driver:

1. CSI RPC Operation Metrics (via context manager):
   - csi_plugin_operations_total - Counter for all CSI RPC calls
   - csi_plugin_operations_seconds - Histogram for CSI RPC latency
   - Automatically records all CSI methods (NodeStageVolume, CreateVolume, etc.)

2. Node-Level Mount/Unmount Metrics (for detailed tracking):
   - csi_node_mount_operations_total - Counter for mount operations
   - csi_node_mount_duration_seconds - Histogram for mount latency
   - csi_node_umount_operations_total - Counter for unmount operations
   - csi_node_umount_duration_seconds - Histogram for unmount latency
   - csi_node_nvme_connect_operations_total - Counter for NVMe-oF connects
   - csi_node_nvme_connect_duration_seconds - Histogram for NVMe-oF latency

3. NFS Transport (xprt) Statistics:
   - Detailed NFS connection metrics from /proc/self/mountstats

Components:
- MetricsRegistry: Context manager for CSI operations, mount/unmount, and NVMe operations
- get_metrics_registry(): Factory function for creating MetricsRegistry instances
- HTTP server: Serves metrics at /metrics and health check at /health

Usage:
    # CSI operation metrics (automatic in base.py when metrics_enabled=True)
    if CONF.metrics_enabled:
        metrics_registry = get_metrics_registry(
            params, hostname=CONF.node_id, driver_name=CONF.plugin_name
        )
        with metrics_registry.csi_operation(method_name):
            # CSI method implementation
            pass
    
    # Mount/unmount metrics (explicit tracking in CSI methods)
    with metrics_registry.mount('nfs'):
        cmd.mount[src, tgt].run()

Endpoints:
- /metrics - Prometheus metrics (CSI RPCs + mount/unmount + NFS transport stats)
- /health  - Health check endpoint
"""

import json
import os
import re
import time
import queue
import threading
from collections import Counter as CollCounter
from enum import Enum
from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

from prometheus_client import (
    Counter,
    Histogram,
    Gauge,
    generate_latest,
    CONTENT_TYPE_LATEST,
)
from plumbum.commands.processes import ProcessTimedOut
from plumbum import ProcessExecutionError
from vast_csi.common.caching import cached_property

from vast_csi.logging import logger
from vast_csi.exceptions import Abort
from vast_csi.csi_types import (
    INVALID_ARGUMENT,
    NOT_FOUND,
    ALREADY_EXISTS,
    RESOURCE_EXHAUSTED,
    FAILED_PRECONDITION,
    ABORTED,
    UNAVAILABLE,
    INTERNAL,
    UNKNOWN,
)
from vast_csi.filesystem_utils import MountInfo, host_commands
from vast_csi.utils import normalize_ip
from vast_csi.block_utils import get_hostnqn_from_sysfs, list_nvme_sessions, NVME_CLASS_PATH

# ================================================================
# Constants
# ================================================================

XPRT_WORKERS = 3
# Upper bound on IPs expanded from one VAST NFS 'remoteports=' range
MAX_REMOTEPORTS_ADDRESSES = 1024

# CSI volume mounts are always under this kubelet subdirectory.
# This distinguishes them from non-CSI NFS mounts e.g. manual mounts
_CSI_MOUNT_MARKER = "volumes/kubernetes.io~csi"

# Default histogram buckets for CSI operations
# Buckets: 0-1s, 1-5s, 5-20s, 20s+
DEFAULT_CSI_BUCKETS = (
    1.0,
    5.0,
    20.0,
    float("inf"),
)

# Default histogram buckets for mount/unmount/NVMe operations
# Buckets: 0-1s, 1-5s, 5-20s, 20s+
DEFAULT_MOUNT_BUCKETS = (
    1.0,
    5.0,
    20.0,
    float("inf"),
)


# ================================================================
# Operation Status Enum
# ================================================================


# Operation status enum
class OperationStatus(str, Enum):
    """Enum for operation status labels in metrics."""

    SUCCESS = "success"
    FAILURE = "failure"
    TIMEOUT = "timeout"


# gRPC status code mapping
def get_grpc_status_code(exception=None):
    """Map exception to gRPC status code string."""

    if exception is None:
        return "OK"

    if isinstance(exception, Abort):
        code_map = {
            INVALID_ARGUMENT: "InvalidArgument",
            NOT_FOUND: "NotFound",
            ALREADY_EXISTS: "AlreadyExists",
            RESOURCE_EXHAUSTED: "ResourceExhausted",
            FAILED_PRECONDITION: "FailedPrecondition",
            ABORTED: "Aborted",
            UNAVAILABLE: "Unavailable",
            INTERNAL: "Internal",
            UNKNOWN: "Unknown",
        }
        return code_map.get(exception.code, "Unknown")

    # Non-CSI exceptions
    return "Exception"


# ================================================================
# Metric Registration (conditional based on service type)
# ================================================================


class MetricFactory:
    """Factory for creating and caching Prometheus metrics based on service type."""

    def __init__(self, is_node_service):
        """
        Initialize the metric factory with service type.

        Args:
            is_node_service (bool): True for node service, False for controller
        """
        self.is_node_service = is_node_service

    @cached_property
    def csi_operations_total(self):
        """Get or create CSI operations total counter (available for all services)."""
        return Counter(
            "csi_plugin_operations_total",
            "Total number of CSI operations by method and status",
            ["driver_name", "method_name", "grpc_status_code", "hostname"],
        )

    @cached_property
    def csi_operations_seconds(self):
        """Get or create CSI operations duration histogram (available for all services)."""
        return Histogram(
            "csi_plugin_operations_seconds",
            "Duration of CSI operations in seconds",
            ["driver_name", "method_name", "grpc_status_code", "hostname"],
            buckets=DEFAULT_CSI_BUCKETS,
        )

    @cached_property
    def mount_operations_total(self):
        """Get or create mount operations counter (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("Mount metrics are only available for node services")
        return Counter(
            "csi_node_mount_operations_total",
            "Total number of mount operations",
            ["operation_type", "status", "hostname"],
        )

    @cached_property
    def mount_duration_seconds(self):
        """Get or create mount duration histogram (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("Mount metrics are only available for node services")
        return Histogram(
            "csi_node_mount_duration_seconds",
            "Duration of mount operations in seconds",
            ["operation_type", "hostname"],
            buckets=DEFAULT_MOUNT_BUCKETS,
        )

    @cached_property
    def umount_operations_total(self):
        """Get or create umount operations counter (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("Umount metrics are only available for node services")
        return Counter(
            "csi_node_umount_operations_total",
            "Total number of unmount operations",
            ["operation_type", "status", "hostname"],
        )

    @cached_property
    def umount_duration_seconds(self):
        """Get or create umount duration histogram (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("Umount metrics are only available for node services")
        return Histogram(
            "csi_node_umount_duration_seconds",
            "Duration of unmount operations in seconds",
            ["operation_type", "hostname"],
            buckets=DEFAULT_MOUNT_BUCKETS,
        )

    @cached_property
    def nvme_connect_operations_total(self):
        """Get or create NVMe connect operations counter (node service only)."""
        if not self.is_node_service:
            raise RuntimeError(
                "NVMe connect metrics are only available for node services"
            )
        return Counter(
            "csi_node_nvme_connect_operations_total",
            "Total number of NVMe-oF connect operations",
            ["status", "hostname"],
        )

    @cached_property
    def nvme_connect_duration_seconds(self):
        """Get or create NVMe connect duration histogram (node service only)."""
        if not self.is_node_service:
            raise RuntimeError(
                "NVMe connect metrics are only available for node services"
            )
        return Histogram(
            "csi_node_nvme_connect_duration_seconds",
            "Duration of NVMe-oF connect operations in seconds",
            ["hostname"],
            buckets=DEFAULT_MOUNT_BUCKETS,
        )

    @cached_property
    def xprt_total(self):
        """Get or create xprt total gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge("csi_node_nfs_xprt_total", "Total number of NFS transports")

    @cached_property
    def xprt_connected(self):
        """Get or create xprt connected gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_connected", "Number of NFS transports in CONNECTED state"
        )

    @cached_property
    def xprt_pending_total(self):
        """Get or create xprt pending total gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_pending_requests_total",
            "Total pending RPC requests across all transports",
        )

    @cached_property
    def xprt_backlog_total(self):
        """Get or create xprt backlog total gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_backlog_total",
            "Total backlog queue depth across all transports",
        )

    @cached_property
    def xprt_unhealthy(self):
        """Get or create xprt unhealthy gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_unhealthy", "Number of transports with potential issues"
        )

    @cached_property
    def xprt_connected_per_dest(self):
        """Get or create xprt connected state gauge per destination (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_connected_state",
            "All transports to this destination are connected (CONNECTED and BOUND flags set)",
            ["destination"],
        )

    @cached_property
    def xprt_congested(self):
        """Get or create xprt congested gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_congested_state",
            "Any transport to this destination is congested (CONGESTED or CWND_WAIT flags set)",
            ["destination"],
        )

    @cached_property
    def xprt_locked(self):
        """Get or create xprt locked gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_locked_state",
            "Any transport to this destination is locked (LOCKED flag set)",
            ["destination"],
        )

    @cached_property
    def xprt_pending_requests(self):
        """Get or create xprt pending requests gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_pending_requests",
            "Number of pending RPC requests summed over transports to this destination",
            ["destination"],
        )

    @cached_property
    def xprt_backlog_depth(self):
        """Get or create xprt backlog depth gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_backlog_depth",
            "Backlog queue depth summed over transports to this destination",
            ["destination"],
        )

    @cached_property
    def xprt_mounts(self):
        """Get or create xprt mount count gauge per destination (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("xprt metrics are only available for node services")
        return Gauge(
            "csi_node_nfs_xprt_mounts",
            "Number of NFS mounts using this transport",
            ["destination"],
        )

    @cached_property
    def nvme_controller_info(self):
        """Get or create NVMe controller info gauge (node service only)."""
        if not self.is_node_service:
            raise RuntimeError("NVMe controller metrics are only available for node services")
        return Gauge(
            "csi_node_nvme_controller_info",
            "NVMe controller information (1=present, 0=removed)",
            ["controller", "subsysnqn", "hostnqn", "transport", "address", "state", "model", "serial"]
        )


# Global metric factory instance (initialized during server startup)
METRIC_FACTORY: MetricFactory = None


# ---------------------------------------------------------------------------
# Metrics Registry with Auto Exception Handling and Label Injection
# ---------------------------------------------------------------------------


class MetricsRegistry:
    """Metrics registry that auto-injects labels and handles exceptions."""

    def __init__(self, **context_labels):
        """Initialize registry with context labels."""
        self._context_labels = context_labels

    @property
    def context_labels(self):
        """Return a copy of the context labels."""
        return self._context_labels.copy()

    def with_labels(self, label_names, **extra_labels):
        """Extract a subset of context labels matching the given label names."""

        labels = {
            label: self._context_labels.get(label, "unknown")
            for label in label_names
            if label in self._context_labels
        }
        labels.update(extra_labels)
        return labels

    @contextmanager
    def _track_operation(
        self, operation_type, total_metric, duration_metric, skip_error_check=None
    ):
        """
        Common context manager for tracking operation metrics.

        Args:
            operation_type: Operation type label (or None for operations without this label)
            total_metric: Counter metric for total operations
            duration_metric: Histogram metric for operation duration
            skip_error_check: Optional callable(exception) -> bool that returns True
                            if the exception should skip metrics recording and re-raise
        """

        status = OperationStatus.SUCCESS
        record_metrics = True
        start_time = time.monotonic()

        # Prepare operation_type if provided
        operation_labels = {}
        if operation_type is not None:
            operation_labels["operation_type"] = operation_type

        try:
            yield
        except ProcessTimedOut:
            status = OperationStatus.TIMEOUT
            raise
        except ProcessExecutionError as exc:
            # Check if this error should skip metrics recording
            if skip_error_check and skip_error_check(exc):
                record_metrics = False
                raise
            status = OperationStatus.FAILURE
            raise
        finally:
            if record_metrics:
                # Build label subset for total_metric (includes status)
                total_labels = self.with_labels(
                    total_metric._labelnames, status=status.value, **operation_labels
                )
                total_metric.labels(**total_labels).inc()

                # Build label subset for duration_metric (no status)
                duration_labels = self.with_labels(
                    duration_metric._labelnames, **operation_labels
                )
                duration = time.monotonic() - start_time
                duration_metric.labels(**duration_labels).observe(duration)

    @contextmanager
    def mount(self, operation_type):
        """
        Context manager for mount operations with auto exception handling.

        Automatically:
        - Records counter with status label (success/failure/timeout)
        - Records duration histogram
        - Injects all context labels
        - Maps plumbum exceptions to status labels
        - Re-raises exceptions for CSI error handling

        Args:
            operation_type (str): Type of mount operation (nfs, block_mount, etc.)

        Raises:
            ProcessTimedOut: If mount times out
            ProcessExecutionError: If mount fails

        Usage:
            with registry.mount("nfs"):
                cmd.mount['-t', 'nfs', src, tgt].run(timeout=60)
        """
        with self._track_operation(
            operation_type,
            METRIC_FACTORY.mount_operations_total,
            METRIC_FACTORY.mount_duration_seconds,
        ):
            yield

    @contextmanager
    def umount(self, operation_type):
        """
        Context manager for unmount operations with auto exception handling.

        Note: Automatically skips metrics for "not mounted" errors (no-op cases).

        Args:
            operation_type (str): Type of unmount operation (nfs, block_mount, etc.)

        Raises:
            ProcessTimedOut: If unmount times out
            ProcessExecutionError: If unmount fails (including "not mounted")

        Usage:
            with registry.umount("nfs"):
                cmd.umount[path].run(timeout=60)
        """

        def skip_not_mounted(exc):
            """Skip metrics for 'not mounted' errors (no-op cases)."""
            return "not mounted" in exc.stderr

        with self._track_operation(
            operation_type,
            METRIC_FACTORY.umount_operations_total,
            METRIC_FACTORY.umount_duration_seconds,
            skip_error_check=skip_not_mounted,
        ):
            yield

    @contextmanager
    def nvme_connect(self):
        """
        Context manager for NVMe-oF connect operations.

        Usage:
            with registry.nvme_connect():
                connect_nvme_targets(discovery_server=..., host_nqn=...)
        """
        with self._track_operation(
            operation_type=None,  # NVMe metrics don't have operation_type label
            total_metric=METRIC_FACTORY.nvme_connect_operations_total,
            duration_metric=METRIC_FACTORY.nvme_connect_duration_seconds,
        ):
            yield

    @contextmanager
    def csi_operation(self, method_name):
        """Context manager for tracking CSI RPC operation metrics.

        Tracks execution time and status code (success/error) for CSI operations.
        """
        start_time = time.monotonic()
        exception = None

        try:
            yield
        except Exception as exc:
            # Capture exception for status code mapping
            exception = exc
            raise
        finally:
            duration = time.monotonic() - start_time
            grpc_status = get_grpc_status_code(exception)

            total_labels = self.with_labels(
                METRIC_FACTORY.csi_operations_total._labelnames,
                method_name=method_name,
                grpc_status_code=grpc_status,
            )
            duration_labels = self.with_labels(
                METRIC_FACTORY.csi_operations_seconds._labelnames,
                method_name=method_name,
                grpc_status_code=grpc_status,
            )

            METRIC_FACTORY.csi_operations_total.labels(**total_labels).inc()
            METRIC_FACTORY.csi_operations_seconds.labels(**duration_labels).observe(
                duration
            )


# ---------------------------------------------------------------------------
# Helper: Extract Labels from CSI Request (for future use)
# ---------------------------------------------------------------------------


def get_metrics_registry(params, hostname, driver_name):
    """
    Create a MetricsRegistry with labels extracted from CSI gRPC request context.

    This helper function extracts volume and snapshot identifiers from the CSI
    request parameters and creates a MetricsRegistry instance with all labels
    pre-configured.

    Args:
        params (dict): CSI request parameters containing:
            - volume_id (str): CSI volume ID (or 'name' for CreateVolume)
        hostname (str): Node hostname/ID (from CONF.node_id) - REQUIRED
        driver_name (str): CSI driver name (from CONF.plugin_name) - REQUIRED

    Returns:
        MetricsRegistry: Instance with pre-configured labels (uses "unknown" defaults if not present)

    Usage (in CSI gRPC method):
        def NodePublishVolume(self, request, context, metrics_registry):
            # metrics_registry is automatically injected via base.py
            # Use it with automatic label injection
            with metrics_registry.mount("nfs"):
                mount(src, tgt, ...)
    """

    labels = {
        "driver_name": driver_name,
        "hostname": hostname,
        # CreateVolume uses 'name', others use 'volume_id'
        "volume_id": params.get("volume_id") or params.get("name", "unknown"),
    }

    return MetricsRegistry(**labels)


# ================================================================
# NFS Transport (xprt) Statistics Parsing
# ================================================================


def _read_file_safe(path, timeout=1):
    """Read sysfs file safely using host_commands.cat with timeout."""

    try:
        p = Path(path)
        if not p.exists():
            return None

        content = host_commands.cat(str(p), timeout=timeout)
        # strip trailing whitespace and null bytes
        content = content.strip().rstrip('\x00').strip()
        return content if content else None

    except (ProcessTimedOut, ProcessExecutionError) as exc:
        logger.warning(f"Failed to read file {path}: {exc}")
        return None


def _parse_info_keyval(content):
    """Parse key=value lines (e.g. from xprt info file) into a dict."""
    result = {}
    for line in (content or "").split("\n"):
        if "=" in line:
            key, val = line.split("=", 1)
            result[key.strip()] = val.strip()
    return result


def _parse_state_flags(state_str):
    """Parse kernel state string into set of flags.

    Kernel format: "state=LOCKED CONNECTED BOUND" or "state=CLOSED"
    Returns: {"LOCKED", "CONNECTED", "BOUND"}
    """
    if not state_str or state_str == "UNKNOWN":
        return set()

    # Remove "state=" prefix if present
    if state_str.startswith("state="):
        state_str = state_str[6:]

    # Split and filter empty
    flags = {flag.strip() for flag in state_str.split() if flag.strip()}

    # Special case: "CLOSED" is a single state
    if state_str.strip() == "CLOSED":
        return {"CLOSED"}

    return flags


def _is_local_address(addr):
    """
    Check if address is localhost/loopback (should not be counted as CSI mount).
    
    Local transports can appear for:
    - System NFS mounts to localhost
    - Debugging/testing scenarios
    - Non-CSI mounts
    
    Args:
        addr: IP address or hostname (may include port)
            IPv4: "127.0.0.1" or "127.0.0.1:2049"
            IPv6: "::1" (no bracket notation in kernel xprt info)
            Note: kernel reports IPv6 as "::1" without brackets, even with port
    
    Returns:
        bool: True if address is local/loopback
    
    Note:
        Callers should filter out "unknown" addresses before calling this function.
        The check below is defensive only (prevents crashes if called incorrectly).
    """
    # Defensive check: unknown/empty addresses should be filtered earlier
    # If we get here, treat as non-local (but this shouldn't happen in normal flow)
    if not addr or addr == "unknown":
        return False
    
    # Strip port if present
    # IPv4: "127.0.0.1:2049" -> "127.0.0.1"
    # IPv6 is tricky: kernel may report "::1" without port, or "::1:2049" which is ambiguous
    # For safety, check before stripping
    clean_addr = addr
    if ':' in addr:
        # Check if it's a full IPv6 address (multiple colons)
        colon_count = addr.count(':')
        if colon_count == 1:
            # Single colon: likely "IP:port" (IPv4 or hostname)
            clean_addr = addr.rsplit(':', 1)[0]
        # else: multiple colons = IPv6 address, keep as-is (e.g., "::1")
    
    # Check common loopback addresses
    loopback_addrs = {
        '127.0.0.1',      # IPv4 loopback
        'localhost',      # hostname
        '::1',            # IPv6 loopback
        '0.0.0.0',        # Any/all interfaces (shouldn't appear in dstaddr, but check)
        '::',             # IPv6 any
    }
    
    # Case-insensitive check for hostname (handles "localhost", "LOCALHOST", "LocalHost", etc.)
    return clean_addr.lower() in loopback_addrs or clean_addr.startswith('127.')


def _is_transport_healthy(state_flags, pending, backlog):
    """Check if transport is healthy based on state and queue depths."""
    if "CONNECTED" not in state_flags:
        return False
    if (
        "OFFLINE" in state_flags
        or "CLOSING" in state_flags
        or "CLOSE_WAIT" in state_flags
    ):
        return False
    if "CONGESTED" in state_flags:
        return False
    if pending > 100 or backlog > 50:
        return False
    return True


def _read_xprt_state_and_flags(xprt_dir):
    """Read state file and return (raw_string, set of flags).
    
    Supports both kernel naming conventions:
    - Newer: 'state' file
    - Older: 'xprt_state' file
    """
    # Try newer kernel naming first
    state_raw = _read_file_safe(xprt_dir / "state")
    
    # Fallback to older kernel naming
    if not state_raw:
        state_raw = _read_file_safe(xprt_dir / "xprt_state")
    
    if not state_raw:
        state_raw = "UNKNOWN"
    
    return state_raw, _parse_state_flags(state_raw)


# Tracks whether the one-shot warning about an unpatched sunrpc sysfs kernel has
# already been emitted, so we don't spam logs once per scrape.
_sunrpc_srcaddr_warning_emitted = False
_kernel_srcaddr_safe_cache = None


def _kernel_has_sunrpc_srcaddr_fix():
    """Return True if running kernel is believed to include the fix for
    CVE-2022-48816 ("SUNRPC: lock against ->sock changing during sysfs read").

    Reading /sys/kernel/sunrpc/xprt-switches/*/xprt-*/srcaddr on unpatched
    kernels can race with xprt->sock being NULL'd, triggering a NULL deref in
    rpc_sysfs_xprt_srcaddr_show() -> kernel_getsockname(). On nodes with
    panic_on_oops=1 this becomes a kernel panic and reboot.

    The upstream fix landed in mainline 5.17 (commit 1a44d846a9d7). Distros
    backported it to various stable trees at unknown point releases, so we
    cannot reliably tell from uname alone which 5.15.y or 5.16.y kernels are
    patched. To stay safe we treat anything below 5.17 as potentially affected
    (false-positive: patched 5.15/5.16 kernels lose the srcaddr-derived
    label, but never panic). If the version cannot be parsed we also fail
    closed and skip the read.
    """
    global _kernel_srcaddr_safe_cache
    if _kernel_srcaddr_safe_cache is not None:
        return _kernel_srcaddr_safe_cache

    safe = False
    try:
        release = os.uname().release  # e.g. "5.15.0-122-generic", "6.8.0-40-generic"
        m = re.match(r"(\d+)\.(\d+)", release)
        if m:
            major, minor = int(m.group(1)), int(m.group(2))
            safe = (major, minor) >= (5, 17)
    except (OSError, ValueError, AttributeError):
        safe = False

    _kernel_srcaddr_safe_cache = safe
    return safe


def _read_xprt_info(xprt_dir):
    """Read info file and return dict (srcaddr, dstaddr, etc.).
    
    Supports both kernel naming conventions:
    - Newer: 'info' file with key=value format
    - Older: Separate 'dstaddr', 'srcaddr', 'xprt_info' files
    
    Note: On older kernels, pending/backlog are in xprt_info as
    'pending_q_len' and 'backlog_q_len' instead of separate files.

    Note (CVE-2022-48816): On kernels older than 5.17 (mainline) we skip the
    'srcaddr' read because rpc_sysfs_xprt_srcaddr_show() can NULL-deref when
    the xprt socket is torn down concurrently. See
    _kernel_has_sunrpc_srcaddr_fix() for the rationale.
    """
    # Try newer kernel naming: single 'info' file with key=value pairs
    info_raw = _read_file_safe(xprt_dir / "info")
    if info_raw:
        return _parse_info_keyval(info_raw)

    # Fallback to older kernel naming: separate files for each field
    info = {}
    
    # Read destination address
    dstaddr = _read_file_safe(xprt_dir / "dstaddr")
    if dstaddr:
        info["dstaddr"] = dstaddr.strip()

    # Read source address only on kernels with the CVE-2022-48816 fix; on
    # unpatched kernels this read can crash the node.
    if _kernel_has_sunrpc_srcaddr_fix():
        srcaddr = _read_file_safe(xprt_dir / "srcaddr")
        if srcaddr:
            info["srcaddr"] = srcaddr.strip()
    else:
        global _sunrpc_srcaddr_warning_emitted
        if not _sunrpc_srcaddr_warning_emitted:
            _sunrpc_srcaddr_warning_emitted = True
            logger.warning(
                "Skipping NFS xprt 'srcaddr' metric reads: running kernel "
                "may be affected by CVE-2022-48816 (SUNRPC sysfs NULL deref "
                "in rpc_sysfs_xprt_srcaddr_show). The 'local_addr' label on "
                "csi_node_nfs_xprt_* metrics will be reported as 'unknown'. "
                "To restore the label, upgrade to a kernel >= 5.17 or a "
                "distro kernel containing the backport."
            )

    # Read xprt_info file (contains key=value pairs including pending_q_len, backlog_q_len)
    xprt_info_raw = _read_file_safe(xprt_dir / "xprt_info")
    if xprt_info_raw:
        info.update(_parse_info_keyval(xprt_info_raw))

    return info


def _read_xprt_queues(xprt_dir, info_dict=None):
    """Read pending and backlog queue depths.
    
    Supports both kernel naming conventions:
    - Newer: Separate 'pending' and 'backlog' files
    - Older: Values in xprt_info as 'pending_q_len' and 'backlog_q_len'
    
    Args:
        xprt_dir: Path to xprt directory
        info_dict: Optional dict from _read_xprt_info() to check for queue values
    
    Returns:
        Tuple of (pending, backlog)
    """
    pending = 0
    backlog = 0
    
    # Try newer kernel: separate files
    pending_raw = _read_file_safe(xprt_dir / "pending")
    backlog_raw = _read_file_safe(xprt_dir / "backlog")
    
    if pending_raw:
        try:
            pending = int(pending_raw.strip())
        except (ValueError, AttributeError):
            pending = 0
    
    if backlog_raw:
        try:
            backlog = int(backlog_raw.strip())
        except (ValueError, AttributeError):
            backlog = 0
    
    # If files don't exist, try older kernel: check info_dict for queue values
    if pending == 0 and backlog == 0 and info_dict:
        # Older kernels have these in xprt_info file
        if "pending_q_len" in info_dict:
            try:
                pending = int(info_dict["pending_q_len"])
            except (ValueError, TypeError):
                pass
        
        if "backlog_q_len" in info_dict:
            try:
                backlog = int(info_dict["backlog_q_len"])
            except (ValueError, TypeError):
                pass
    
    return pending, backlog


def _parse_single_xprt(xprt_dir):
    """Parse a single xprt directory and return stats dict, or None on skip/error."""
    match = re.match(r"xprt-(\d+)-(\w+)", xprt_dir.name)
    if not match:
        return None

    try:
        _xprt_id, protocol = match.groups()

        #  Check state first - if CLOSED, skip immediately without reading other files
        state_raw, state_flags = _read_xprt_state_and_flags(xprt_dir)
        if "CLOSED" in state_flags:
            return None

        # read dstaddr early to check for loopback before reading other files
        dstaddr = _read_file_safe(xprt_dir / "dstaddr")
        if dstaddr:
            dstaddr = dstaddr.strip()

        if not dstaddr:
            return None

        if _is_local_address(dstaddr):
            return None

        # continue: non-closed, non-loopback transports
        info = _read_xprt_info(xprt_dir)
        info["dstaddr"] = dstaddr

        pending, backlog = _read_xprt_queues(xprt_dir, info)
    except (OSError, ValueError) as e:
        logger.warning(f"Failed to parse {xprt_dir.name}: {e}")
        return None

    is_healthy = _is_transport_healthy(state_flags, pending, backlog)
    return {
        "id": f"{xprt_dir.parent.name}/{xprt_dir.name}",
        "protocol": protocol,
        "local_addr": info.get("srcaddr", "unknown"),
        "remote_addr": dstaddr,
        "state": state_raw,
        "state_flags": list(state_flags),
        "pending": pending,
        "backlog": backlog,
        "healthy": is_healthy,
    }


def collect_xprt_stats():
    """Collect all xprt statistics from sysfs.

    Uses a producer/consumer: the producer enumerates xprt
    directories and feeds them into a queue; worker threads parse each
    xprt in parallel (sysfs reads can block on kernel locks, so
    concurrency keeps overall latency low).

    Returns:
        list: Per-transport dicts with keys like remote_addr, state_flags, pending, backlog, healthy, etc.
    """
    base_path = Path("/sys/kernel/sunrpc/xprt-switches")

    if not base_path.exists():
        # Not on Linux or NFS not loaded
        return []

    all_transports = []
    lock = threading.Lock()
    work_queue = queue.Queue()

    def worker(worker_id):
        """Consumer: pull xprt dirs from the queue and parse them."""
        while True:
            xprt_dir = work_queue.get()
            if xprt_dir is None:
                break
            try:
                xprt_data = _parse_single_xprt(xprt_dir)
                if xprt_data:
                    with lock:
                        all_transports.append(xprt_data)
            except Exception as e:
                logger.warning(f"Worker-{worker_id} failed on {xprt_dir}: {e}")
            finally:
                work_queue.task_done()

    # Start worker threads
    workers = []
    for i in range(XPRT_WORKERS):
        t = threading.Thread(target=worker, args=(i,), daemon=True)
        t.start()
        workers.append(t)

    # Producer: enumerate xprt directories and feed the queue
    for switch_dir in sorted(base_path.glob("switch-*")):
        for xprt_dir in sorted(switch_dir.glob("xprt-*")):
            work_queue.put(xprt_dir)

    # Wait for all items to be processed
    work_queue.join()
    # Send poison pill (None) to each worker to signal graceful shutdown
    # Timeout prevents hanging if queue is somehow blocked (should never happen in practice)
    for _ in workers:
        work_queue.put(None, timeout=2)

    return all_transports


# Track active destinations to detect removed transports
_xprt_previous_destinations = set()


def _nfs_server_addresses(mount: MountInfo) -> set[str]:
    """Return the set of NFS server IPs used by this mount.

    The mount source may be a DNS name (e.g. 'Z5VQ.vip.example.com:/path'), so prefer the
    kernel-resolved 'addr=' super option. The VAST NFS client also connects to every IP
    listed in 'remoteports=' ('~'-separated IPs or 'first-last' ranges).
    """
    addresses = set()
    for opt in mount.super_options.split(","):
        name, _, value = opt.partition("=")
        if name == "addr" and value:
            addresses.add(normalize_ip(value))
        elif name == "remoteports" and value:
            for part in value.split("~"):
                start, _, end = part.partition("-")
                try:
                    first, last = ip_address(start), ip_address(end or start)
                except ValueError:
                    continue  # e.g. remoteports=dns
                count = int(last) - int(first) + 1
                if first.version == last.version and 0 < count <= MAX_REMOTEPORTS_ADDRESSES:
                    addresses.update(str(first + i) for i in range(count))
    if not addresses and (host := mount.server_host):
        addresses.add(normalize_ip(host))
    return addresses


def _count_nfs_mounts_per_destination():
    """Count NFS mounts per destination IP from /proc/self/mountinfo.

    Parses mount info to find NFS mounts and counts how many mounts
    each NFS server IP is handling. This provides visibility into
    transport utilization (one transport can serve multiple mounts).

    Returns:
        dict: Mapping of destination IP to mount count, e.g. {"172.21.112.4": 2, "172.21.112.3": 1}
    """

    counts = CollCounter()
    try:
        for mount in MountInfo.from_host():
            if not mount.fs_type.startswith("nfs"):
                continue
            # Skip /host/ prefix duplicates
            if mount.mount_point.startswith(str(host_commands.HOST_MOUNT)):
                continue
            # Only count CSI-managed mounts, not manual or non-CSI NFS mounts
            if _CSI_MOUNT_MARKER not in mount.mount_point:
                continue
            counts.update(_nfs_server_addresses(mount))
    except Exception as e:
        logger.warning(f"Failed to count NFS mounts: {e}")

    return dict(counts)


def _parse_nvme_traddr(full_address):
    """Extract traddr (target address) from NVMe address string.
    e.g. 'traddr=10.95.40.74,trsvcid=4420,src_addr=...' -> '10.95.40.74'
    """
    if not full_address or not isinstance(full_address, str):
        return "unknown"
    for part in full_address.split(","):
        part = part.strip()
        if part.startswith("traddr="):
            return part.split("=", 1)[1].strip()
    return full_address


def collect_nvme_controller_stats():
    """
    Collect NVMe controller information from nvme-cli and sysfs.
    
    Only reports VAST controllers (model="VASTData"). Physical NVMe devices
    and other non-VAST controllers are filtered out.
    
    Returns:
        list[dict]: Controller info with keys:
            - controller: controller name (e.g., "nvme0")
            - subsysnqn: subsystem NQN
            - hostnqn: host NQN
            - transport: tcp/rdma
            - address: traddr only (target address IP/hostname)
            - state: controller state from sysfs
            - model: device model
            - serial: serial number
    """
    
    controllers = []
    
    try:
        for session in list_nvme_sessions():
            # HostNQN is optional (nvme-cli 1.x doesn't include it); fall back to sysfs (see block_utils.get_hostnqn_from_sysfs)
            hostnqn = session.get("HostNQN") or "unknown"
            
            for subsys in session.Subsystems:
                if hostnqn == "unknown":
                    hostnqn = get_hostnqn_from_sysfs(subsys) or "unknown"
                subsysnqn = subsys.NQN
                
                for path in subsys.Paths:
                    controller_name = path.Name
                    transport = path.Transport
                    full_address = path.Address
                    # Metric address label: traddr only (target address)
                    address = _parse_nvme_traddr(full_address) if full_address else "unknown"
                    
                    # Read additional info from sysfs
                    ctrl_path = NVME_CLASS_PATH / controller_name
                    state = _read_file_safe(ctrl_path / "state") or "unknown"
                    model = _read_file_safe(ctrl_path / "model") or "unknown"
                    serial = _read_file_safe(ctrl_path / "serial") or "unknown"
                    
                    # Only report VAST controllers (CSI driver scope)
                    if model.strip() != "VASTData":
                        continue
                    
                    controllers.append({
                        "controller": controller_name,
                        "subsysnqn": subsysnqn,
                        "hostnqn": hostnqn,
                        "transport": transport,
                        "address": address,
                        "state": state,
                        "model": model,
                        "serial": serial,
                    })
    except Exception as e:
        logger.warning(f"Failed to collect NVMe controller stats: {e}")
    
    return controllers


def update_xprt_metrics():
    """Update Prometheus xprt metrics from current sysfs state."""
    global _xprt_previous_destinations
    
    try:
        all_transports = collect_xprt_stats()

        # Count CSI NFS mounts per destination IP — this is the source of truth
        # for which destinations belong to this CSI driver.
        mount_counts = _count_nfs_mounts_per_destination()
        csi_ips = set(mount_counts)

        # Filter transports to only those serving CSI mounts
        csi_transports = []
        for transport in all_transports:
            dest = normalize_ip(transport["remote_addr"])
            if dest in csi_ips:
                transport["_dest"] = dest  # stash stripped IP for reuse below
                csi_transports.append(transport)

        # Update aggregate metrics from CSI-relevant transports only
        METRIC_FACTORY.xprt_total.set(len(csi_transports))
        METRIC_FACTORY.xprt_connected.set(
            sum(1 for x in csi_transports if "CONNECTED" in x["state_flags"])
        )
        METRIC_FACTORY.xprt_pending_total.set(
            sum(x["pending"] for x in csi_transports)
        )
        METRIC_FACTORY.xprt_backlog_total.set(
            sum(x["backlog"] for x in csi_transports)
        )
        METRIC_FACTORY.xprt_unhealthy.set(
            sum(1 for x in csi_transports if not x["healthy"])
        )

        # Several transports can share one destination (nconnect, remoteports),
        # so aggregate per destination instead of letting the last one win.
        per_dest = {}
        for transport in csi_transports:
            state_flags = set(transport["state_flags"])
            agg = per_dest.setdefault(
                transport["_dest"],
                {"connected": True, "congested": False, "locked": False, "pending": 0, "backlog": 0},
            )
            # Connected only if every transport has both CONNECTED and BOUND flags
            agg["connected"] &= "CONNECTED" in state_flags and "BOUND" in state_flags
            # Congested/locked if any transport is (CONGESTED or CWND_WAIT / LOCKED)
            agg["congested"] |= "CONGESTED" in state_flags or "CWND_WAIT" in state_flags
            agg["locked"] |= "LOCKED" in state_flags
            agg["pending"] += transport["pending"]
            agg["backlog"] += transport["backlog"]

        # Track current destinations (only those with CSI mounts)
        current_destinations = set(per_dest)

        for dest, agg in per_dest.items():
            METRIC_FACTORY.xprt_connected_per_dest.labels(destination=dest).set(int(agg["connected"]))
            METRIC_FACTORY.xprt_congested.labels(destination=dest).set(int(agg["congested"]))
            METRIC_FACTORY.xprt_locked.labels(destination=dest).set(int(agg["locked"]))
            METRIC_FACTORY.xprt_pending_requests.labels(destination=dest).set(agg["pending"])
            METRIC_FACTORY.xprt_backlog_depth.labels(destination=dest).set(agg["backlog"])

        # Set mount counts for CSI destinations
        for dest in current_destinations:
            METRIC_FACTORY.xprt_mounts.labels(destination=dest).set(
                mount_counts[dest]
            )

        # When a transport is removed, completely remove its metric label combinations
        removed_destinations = _xprt_previous_destinations - current_destinations
        for dest in removed_destinations:
            try:
                # Access internal _metrics dict to remove label combinations
                # Label values must be passed as a tuple
                METRIC_FACTORY.xprt_connected_per_dest._metrics.pop((dest,))
                METRIC_FACTORY.xprt_congested._metrics.pop((dest,))
                METRIC_FACTORY.xprt_locked._metrics.pop((dest,))
                METRIC_FACTORY.xprt_pending_requests._metrics.pop((dest,))
                METRIC_FACTORY.xprt_backlog_depth._metrics.pop((dest,))
                METRIC_FACTORY.xprt_mounts._metrics.pop((dest,))
                logger.debug("Removed metrics for disappeared destination: %s", dest)
            except KeyError:
                # Label combination may not exist (e.g., first run after restart)
                pass

        # Update tracking set for next iteration
        _xprt_previous_destinations = current_destinations

    except Exception as e:
        logger.warning(f"Failed to update xprt metrics: {e}")


# Global tracking for NVMe controller cleanup
_nvme_previous_controllers = set()


def update_nvme_controller_metrics():
    """Update Prometheus NVMe controller metrics from nvme-cli and sysfs."""
    global _nvme_previous_controllers
    
    try:
        controllers = collect_nvme_controller_stats()
        
        # Track current controllers by name
        current_controllers = set()
        
        for ctrl in controllers:
            ctrl_name = ctrl["controller"]
            current_controllers.add(ctrl_name)
            
            # Set gauge to 1 for each present controller
            METRIC_FACTORY.nvme_controller_info.labels(
                controller=ctrl_name,
                subsysnqn=ctrl["subsysnqn"],
                hostnqn=ctrl["hostnqn"],
                transport=ctrl["transport"],
                address=ctrl["address"],
                state=ctrl["state"],
                model=ctrl["model"],
                serial=ctrl["serial"]
            ).set(1)
        
        # Remove metrics for controllers that disappeared
        removed_controllers = _nvme_previous_controllers - current_controllers
        for ctrl_name in removed_controllers:
            logger.debug(f"NVMe controller removed: {ctrl_name}")
            # Note: Full label cleanup would require storing all label combinations
            # For now, the metric will naturally stop being updated
        
        # Update tracking set
        _nvme_previous_controllers = current_controllers
        
    except Exception as e:
        logger.warning(f"Failed to update NVMe controller metrics: {e}")


# ================================================================
# HTTP Server with Custom Endpoints
# ================================================================


class MetricsHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler for /metrics and /health endpoints."""

    # Class variable to store whether this is a node service
    collect_xprt_metrics = False
    
    # Class variable to control NVMe controller metrics collection
    collect_nvme_controller_metrics = False

    def log_message(self, format, *args):
        """Use our logger instead of stderr."""
        logger.debug(f"HTTP {self.client_address[0]}: {format % args}")

    def do_GET(self):
        """Handle GET requests."""
        if self.path == "/metrics":
            self._serve_prometheus_metrics()
        elif self.path in ["/health", "/healthz"]:
            self._serve_health()
        else:
            self.send_error(404, "Not Found")

    def _serve_prometheus_metrics(self):
        """Serve Prometheus metrics."""
        try:
            logger.info("HTTP request for /metrics received")
            # Update xprt metrics only on CSI node (not controller-only)
            if self.collect_xprt_metrics:
                update_xprt_metrics()
            
            # Update NVMe controller metrics only on block node
            if self.collect_nvme_controller_metrics:
                update_nvme_controller_metrics()

            # Generate Prometheus format
            metrics = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.end_headers()
            self.wfile.write(metrics)
            logger.info("Metrics sent successfully")
        except Exception as e:
            logger.error(f"Failed to serve metrics: {e}")
            self.send_error(500, str(e))

    def _serve_health(self):
        """Serve health check endpoint (e.g. for Kubernetes liveness/readiness probes)."""
        response = json.dumps({"status": "ok"})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(response.encode("utf-8"))


def start_metrics_server(port=9090, addr="0.0.0.0", is_node_service=False, collect_nfs_xprt=True, collect_nvme_controller=False):
    """
    Start the metrics HTTP server with Prometheus endpoints.

    When metrics are enabled, failure to start the server is fatal: the error
    is propagated so the process (e.g. CSI node pod) does not run with metrics
    disabled unexpectedly.

    Args:
        port (int): Port to expose metrics on (default: 9090)
        addr (str): Address to bind to (default: 0.0.0.0, all interfaces)
        is_node_service (bool): True for node service (DaemonSet), False for controller
        collect_nfs_xprt (bool): True to collect NFS transport metrics, False to disable
                                 (default: True for NFS driver, set False for block driver)
                                Determines which metrics are registered and whether xprt stats are collected
        collect_nvme_controller (bool): True to collect NVMe controller metrics, False to disable
                                        (default: False for NFS driver, set True for block driver)

    Raises:
        OSError: If the server cannot bind (e.g. port in use).

    Endpoints:
        /metrics - Prometheus metrics (mount/unmount + NFS transport stats + NVMe controller info)
        /health  - Health check (Kubernetes liveness/readiness)
    """

    global METRIC_FACTORY
    METRIC_FACTORY = MetricFactory(is_node_service)

    # Configure xprt metrics collection (only for node services with NFS)
    # Block driver should set collect_nfs_xprt=False since it doesn't use NFS
    MetricsHTTPHandler.collect_xprt_metrics = is_node_service and collect_nfs_xprt
    
    # Configure NVMe controller metrics collection (only for node services with block driver)
    MetricsHTTPHandler.collect_nvme_controller_metrics = is_node_service and collect_nvme_controller

    server = HTTPServer((addr, port), MetricsHTTPHandler)
    server_thread = threading.Thread(
        target=server.serve_forever,
        daemon=True,
        name="metrics-server",
    )
    server_thread.start()

    logger.info("Metrics server started on %s:%s", addr, port)
    logger.info("  - Prometheus: http://%s:%s/metrics", addr, port)
    logger.info("  - Health: http://%s:%s/health", addr, port)
