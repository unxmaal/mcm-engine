"""#455, #435: the chart publishes the encrypted port, keeps the server's key on a volume, and refuses replicas
that would each make a key of their own."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "deploy" / "helm" / "mcm-engine"
HELM = shutil.which("helm")


def test_helm_is_there_wherever_ci_runs_this():
    """A skip here would hide the whole file: CI must have helm."""
    if os.environ.get("CI"):
        assert HELM, "helm is not on PATH in CI, so the chart is not tested"


pytestmark = pytest.mark.skipif(HELM is None, reason="no helm; the chart is rendered in CI")


def render(*sets: str, ok: bool = True):
    ran = subprocess.run([HELM, "template", "kb", str(CHART), "--namespace", "kb", "--set",
                          "postgresql.auth.password=pw", *[a for s in sets for a in ("--set", s)]],
                         capture_output=True, text=True, timeout=120)
    if not ok:
        assert ran.returncode != 0, "the chart rendered:\n" + ran.stdout[:400]
        return ran.stderr
    assert ran.returncode == 0, ran.stderr
    return [d for d in yaml.safe_load_all(ran.stdout) if d]


def one(docs, kind: str, name: str = "kb-mcm-engine") -> dict:
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, [(d["kind"], d["metadata"]["name"]) for d in docs]
    return found[0]


def engine(docs) -> dict:
    return one(docs, "Deployment")["spec"]["template"]["spec"]


def test_helm_lint_passes():
    ran = subprocess.run([HELM, "lint", str(CHART), "--set", "postgresql.auth.password=pw"], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_with_the_defaults_the_service_publishes_the_encrypted_port():
    docs = render()
    ports = {p["name"]: p for p in one(docs, "Service")["spec"]["ports"]}
    assert ports["encrypted"]["port"] == 8443 and ports["encrypted"]["targetPort"] == "encrypted"
    assert ports["http"]["port"] == 8080, "the old address is still published in this release"
    held = {p["name"]: p["containerPort"] for p in engine(docs)["containers"][0]["ports"]}
    assert held == {"http": 8080, "encrypted": 8443}
    assert one(docs, "ConfigMap")["data"]["MCM_TLS_PORT"] == "8443"


def test_with_the_defaults_the_servers_key_is_on_a_volume_that_outlives_the_pod():
    docs = render()
    pod = engine(docs)
    mount = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "identity"][0]
    volume = [v for v in pod["volumes"] if v["name"] == "identity"][0]
    claim = one(docs, "PersistentVolumeClaim", "kb-mcm-engine-identity")
    assert volume["persistentVolumeClaim"]["claimName"] == "kb-mcm-engine-identity"
    where = one(docs, "ConfigMap")["data"]["MCM_IDENTITY_DIR"]
    assert where.startswith(mount["mountPath"] + "/"), "the key directory is the server's own, inside the volume"
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep", "uninstalling does not delete the key"
    assert pod["securityContext"]["fsGroup"] == 1000, "the image's user can write to the volume"
    assert one(docs, "Deployment")["spec"]["strategy"] == {"type": "Recreate"}, \
        "a volume one pod can mount cannot be handed over by a rolling update"


def test_the_probes_stay_on_plain_http_inside_the_pod():
    box = engine(render())["containers"][0]
    for probe, path in (("livenessProbe", "/healthz"), ("readinessProbe", "/readyz")):
        command = " ".join(box[probe]["exec"]["command"])
        assert f"http://127.0.0.1:8080{path}" in command and "httpGet" not in box[probe]
    assert box["livenessProbe"]["failureThreshold"] == 6 and box["readinessProbe"]["periodSeconds"] == 10


def test_two_replicas_with_no_shared_volume_are_refused_and_the_reason_is_named():
    said = render("replicaCount=2", ok=False)
    for want in ("replicaCount is 2", "its own key", "ReadWriteMany", "identity.persistence"):
        assert want in said, said
    said = render("replicaCount=2", "identity.persistence.enabled=false", ok=False)
    assert "its own key" in said


def test_two_replicas_on_a_volume_every_pod_can_mount_are_rendered():
    docs = render("replicaCount=2", "identity.persistence.accessModes={ReadWriteMany}")
    assert one(docs, "Deployment")["spec"]["replicas"] == 2
    assert one(docs, "PersistentVolumeClaim", "kb-mcm-engine-identity")["spec"]["accessModes"] == ["ReadWriteMany"]
    assert "strategy" not in one(docs, "Deployment")["spec"]
    docs = render("replicaCount=2", "identity.persistence.existingClaim=shared-keys",
                  "identity.persistence.existingClaimShared=true")
    volume = [v for v in engine(docs)["volumes"] if v["name"] == "identity"][0]
    assert volume["persistentVolumeClaim"]["claimName"] == "shared-keys"
    assert not [d for d in docs if d["kind"] == "PersistentVolumeClaim" and "identity" in d["metadata"]["name"]]
    assert "its own key" in render("replicaCount=2", "identity.persistence.existingClaim=shared-keys", ok=False)


def test_one_replica_with_no_volume_still_renders_and_the_notes_say_the_key_will_be_lost():
    docs = render("identity.persistence.enabled=false")
    volume = [v for v in engine(docs)["volumes"] if v["name"] == "identity"][0]
    assert "emptyDir" in volume
    ran = subprocess.run([HELM, "install", "kb", str(CHART), "--dry-run=client", "--set", "postgresql.auth.password=pw",
                          "--set", "identity.persistence.enabled=false"], capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr
    assert "pair every client again" in ran.stdout


def test_the_address_clients_are_given_is_a_value_and_the_notes_say_how_to_pair():
    docs = render("mcm.publicUrl=https://kb.example.org:8443")
    assert one(docs, "ConfigMap")["data"]["MCM_PUBLIC_URL"] == "https://kb.example.org:8443"
    assert "MCM_PUBLIC_URL" not in one(render(), "ConfigMap")["data"]
    ran = subprocess.run([HELM, "install", "kb", str(CHART), "--dry-run=client", "--set", "postgresql.auth.password=pw"],
                         capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr
    for want in ("mcm-engine status", "mcm-engine pair", "mcm.publicUrl", "mcm-hook pair"):
        assert want in ran.stdout, ran.stdout


def test_the_plain_port_can_be_kept_inside_the_pod_which_is_what_6_needs():
    docs = render("service.port=0")
    assert [p["name"] for p in one(docs, "Service")["spec"]["ports"]] == ["encrypted"]
    assert one(docs, "ConfigMap")["data"]["MCM_PLAIN_HOST"] == "127.0.0.1"
    assert "MCM_PLAIN_HOST" not in one(render(), "ConfigMap")["data"]
    command = " ".join(engine(docs)["containers"][0]["livenessProbe"]["exec"]["command"])
    assert "http://127.0.0.1:8080/healthz" in command, "the probe still reaches it: it runs inside the pod"


def test_an_ingress_with_the_plain_port_kept_inside_the_pod_is_refused_and_says_why():
    said = render("service.port=0", "ingress.enabled=true", ok=False)
    assert "ingress" in said.lower() and "service.port" in said and "plain HTTP" in said


def test_the_encrypted_port_can_be_turned_off_and_then_nothing_about_it_is_rendered():
    docs = render("mcm.tlsPort=0")
    assert [p["name"] for p in one(docs, "Service")["spec"]["ports"]] == ["http"]
    assert one(docs, "ConfigMap")["data"]["MCM_TLS_PORT"] == "0"
    assert not [v for v in engine(docs).get("volumes", []) if v["name"] == "identity"]
    assert render("mcm.tlsPort=0", "service.port=0", ok=False), "a server with no port published is refused"


def test_the_server_waits_for_the_bundled_database_before_it_starts():
    """#459: a server that starts first can stay not-ready; the chart does not let it start first."""
    wait = engine(render())["initContainers"]
    assert len(wait) == 1 and wait[0]["image"] == "postgres:16-alpine"
    command = " ".join(wait[0]["command"])
    assert "pg_isready" in command and "kb-mcm-engine-postgres" in command
    assert "initContainers" not in engine(render("postgresql.enabled=false", "externalDatabase.dsn=postgresql://u:p@db/x"))
