#!/usr/bin/env bash
# Requires an explicit local kind cluster and a prebuilt image. No cloud credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
cluster=${1:?Pass the name of a disposable kind cluster}
image=indiecode:9.0
context=kind-$cluster
if ! kind get clusters | grep -Fxq -- "$cluster"; then
    echo 'Expected a local kind cluster' >&2
    exit 1
fi
export KUBECONFIG
KUBECONFIG=$(mktemp)
discard_config() { python3 -c 'import os; os.unlink(os.environ["KUBECONFIG"])'; }
trap discard_config EXIT
kind get kubeconfig --name "$cluster" > "$KUBECONFIG"
kind load docker-image "$image" --name "$cluster"
namespace=ic-test-$(python3 -c 'import secrets; print(secrets.token_hex(6))')
kubectl_test_namespace() { kubectl --context "$context" --namespace "$namespace" "$@"; }
kubectl --context "$context" create namespace "$namespace"
cleanup() {
    kubectl --context "$context" delete namespace "$namespace" --wait=false || true
    discard_config
}
trap cleanup EXIT

# Only disposable test credentials are sent to this namespace.
python3 - <<'PY' | kubectl_test_namespace apply -f -
import json, secrets
key = secrets.token_urlsafe(32)
print(json.dumps({"apiVersion": "v1", "kind": "Secret",
                  "metadata": {"name": "indiecode-secrets"},
                  "stringData": {"server-keys": key, "client-key": key, "api-key": "fixture"}}))
PY

fixture="$(cat tests/fake_openai.py)
fake = FakeOpenAI()
fake.server.server_close()
ThreadingHTTPServer(('0.0.0.0', 8013), fake._handler()).serve_forever()"
kubectl_test_namespace create deployment model --image="$image" -- python3 -c "$fixture"
kubectl_test_namespace expose deployment model --port=8013
kubectl_test_namespace apply -f k8s/deployment.yaml
kubectl_test_namespace rollout status deployment/model --timeout=120s
kubectl_test_namespace rollout status deployment/indiecode --timeout=120s
kubectl_test_namespace exec deployment/indiecode -- mkdir -p /work/repo
kubectl_test_namespace exec deployment/indiecode -- python3 -c '
import urllib.error, urllib.request
try:
    urllib.request.urlopen("http://localhost:8080/v1/health", timeout=3)
except urllib.error.HTTPError as exc:
    assert exc.code == 401
else:
    raise AssertionError("unauthenticated API request succeeded")
'
kubectl_test_namespace apply -f k8s/job.yaml
if ! kubectl_test_namespace wait --for=condition=complete job/indiecode-review --timeout=90s; then
    kubectl_test_namespace get pods
    kubectl_test_namespace logs job/indiecode-review
    exit 1
fi
kubectl_test_namespace logs job/indiecode-review | grep -F 'fake answer'
