#!/usr/bin/env bash
# #438: an image of an older release still starts, reads and writes on a store this checkout has migrated.
set -euo pipefail

image="${1:?usage: older_image_smoke.sh IMAGE [PLATFORM]}"
platform="${2:-}"
tag="older-image-$$"
net="$tag-net"
work="$(mktemp -d "${TMPDIR:-/tmp}/older-image.XXXXXX")"

cleanup() {
  docker rm -fv "$tag-pg" "$tag-old" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

docker network create "$net" >/dev/null
docker run -d --name "$tag-pg" --network "$net" -p 127.0.0.1::5432 \
  -e POSTGRES_USER=mcm -e POSTGRES_PASSWORD=mcm -e POSTGRES_DB=mcm postgres:16-alpine >/dev/null
pg_port=$(docker port "$tag-pg" 5432/tcp | awk '!seen {sub(/.*:/, ""); print; seen=1}')
for _ in $(seq 1 60); do
  docker exec "$tag-pg" pg_isready -U mcm -d mcm >/dev/null 2>&1 && break
  sleep 1
done

# This checkout brings the store to its schema and pairs one client.
OLDER_IMAGE_DSN="postgresql://mcm:mcm@127.0.0.1:$pg_port/mcm" OLDER_IMAGE_HOME="$work/identity" uv run python - <<'PY'
import os
from mcm_engine import clients, identity
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

home = os.environ["OLDER_IMAGE_HOME"]
storage = open_context(os.environ["OLDER_IMAGE_DSN"]).storage
identity.ensure(home)
text = clients.new_pairing(storage, home, url="https://kb.example:8443", name="kept")
key = ec.generate_private_key(ec.SECP256R1())
csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(key, hashes.SHA256())
said = clients.enroll(storage, home, token=clients.parse_pairing(text).token,
                      csr=csr.public_bytes(serialization.Encoding.PEM).decode("ascii"))
storage.set_client_admin(said["client"]["id"], True)
print(f"store at schema {CORE_VERSION}, one client paired and marked for the admin pages")
PY

docker run -d --name "$tag-old" --network "$net" ${platform:+--platform "$platform"} -p 127.0.0.1::8080 \
  -e MCM_TRANSPORT=streamable-http -e MCM_ALLOWED_HOSTS=127.0.0.1 -e MCM_TLS_PORT=0 \
  -e MCM_BACKENDS_STORAGE=postgres -e MCM_POSTGRES_DSN="postgresql://mcm:mcm@$tag-pg:5432/mcm" "$image" >/dev/null
port=$(docker port "$tag-old" 8080/tcp | awk '!seen {sub(/.*:/, ""); print; seen=1}')
ready=""
for _ in $(seq 1 90); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/readyz" || true)" = "200" ]; then
    ready=yes
    break
  fi
  sleep 1
done
[ -n "$ready" ] || { docker logs "$tag-old" >&2; echo "$image never became ready on the migrated store" >&2; exit 1; }

OLDER_IMAGE_PORT="$port" uv run python - <<'PY'
import http.client, json, os

conn = http.client.HTTPConnection("127.0.0.1", int(os.environ["OLDER_IMAGE_PORT"]), timeout=60)
headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

def ask(body, session=None):
    conn.request("POST", "/mcp", body=json.dumps(body), headers={**headers, **({"mcp-session-id": session} if session else {})})
    reply = conn.getresponse()
    return reply.status, reply.getheader("mcp-session-id"), reply.read().decode("utf-8")

status, session, text = ask({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "older-image-smoke", "version": "0"}}})
assert status == 200 and session and "serverInfo" in text, (status, text[:300])
ask({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)

def call(n, name, arguments):
    status, _, text = ask({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}}, session)
    assert status == 200 and '"isError":true' not in text.replace(" ", ""), (name, status, text[:400])
    return text

call(1, "add_knowledge", {"topic": "older-image-smoke", "summary": "written by the older image on the newer schema"})
assert "older-image-smoke" in call(2, "search", {"query": "older-image-smoke"})
print("the older image wrote a finding and found it again")
PY

version=$(docker exec "$tag-pg" psql -U mcm -d mcm -Atc "SELECT version FROM _mcm_versions WHERE component = 'core'")
kept=$(docker exec "$tag-pg" psql -U mcm -d mcm -Atc "SELECT count(*) FROM clients WHERE name = 'kept'")
[ "$kept" = "1" ] || { echo "the client registry did not survive the older image: $kept rows" >&2; exit 1; }
marked=$(docker exec "$tag-pg" psql -U mcm -d mcm -Atc "SELECT admin FROM clients WHERE name = 'kept'")
[ "$marked" = "1" ] || { echo "the client's admin mark did not survive the older image: $marked" >&2; exit 1; }
if docker logs "$tag-old" 2>&1 | grep -ci "traceback" >/dev/null; then
  docker logs "$tag-old" >&2
  echo "$image logged a traceback on the migrated store" >&2
  exit 1
fi
echo "older image ok: $image serves a store at schema $version; the client registry and its admin mark are intact"
