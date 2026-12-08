from __future__ import annotations

import copy
from typing import List

import yaml
from vast_csi.common.units import MINUTE
from plumbum import FG, local

from lib.constants import CHARTS_DIR, CSI_NAMESPACE
from lib.k8s._base import KubernetesResource
from vast_csi.logging import logger


# A cold cluster pulls the sig-storage sidecars serially, which measured ~10
# minutes on CRC. Five minutes only ever passed because the images happened to
# be cached, so a fresh cluster or one that has run image GC always failed here.
CHART_READY_TIMEOUT = 15 * MINUTE

_CHART_POD_LABELS = {
    "vastcsi":   (["csi-vast-controller", "csi-vast-node"], "nfs"),
    "vastblock": (["csi-vast-controller", "csi-vast-node"], "block"),
    "vastcosi":  (["cosi-provisioner"],                     "cosi"),
}


class HelmValues(KubernetesResource):
    resource_type = "helmvalues"

    def __init__(self, k8s):
        super().__init__(k8s)
        self.installed_charts: dict[str, "HelmValues.Chart"] = {}

    class Chart:
        def __init__(
            self,
            k8s,
            name: str,
            namespace: str,
            chart_dir: local.path,
            values: dict,
            condition_running_labels: List[str],
        ):
            self.k8s = k8s
            self.name = name
            self.namespace = namespace
            self.chart_dir = chart_dir
            self.memoized_values = dict(values)
            self.condition_running_labels = condition_running_labels

        def install(self):
            logger.info(f"helm dependency build --skip-refresh {self.chart_dir}")
            dependency_cmd = self.k8s.helm[
                "dependency", "build", "--skip-refresh", str(self.chart_dir),
            ]
            rc, stdout, stderr = dependency_cmd.run(retcode=None)
            if stdout:
                print(stdout)
            if stderr:
                print(stderr, flush=True)
            if rc != 0:
                output = (stdout + "\n" + stderr).strip()
                raise RuntimeError(
                    f"helm dependency build for chart {self.name!r} failed (exit {rc}).\n"
                    f"Command: helm dependency build --skip-refresh {self.chart_dir}\n"
                    f"Output:\n{output}"
                )

            overlay = self.k8s._next_object_yaml_path(self.k8s.helmvalues.resource_type)
            overlay.write(yaml.safe_dump(self.memoized_values, sort_keys=False))
            logger.info(f"helm upgrade --install {self.name} {self.chart_dir} -n {self.namespace}")
            cmd = self.k8s.helm[
                "upgrade", "--install", self.name,
                str(self.chart_dir), "-f", str(overlay),
                "-n", self.namespace,
            ]
            rc, stdout, stderr = cmd.run(retcode=None)
            if stdout:
                print(stdout)
            if stderr:
                print(stderr, flush=True)
            if rc != 0:
                output = (stdout + "\n" + stderr).strip()
                raise RuntimeError(
                    f"helm install of chart {self.name!r} failed (exit {rc}).\n"
                    f"Command: helm upgrade --install {self.name} {self.chart_dir} -n {self.namespace}\n"
                    f"Output:\n{output}"
                )

        def wait(self):
            for label in self.condition_running_labels:
                logger.info(
                    f"Waiting for {self.name} pod app={label} "
                    f"(up to {CHART_READY_TIMEOUT / MINUTE:.0f} min; "
                    "a cold image pull dominates this)"
                )
                self.k8s.pods.wait(
                    timeout=CHART_READY_TIMEOUT,
                    namespace=self.namespace,
                    # app=csi-vast-* is shared across vastcsi/vastblock; pin by chart name.
                    labels=self._pod_labels(label),
                    condition="Running",
                    error_msg=f"Pod with label {label} is not running",
                )
            self._wait_rollouts()
            logger.info(f"{self.name} pods are running")

        def _wait_rollouts(self):
            # An in-place upgrade (e.g. a chart version bump) rolls the pods; the
            # Running check above can match the old pod while it terminates.
            workloads = self.k8s.kubectl(
                "get", "deployment,daemonset", "-n", self.namespace,
                "-l", f"app.kubernetes.io/name={self.name}", "-o", "name",
            ).split()
            for workload in workloads:
                logger.info(f"Waiting for rollout of {workload}")
                self.k8s.kubectl(
                    "rollout", "status", workload, "-n", self.namespace,
                    f"--timeout={int(CHART_READY_TIMEOUT)}s",
                )

        def _pod_labels(self, app: str) -> dict:
            return {"app": app, "app.kubernetes.io/name": self.name}

        def upgrade(self, subst_values: dict):
            # Full-dict replace (not update): callers pass a complete values
            # snapshot so keys removed from the override do not stick around.
            if self.memoized_values == subst_values:
                logger.info(f"Chart {self.name!r}: values unchanged, upgrade skipped.")
                return
            logger.info(f"Chart {self.name!r}: values changed, upgrading.")
            self.memoized_values = copy.deepcopy(subst_values)
            # Uninstall+install (not in-place upgrade): hostNetwork metrics
            # hostPorts cannot surge. Wait until old pods are gone before
            # install, otherwise wait() can match Terminating pods that still
            # report Ready and still carry the previous env.
            self.delete()
            for label in self.condition_running_labels:
                self.k8s.pods.wait(
                    timeout=CHART_READY_TIMEOUT,
                    namespace=self.namespace,
                    labels=self._pod_labels(label),
                    condition="Deleted",
                    error_msg=(
                        f"Old {self.name} pod app={label} still present after uninstall"
                    ),
                )
            self.install()
            self.wait()

        def delete(self):
            self.k8s.helm[
                "uninstall", self.name, "-n", self.namespace
            ] & FG

    def install(
        self,
        charts_dir=None,
        namespace: str = CSI_NAMESPACE,
        subst_values: dict | None = None,
        *,
        subst_values_by_chart: dict[str, dict] | None = None,
        charts: list[str] | None = None,
    ):
        path_to_charts = local.path(str(charts_dir or CHARTS_DIR))
        chart_names = charts or list(_CHART_POD_LABELS)
        for chart_name in chart_names:
            running_labels, _ = _CHART_POD_LABELS[chart_name]
            chart_dir = path_to_charts / chart_name
            if not (chart_dir / "Chart.yaml").exists():
                logger.info(f"Chart {chart_name!r} not found at {chart_dir} — skipping.")
                continue
            chart_values = (
                subst_values_by_chart.get(chart_name, {})
                if subst_values_by_chart is not None
                else (subst_values or {})
            )
            chart = self.Chart(
                self.k8s, chart_name, namespace, chart_dir, chart_values, running_labels,
            )
            chart.install()
            self.installed_charts[chart_name] = chart

        self.k8s.bind_privileged_scc(namespace, list(self.installed_charts))
        self.k8s.dump_csi_workloads(namespace)

        for chart in self.installed_charts.values():
            chart.wait()

    def wait(self, *_, **__):
        raise NotImplementedError("Call wait() on individual Chart objects.")

    def __getattr__(self, item):
        try:
            return self.installed_charts[item]
        except KeyError:
            raise AttributeError(item)
