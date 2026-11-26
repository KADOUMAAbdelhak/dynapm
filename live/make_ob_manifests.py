"""Derive the Online Boutique manifests used in the live campaign from upstream v0.10.7.

Changes: local arm64 images (built from the pinned source tag), no upstream load generator,
frontend exposed as NodePort 30080, namespace `ob`, label `dynapm/service`, pinned redis.
Resources (third argument): "guaranteed" (default) sets requests equal to the shipped limits
(Guaranteed QoS); "burstable" keeps the shipped requests and limits (Burstable QoS). In-place
resize cannot change a pod's QoS class, so the sizing consumer keeps the deployment's class.

  python3 make_ob_manifests.py OUT.yaml REDIS_IMAGE [guaranteed|burstable]
"""
import sys, yaml
from pathlib import Path

SRC = Path.home() / "third_party/ob-v0.10.7/release/kubernetes-manifests.yaml"
REDIS = sys.argv[2] if len(sys.argv) > 2 else "redis:alpine"
QOS = sys.argv[3] if len(sys.argv) > 3 else "guaranteed"
assert QOS in ("guaranteed", "burstable")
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
            if lim and QOS == "guaranteed":
                c["resources"]["requests"] = dict(lim)          # Guaranteed QoS
            c.setdefault("resizePolicy", [{"resourceName": "cpu", "restartPolicy": "NotRequired"},
                                          {"resourceName": "memory", "restartPolicy": "NotRequired"}])
    out.append(d)
Path(sys.argv[1]).write_text(yaml.safe_dump_all(out, sort_keys=False))
print(len(out), "objects")
