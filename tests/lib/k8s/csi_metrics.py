"""Scrape the CSI plugin Prometheus endpoint and inspect node NFS state from inside the plugin pod.

Everything runs through ``kubectl exec ... python3`` in the ``csi-vast-plugin`` container, so the
test sees exactly what the driver sees (hostNetwork port, mountinfo, sunrpc sysfs) without needing
a Service, port-forward or Prometheus.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from prometheus_client.parser import text_string_to_metric_families

from lib.constants import CSI_NAMESPACE
from vast_csi.common.timing import wait
from vast_csi.common.units import MINUTE
from vast_csi.utils import normalize_ip

PLUGIN_CONTAINER = "csi-vast-plugin"
NODE_APP = "csi-vast-node"
CONTROLLER_APP = "csi-vast-controller"
EXEC_TIMEOUT = 60
POD_READY_TIMEOUT = 3 * MINUTE
# The plugin opens the metrics port ~20s after its container reports Ready.
SERVER_START_TIMEOUT = 2 * MINUTE

_HTTP_GET = """
import sys, urllib.request, urllib.error
try:
    resp = urllib.request.urlopen(sys.argv[1], timeout=30)
    print(resp.status)
    sys.stdout.write(resp.read().decode())
except urllib.error.HTTPError as exc:
    print(exc.code)
except urllib.error.URLError as exc:
    print(0)
    sys.stdout.write(str(exc.reason))
"""

_CSI_NFS_MOUNTS = """
import json, sys
marker = "volumes/kubernetes.io~csi/"
mounts = []
for line in open("/proc/self/mountinfo"):
    left, _, right = line.partition(" - ")
    fields, sb = left.split(), right.split()
    if len(fields) < 5 or len(sb) < 3 or not sb[0].startswith("nfs"):
        continue
    if marker not in fields[4] or fields[4].startswith("/host/"):
        continue
    mounts.append({"mount_point": fields[4], "source": sb[1], "options": sb[2]})
print(json.dumps(mounts))
"""

# Never read 'srcaddr': it can NULL-deref on kernels without the CVE-2022-48816 fix.
_SUNRPC_TRANSPORTS = """
import glob, json, os
base = "/sys/kernel/sunrpc/xprt-switches"
if not os.path.isdir(base):
    print("null")
    raise SystemExit
def read(path):
    # Match vast_csi.metrics._read_file_safe: strip whitespace and trailing NULs so a
    # NUL-only 'state' file falls through to 'xprt_state' the same way the driver does.
    try:
        with open(path) as f:
            content = f.read().strip().rstrip(chr(0)).strip()
        return content
    except OSError:
        return ""
out = []
for xprt in sorted(glob.glob(base + "/switch-*/xprt-*")):
    out.append({
        "id": xprt[len(base) + 1:],
        "dstaddr": read(xprt + "/dstaddr"),
        "state": read(xprt + "/state") or read(xprt + "/xprt_state"),
    })
print(json.dumps(out))
"""

_RESOLVE = """
import socket, sys
try:
    print(socket.gethostbyname(sys.argv[1]))
except OSError:
    print("")
