"""Helm render smoke tests for operator child charts.

Defaults leave list/map fields empty, so indent bugs in `toYaml | indent`
often slip through. These cases force nonempty structured values and require
`helm template` output to parse as YAML.

Lives under tests/helm/ (not tests/unit/) so loading does not pull the CSI
plugin unit conftest.
"""

from __future__ import annotations

import copy
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CRD_CHARTS = ROOT / "charts" / "vastcsi-operator" / "crd-charts"
DRIVER_CHART = CRD_CHARTS / "vastcsidriver"
RELEASE = "testdriver"
NAMESPACE = "vast-csi"

HELM = shutil.which("helm")
pytestmark = pytest.mark.skipif(HELM is None, reason="helm CLI not found")

# Nonempty shapes that historically break bad `{{ toYaml ... | indent N }}`
# (literal spaces before the expression + multiline list/map).
# replicationEnabled forces vast-addons.yaml onto the render path.
STRUCTURED_VALUES = {
    "replicationEnabled": True,
    "imagePullSecrets": [
        {"name": "regcred-a"},
        {"name": "regcred-b"},
    ],
    "controller": {
        "runOnControlPlane": True,
        "nodeSelector": {"topology.kubernetes.io/zone": "az1"},
        "tolerations": [
            {
                "key": "custom-taint",
                "operator": "Exists",
                "effect": "NoSchedule",
            },
            {
                "key": "another-taint",
                "operator": "Exists",
                "effect": "NoSchedule",
            },
        ],
        "podAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {
                        "matchLabels": {"app": "csi-controller"},
                    },
                    "topologyKey": "kubernetes.io/hostname",
                }
            ]
        },
    },
    "node": {
        "nodeSelector": {"node.kubernetes.io/instance-type": "storage"},
        "tolerations": [
            {
                "key": "node-custom",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ],
    },
}

AUTO_TOLERATION_KEYS = {
    "node-role.kubernetes.io/control-plane",
    "node-role.kubernetes.io/master",
}

CUSTOM_TOLERATION_KEYS = {"custom-taint", "another-taint"}
IPS_NAMES = ["regcred-a", "regcred-b"]


def _ensure_deps(chart: Path) -> None:
    charts_dir = chart / "charts"
    if charts_dir.is_dir() and any(charts_dir.iterdir()):
        return
    proc = subprocess.run(
        [HELM, "dependency", "build", str(chart)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(
            f"helm dependency build failed for {chart.name}: {proc.stderr or proc.stdout}"
        )


def _helm_template(chart: Path, values: dict) -> list[dict]:
    _ensure_deps(chart)
    proc = subprocess.run(
        [
            HELM,
            "template",
            RELEASE,
            str(chart),
            "-n",
            NAMESPACE,
            "-f",
            "-",
        ],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(f"helm template failed for {chart.name}: {proc.stderr or proc.stdout}")
    try:
        docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    except yaml.YAMLError as exc:
        pytest.fail(f"rendered YAML from {chart.name} failed to parse: {exc}")
    assert docs, f"helm template for {chart.name} produced no documents"
    return docs


def _workloads(docs: list[dict]) -> list[dict]:
    return [
        d
        for d in docs
        if d.get("kind") in ("Deployment", "DaemonSet")
        and "template" in d.get("spec", {})
    ]


def _deployment(docs: list[dict], name: str) -> dict:
    for doc in _workloads(docs):
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == name:
            return doc
    pytest.fail(f"Deployment {name!r} not found")


def _assert_merged_controller_scheduling(
    pod_spec: dict,
    *,
    role_selector_key: str,
) -> None:
    node_selector = pod_spec.get("nodeSelector") or {}
    assert node_selector.get(role_selector_key) == ""
    assert node_selector.get("topology.kubernetes.io/zone") == "az1"

    keys = {t.get("key") for t in (pod_spec.get("tolerations") or [])}
    assert AUTO_TOLERATION_KEYS <= keys, f"missing auto tolerations: {keys}"
    assert CUSTOM_TOLERATION_KEYS <= keys, f"missing custom tolerations: {keys}"

    ips = pod_spec.get("imagePullSecrets") or []
    assert [i.get("name") for i in ips] == IPS_NAMES


@pytest.mark.parametrize(
    "chart_name",
    ["vastcsidriver", "vastextensionsmanager"],
)
def test_operator_chart_renders_valid_yaml_with_structured_values(chart_name: str):
    chart = CRD_CHARTS / chart_name
    assert chart.is_dir(), f"missing chart {chart}"
    docs = _helm_template(chart, STRUCTURED_VALUES)
    specs = [d["spec"]["template"]["spec"] for d in _workloads(docs)]
    assert specs, f"{chart_name}: no Deployment/DaemonSet rendered"
    assert all(s.get("imagePullSecrets") for s in specs), (
        f"{chart_name}: structured imagePullSecrets missing from some workloads"
    )


def test_vastcsidriver_run_on_control_plane_merges_tolerations():
    docs = _helm_template(DRIVER_CHART, STRUCTURED_VALUES)
    for name in ("csi-vast-controller", "csi-vast-addons"):
        pod_spec = _deployment(docs, name)["spec"]["template"]["spec"]
        _assert_merged_controller_scheduling(
            pod_spec,
            role_selector_key="node-role.kubernetes.io/control-plane",
        )


def test_vastcsidriver_run_on_master_merges_tolerations():
    values = copy.deepcopy(STRUCTURED_VALUES)
    values["controller"]["runOnControlPlane"] = False
    values["controller"]["runOnMaster"] = True

    docs = _helm_template(DRIVER_CHART, values)
    for name in ("csi-vast-controller", "csi-vast-addons"):
        pod_spec = _deployment(docs, name)["spec"]["template"]["spec"]
        _assert_merged_controller_scheduling(
            pod_spec,
            role_selector_key="node-role.kubernetes.io/master",
        )
