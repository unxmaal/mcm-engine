#!/usr/bin/env bash
# #435: on a real cluster the chart's server answers on the encrypted port, pairs a client's line, and keeps
# its key when its pod is replaced. Needs kind, helm, kubectl and docker; touches no kubeconfig but its own.
set -euo pipefail

image="${1:?usage: chart_smoke.sh IMAGE}"
cluster="mcm-chart-$$"
work="$(mktemp -d "${TMPDIR:-/tmp}/chart-smoke.XXXXXX")"
export KUBECONFIG="$work/kubeconfig"

cleanup() {
  kind delete cluster --name "$cluster" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

kind create cluster --name "$cluster" --wait 180s >/dev/null
kind load docker-image "$image" --name "$cluster" >/dev/null

engine() { kubectl exec deploy/kb-mcm-engine -- "$@"; }
said() { echo "chart smoke: $*" >&2; }
show() {
  kubectl get pods,pvc >&2 || true
  kubectl describe pods -l app.kubernetes.io/component=engine >&2 || true
  kubectl exec deploy/kb-mcm-engine -- curl -s -m 5 http://127.0.0.1:8080/readyz >&2 || true
  kubectl logs -l app.kubernetes.io/component=engine --tail=200 2>/dev/null | grep -v '"GET /' | tail -40 >&2 || true
}

if ! helm install kb deploy/helm/mcm-engine --wait --timeout "${CHART_SMOKE_TIMEOUT:-6m}" \
    --set postgresql.auth.password=scratch --set mcm.publicUrl=https://kb.example.org:8443 \
    --set image.repository="${image%:*}" --set image.tag="${image##*:}" --set image.pullPolicy=Never >/dev/null; then
  show
  said "the chart did not become ready"
  exit 1
fi

pin_before="$(engine mcm-engine identity pin)"
engine mcm-engine status
status="$(engine mcm-engine status --json)"
check() {
  printf '%s' "$status" | python3 -c "
import json, sys
s = json.load(sys.stdin)
want = {'key survives a restart': s['identity']['survives_restart'], 'encrypted port up': s['listeners']['encrypted']['up'],
        'the port holds the key': s['listeners']['encrypted']['holds_key'], 'address from the chart': s['address']['source'] == 'MCM_PUBLIC_URL'}
bad = [k for k, v in want.items() if not v]
sys.exit('chart smoke: not true on the cluster: ' + ', '.join(bad) if bad else 0)"
}
check
line="$(engine mcm-engine pair --name smoke 2>/dev/null)"
case "$line" in mcm-pair-v1.*) ;; *) said "pair printed no pairing string"; exit 1 ;; esac

kubectl delete pod -l app.kubernetes.io/component=engine --wait >/dev/null
if ! kubectl rollout status deploy/kb-mcm-engine --timeout=4m >/dev/null; then
  show
  said "the server did not come back after its pod was deleted"
  exit 1
fi
pin_after="$(engine mcm-engine identity pin)"
if [ "$pin_before" != "$pin_after" ] || [ -z "$pin_after" ]; then
  said "the key pin changed when the pod was replaced: $pin_before then $pin_after"
  exit 1
fi
status="$(engine mcm-engine status --json)"
check

if helm upgrade kb deploy/helm/mcm-engine --reuse-values --set replicaCount=2 >"$work/two.log" 2>&1; then
  said "two replicas on a volume one pod can mount were accepted"
  exit 1
fi
grep -q "its own key" "$work/two.log" || { cat "$work/two.log" >&2; said "the refusal does not say why"; exit 1; }

echo "chart ok: the pod was replaced and the key pin is the same ($pin_after); two replicas with no shared volume are refused"
