"""Derive the Online Boutique manifests used in the live campaign from upstream v0.10.7.

Changes: local arm64 images (built from the pinned source tag), no upstream load generator,
frontend exposed as NodePort 30080, namespace `ob`, label `dynapm/service`, pinned redis.
Resources: requests are set equal to the shipped limits (Guaranteed QoS), because in-place
resize cannot change a pod's QoS class; the shipped limits are the developer's static descriptor.
"""
import sys, yaml
from pathlib import Path

SRC = Path.home() / "third_party/ob-v0.10.7/release/kubernetes-manifests.yaml"
REDIS = sys.argv[2] if len(sys.argv) > 2 else "redis:alpine"
docs = [d for d in yaml.safe_load_all(SRC.read_text()) if d]
out = []
for d in docs:
    name = d["metadata"]["name"]
    if name == "loadgenerator":
        continue
    d["metadata"]["namespace"] = "ob"
    if d["kind"] == "Service" and name == "frontend-external":
        d["spec"]["type"] = "NodePort"
        d["spec"]["ports"][0]["nodePort"] = 30080
    if d["kind"] == "Deployment":
        tpl = d["spec"]["template"]
        tpl["metadata"].setdefault("labels", {})["dynapm/service"] = name
        for c in tpl["spec"]["containers"]:
            img = c["image"]
            if "microservices-demo/" in img:
                svc = img.split("microservices-demo/")[1].split(":")[0]
                c["image"] = f"dynapm-ob/{svc}:v0.10.7-arm64"
                c["imagePullPolicy"] = "Never"
            elif img.startswith("redis"):
                c["image"] = REDIS
                c["imagePullPolicy"] = "Never"
            lim = c.get("resources", {}).get("limits")
            if lim:
                c["resources"]["requests"] = dict(lim)          # Guaranteed QoS
            c.setdefault("resizePolicy", [{"resourceName": "cpu", "restartPolicy": "NotRequired"},
                                          {"resourceName": "memory", "restartPolicy": "NotRequired"}])
    out.append(d)
Path(sys.argv[1]).write_text(yaml.safe_dump_all(out, sort_keys=False))
print(len(out), "objects")
