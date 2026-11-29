import shlex
from typing import Optional

import tenacity

from vast_csi.common.units import MINUTE

from plumbum import FG
from plumbum.commands.processes import ProcessExecutionError

from lib.builders.base import resource_name
from lib.k8s._base import KubernetesResource

EXEC_TIMEOUT = 2 * MINUTE


class Namespace(KubernetesResource):
    resource_type = "namespace"

    def create(self, name: Optional[str] = None):
        name = resource_name("namespace", name)
        self.k8s.kubectl["create", "ns", name] & FG
        self.k8s.creation_recorder.record(self.resource_type, name, namespace=None)
        return name

    def ensure(self, name: str) -> str:
        from vast_csi.common.bunch import Bunch
        self.apply([Bunch.from_dict({
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": name},
        })])
        return name

    def allow_privileged(self, name: str = "default"):
        """CSI pods need privileged PSA. OpenShift CRC restricts namespaces by default."""
        self.k8s.kubectl[
            "label", "ns", name, "--overwrite",
            "pod-security.kubernetes.io/enforce=privileged",
            "pod-security.kubernetes.io/audit=privileged",
            "pod-security.kubernetes.io/warn=privileged",
            "security.openshift.io/scc.podSecurityLabelSync=false",
        ] & FG

    def delete(self, name: str, **_):
        self.k8s.kubectl["delete", self.resource_type, name, "--ignore-not-found"] & FG


class Pod(KubernetesResource):
    resource_type = "pod"

    def create(self, builder, record_on_create=None):
        # Pods are immutable for volumes/mounts; leftover pods from a failed run
        # make `kubectl apply` try an in-place update and fail.
        manifest = builder.result()
        self.delete(
            name=manifest.metadata.name,
            namespace=manifest.metadata.get("namespace", "default"),
        )
        return self._apply_and_record(manifest, record_on_create=record_on_create)

    @tenacity.retry(
        retry=tenacity.retry_if_exception(lambda e: isinstance(e, ProcessExecutionError) and "EOF" in str(e)),
        stop=tenacity.stop_after_attempt(6),
        wait=tenacity.wait_fixed(1),
        reraise=True,
    )
    def exec(self, pod_name: str, command: str, *, timeout: float = EXEC_TIMEOUT):
        """Run *command* in a pod via kubectl exec. Use this to inspect volume data.

        A command blocked on wedged storage would otherwise hang the whole run,
        since kubectl exec waits on the container forever.
        """
        return self.k8s.kubectl(
            *["exec", "-t", pod_name, "--"] + shlex.split(command),
            timeout=timeout,
        )

    def ls(self, pod_name: str, path: str = "/shared") -> list[str]:
        """List files at *path* inside a running pod (never mount on the test host)."""
        out = (self.exec(pod_name, f"ls -1 {path}") or "").strip()
        return [name for name in out.splitlines() if name]

    def read(self, pod_name: str, path: str, *, head: int = 1) -> str:
        """Read a file inside a running pod via kubectl exec."""
        cmd = f"head -{head} {path}" if head else f"cat {path}"
        return (self.exec(pod_name, cmd) or "").strip()


class Deployment(KubernetesResource):
    resource_type = "deployment"

    def create(self, builder, record_on_create=None):
        return self._apply_and_record(builder.result(), record_on_create=record_on_create)


class StatefulSet(KubernetesResource):
    resource_type = "statefulset"

    def create(self, builder, record_on_create=None):
        return self._apply_and_record(builder.result(), record_on_create=record_on_create)
