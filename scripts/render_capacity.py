"""Render one isolated treatment for operator review. Never connects to a cluster."""

import argparse
import re
import subprocess
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parents[1]
PIN = BASE / "results/published/20260823T141339Z-8d3374c4-t5-autoscale/manifest.yaml"
SCALING = {"reactive", "cached", "node-cold", "scheduled"}


def render(policy, engine="vllm", image=None, node_class=None):
    if engine == "sglang" and policy in SCALING:
        raise ValueError("SGLang requires a separately verified queue metric")
    if policy in ("node-cold", "scheduled") and not re.fullmatch(
        "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", node_class or ""
    ):
        raise ValueError("Provide the approved EC2NodeClass name")
    pinned = yaml.safe_load(PIN.read_text())
    output = subprocess.check_output(
        [
            "helm",
            "template",
            "vllm",
            str(BASE / "infra/helm/vllm"),
            "-f",
            str(BASE / "infra/helm/vllm/values-lab.yaml"),
            "--set",
            "createNamespace=false",
            "--set",
            "replicaCount=" + ("2" if policy == "two-warm" else "1"),
            "--set",
            "autoscaling.enabled=" + str(policy in SCALING).lower(),
            "--set-string",
            "image.digest=" + pinned["runtime"]["image_digest"],
            "--set-string",
            "model.revision=" + pinned["model"]["revision"],
        ],
        text=True,
    )
    docs = list(yaml.safe_load_all(output))
    dep = next(r for r in docs if r["kind"] == "Deployment")
    pod = dep["spec"]["template"]["spec"]
    container = pod["containers"][0]
    if engine == "sglang":
        if not re.fullmatch(r"[a-z0-9./_-]+@sha256:[a-f0-9]{64}", image or ""):
            raise ValueError("SGLang requires a pinned image digest")
        container.update(
            image=image,
            command=["python3", "-m", "sglang.launch_server"],
            args=[
                "--model-path",
                pinned["model"]["id"],
                "--revision",
                pinned["model"]["revision"],
                "--served-model-name",
                "lab-private",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
                "--dtype",
                "float16",
                "--quantization",
                "awq",
                "--context-length",
                "8192",
                "--max-running-requests",
                "32",
                "--enable-metrics",
                "--api-key",
                "$(VLLM_API_KEY)",
            ],
        )
        pod["volumes"].append({"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "2Gi"}})
        container["volumeMounts"].append({"name": "shm", "mountPath": "/dev/shm"})
    if policy in SCALING:
        scaler = yaml.safe_load((BASE / "infra/k8s/vllm-scaledobject.yaml").read_text())
        if policy == "scheduled":
            scaler["spec"]["triggers"].append(
                {
                    "type": "cron",
                    "metadata": {
                        "timezone": "Etc/UTC",
                        "start": "49 8 * * 1-5",
                        "end": "30 9 * * 1-5",
                        "desiredReplicas": "2",
                    },
                }
            )
        docs.append(scaler)
    if policy == "cached":
        labels = {"app": "prepull-vllm"}
        docs.append(
            {
                "apiVersion": "apps/v1",
                "kind": "DaemonSet",
                "metadata": {"name": "prepull-vllm", "namespace": "model-serving"},
                "spec": {
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "nodeSelector": pod["nodeSelector"],
                            "tolerations": pod["tolerations"],
                            "automountServiceAccountToken": False,
                            "containers": [
                                {
                                    "name": "cache",
                                    "image": container["image"],
                                    "imagePullPolicy": "IfNotPresent",
                                    "command": ["/bin/sh", "-c", "exec sleep infinity"],
                                    "securityContext": {
                                        "allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]},
                                    },
                                }
                            ],
                        },
                    },
                },
            }
        )
    if policy in ("scheduled", "node-cold"):
        docs.append(
            {
                "apiVersion": "karpenter.sh/v1",
                "kind": "NodePool",
                "metadata": {"name": "lab-spare"},
                "spec": {
                    "limits": {"nodes": "1", "nvidia.com/gpu": "1"},
                    "disruption": {"consolidationPolicy": "WhenEmpty", "consolidateAfter": "1m"},
                    "template": {
                        "metadata": {"labels": pod["nodeSelector"]},
                        "spec": {
                            "nodeClassRef": {
                                "group": "karpenter.k8s.aws",
                                "kind": "EC2NodeClass",
                                "name": node_class,
                            },
                            "taints": [
                                {"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}
                            ],
                            "requirements": [
                                {
                                    "key": "node.kubernetes.io/instance-type",
                                    "operator": "In",
                                    "values": ["g6.xlarge"],
                                },
                                {
                                    "key": "karpenter.sh/capacity-type",
                                    "operator": "In",
                                    "values": ["on-demand"],
                                },
                            ],
                        },
                    },
                },
            }
        )
    return docs


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("policy", choices=["one", "two-warm", *sorted(SCALING)])
    parser.add_argument("--engine", choices=["vllm", "sglang"], default="vllm")
    parser.add_argument("--image")
    parser.add_argument("--node-class")
    args = parser.parse_args()
    print(
        yaml.safe_dump_all(
            render(args.policy, args.engine, args.image, args.node_class), sort_keys=False
        )
    )