"""


@dataclass(frozen=True)
class Sample:
    name: str
    labels: dict
    value: float


class MetricsSnapshot:
    """Parsed Prometheus text exposition."""

    def __init__(self, samples: list[Sample]):
        self.samples = samples

    @classmethod
    def parse(cls, text: str) -> "MetricsSnapshot":
        return cls([
            Sample(s.name, dict(s.labels), s.value)
            for family in text_string_to_metric_families(text)
            for s in family.samples
        ])

    @classmethod
    def merge(cls, snapshots: list["MetricsSnapshot"]) -> "MetricsSnapshot":
        return cls([s for snap in snapshots for s in snap.samples])

    def names(self) -> set[str]:
        return {s.name for s in self.samples}

    def series(self, name: str, **labels) -> list[Sample]:
        """Samples named *name* whose labels include every given label."""
        return [
            s for s in self.samples
            if s.name == name and all(s.labels.get(k) == v for k, v in labels.items())
        ]

    def value(self, name: str, **labels) -> float:
        """Sum of matching samples (0 when absent, like an unobserved counter)."""
        return sum(s.value for s in self.series(name, **labels))

    def label_values(self, name: str, label: str) -> set[str]:
        return {s.labels[label] for s in self.series(name) if label in s.labels}


@dataclass(frozen=True)
class NfsMount:
    mount_point: str
    source: str
    options: dict

    @property
    def server_host(self) -> str:
        if self.source.startswith("["):
            return self.source[1:].partition("]")[0]
        return self.source.partition(":")[0]

    @property
    def addr(self) -> Optional[str]:
        """Kernel-resolved server IP ('addr=' super option)."""
        addr = self.options.get("addr")
        return normalize_ip(addr) if addr else None


@dataclass
class CsiPluginPod:
    k8s: object
    name: str
    node_name: str
    port: int
    namespace: str = CSI_NAMESPACE

    @classmethod
    def find_all(cls, k8s, app: str, *, chart: str = "vastcsi", node_name: Optional[str] = None) -> list["CsiPluginPod"]:
        """Running, non-terminating plugin pods, waiting out a rollout in progress."""
        where = f"running {chart} {app!r} pod" + (f" on node {node_name!r}" if node_name else "")
        return wait(POD_READY_TIMEOUT, lambda: cls._running(k8s, app, chart, node_name), message=f"no {where}")

    @classmethod
    def _running(cls, k8s, app: str, chart: str, node_name: Optional[str]) -> list["CsiPluginPod"]:
        pods = k8s.pods.get(labels={"app": app, "app.kubernetes.io/name": chart}, namespace=CSI_NAMESPACE)
        found = []
        for pod in pods:
            if pod.status.phase != "Running" or pod.metadata.get("deletionTimestamp"):
                continue
            if node_name and pod.spec.nodeName != node_name:
                continue
            container = next(c for c in pod.spec.containers if c.name == PLUGIN_CONTAINER)
            env = {e.name: e.get("value") for e in container.get("env", [])}
            assert env.get("X_CSI_METRICS_ENABLED") == "true", (
                f"metrics are disabled on {pod.metadata.name} (X_CSI_METRICS_ENABLED={env.get('X_CSI_METRICS_ENABLED')!r})"
            )
            found.append(cls(k8s, pod.metadata.name, pod.spec.nodeName, int(env["X_CSI_METRICS_PORT"])))
        return found or None

    @classmethod
    def find(cls, k8s, app: str, **kwargs) -> "CsiPluginPod":
        return cls.find_all(k8s, app, **kwargs)[0]

    def python(self, script: str, *args: str) -> str:
        return self.k8s.kubectl(
            "exec", "-n", self.namespace, self.name, "-c", PLUGIN_CONTAINER, "--",
            "python3", "-c", script, *args,
            timeout=EXEC_TIMEOUT,
        )

    def http_get(self, path: str) -> tuple[int, str]:
        """GET from the plugin's metrics port; waits while the server is still starting (connection refused)."""
        url = f"http://127.0.0.1:{self.port}{path}"

        def get():
            status, _, body = self.python(_HTTP_GET, url).partition("\n")
            return (int(status), body) if int(status) else False

        return wait(SERVER_START_TIMEOUT, get, sleep=2,
                    message=f"metrics server on {self.name} never answered {url}")

    def scrape(self) -> MetricsSnapshot:
        status, body = self.http_get("/metrics")
        assert status == 200, f"GET /metrics on {self.name} returned {status}: {body[:500]}"
        return MetricsSnapshot.parse(body)

    def csi_nfs_mounts(self, pv_name: Optional[str] = None) -> list[NfsMount]:
        mounts = [
            NfsMount(
                m["mount_point"],
                m["source"],
                dict(opt.partition("=")[::2] for opt in m["options"].split(",")),
            )
            for m in json.loads(self.python(_CSI_NFS_MOUNTS))
        ]
        if pv_name:
            mounts = [m for m in mounts if f"/kubernetes.io~csi/{pv_name}/" in m.mount_point]
        return mounts

    def sunrpc_transports(self) -> Optional[list[dict]]:
        """Transports from sunrpc sysfs, or None when the kernel lacks xprt-switches (< 5.14)."""
        return json.loads(self.python(_SUNRPC_TRANSPORTS))

    def resolve(self, hostname: str) -> str:
        return self.python(_RESOLVE, hostname).strip()


def scrape_all(pods: list[CsiPluginPod]) -> MetricsSnapshot:
    return MetricsSnapshot.merge([pod.scrape() for pod in pods])
