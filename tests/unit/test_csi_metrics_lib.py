"""Tests for the e2e metrics scraping helpers (tests/lib/k8s/csi_metrics.py)."""
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from lib.k8s import csi_metrics
from lib.k8s.csi_metrics import MetricsSnapshot, NfsMount


def _exposition():
    registry = CollectorRegistry()
    ops = Counter("csi_plugin_operations_total", "ops", ["method_name", "grpc_status_code"], registry=registry)
    ops.labels("CreateVolume", "OK").inc(2)
    ops.labels("CreateVolume", "InvalidArgument").inc()
    hist = Histogram("csi_plugin_operations_seconds", "secs", ["method_name"], buckets=(1.0, 5.0), registry=registry)
    hist.labels("CreateVolume").observe(0.5)
    hist.labels("CreateVolume").observe(3)
    gauge = Gauge("csi_node_nfs_xprt_mounts", "mounts", ["destination"], registry=registry)
    gauge.labels("10.0.0.1").set(2)
    gauge.labels("fd00::1").set(1)
    return generate_latest(registry).decode()


def test_snapshot_parses_counters_histograms_and_gauges():
    snap = MetricsSnapshot.parse(_exposition())

    assert snap.value("csi_plugin_operations_total", method_name="CreateVolume") == 3
    assert snap.value("csi_plugin_operations_total", grpc_status_code="OK") == 2
    assert snap.value("csi_plugin_operations_total", method_name="DeleteVolume") == 0
    assert snap.value("csi_plugin_operations_seconds_count", method_name="CreateVolume") == 2
    assert snap.value("csi_plugin_operations_seconds_bucket", le="+Inf") == 2
    assert snap.value("csi_plugin_operations_seconds_bucket", le="1.0") == 1
    assert snap.label_values("csi_node_nfs_xprt_mounts", "destination") == {"10.0.0.1", "fd00::1"}
    assert "csi_node_nfs_xprt_mounts" in snap.names()


def test_snapshot_merge_sums_across_pods():
    snap = MetricsSnapshot.merge([MetricsSnapshot.parse(_exposition())] * 2)
    assert snap.value("csi_plugin_operations_total", grpc_status_code="OK") == 4


def test_nfs_mount_server_host_and_addr():
    dns = NfsMount("/m", "Z5VQ.vip.example.com:/k8s/pvc-1", {"vers": "4.1", "addr": "10.0.0.1"})
    assert dns.server_host == "Z5VQ.vip.example.com"
    assert dns.addr == "10.0.0.1"
    v6 = NfsMount("/m", "[fd00::1]:/k8s", {"addr": "fd00:0::1"})
    assert v6.server_host == "fd00::1"
    assert v6.addr == "fd00::1"
    assert NfsMount("/m", "h:/p", {}).addr is None


def test_in_pod_scripts_run():
    """The scripts are shipped to the plugin container as `python3 -c`; make sure they execute."""
    def run(script, *args):
        return subprocess.run([sys.executable, "-c", script, *args], capture_output=True, text=True, check=True).stdout

    assert isinstance(json.loads(run(csi_metrics._CSI_NFS_MOUNTS)), list)
    transports = json.loads(run(csi_metrics._SUNRPC_TRANSPORTS))
    assert transports is None or isinstance(transports, list)
    assert run(csi_metrics._RESOLVE, "localhost").strip() == "127.0.0.1"
    assert run(csi_metrics._RESOLVE, "no-such-host.invalid").strip() == ""


def test_sunrpc_reader_strips_trailing_nuls_like_driver(tmp_path):
    """NUL-only state must fall through to xprt_state (same as metrics._read_file_safe)."""
    switch = tmp_path / "switch-1" / "xprt-1"
    switch.mkdir(parents=True)
    (switch / "dstaddr").write_text("172.21.112.4\x00")
    (switch / "state").write_bytes(b"\x00\x00")
    (switch / "xprt_state").write_text("state=CONNECTED BOUND\x00")

    script = csi_metrics._SUNRPC_TRANSPORTS.replace(
        '/sys/kernel/sunrpc/xprt-switches',
        str(tmp_path),
    )
    transports = json.loads(subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True,
    ).stdout)
    assert transports == [{
        "id": "switch-1/xprt-1",
        "dstaddr": "172.21.112.4",
        "state": "state=CONNECTED BOUND",
    }]


def test_http_get_script_reports_status_and_body():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                body = _exposition().encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        run = lambda url: subprocess.run(
            [sys.executable, "-c", csi_metrics._HTTP_GET, url], capture_output=True, text=True, check=True,
        ).stdout
        status, _, body = run(f"{base}/metrics").partition("\n")
        assert status == "200"
        assert MetricsSnapshot.parse(body).value("csi_plugin_operations_total") == 3
        assert run(f"{base}/nope").strip() == "404"
    finally:
        server.shutdown()
        server.server_close()
    assert run(f"{base}/metrics").partition("\n")[0] == "0", "connection refused must report status 0"
