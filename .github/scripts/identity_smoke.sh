#!/usr/bin/env bash
# #433: the image serves TLS with a key that outlives the container when it sits on a volume.
set -euo pipefail

image="$1"
tag="identity-smoke-$$"
vol="$tag-vol"

cleanup() {
  docker rm -fv "$tag-a" "$tag-b" "$tag-c" >/dev/null 2>&1 || true
  docker volume rm "$vol" >/dev/null 2>&1 || true
}
trap cleanup EXIT

pin_of() {
  local name="$1" pin=""
  for _ in $(seq 1 30); do
    if pin=$(docker exec "$name" mcm-engine identity pin 2>/dev/null) && [ -n "$pin" ]; then
      printf '%s\n' "$pin"
      return 0
    fi
    sleep 1
  done
  docker logs "$name" >&2
  echo "no pin from $name" >&2
  return 1
}

serving_tls() {
  local name="$1" port="$2"
  for _ in $(seq 1 30); do
    if curl -sk "https://127.0.0.1:$port/healthz" >/dev/null; then
      return 0
    fi
    sleep 1
  done
  docker logs "$name" >&2
  echo "$name does not answer TLS on $port" >&2
  return 1
}

docker volume create "$vol" >/dev/null
docker run -d --name "$tag-a" -v "$vol:/home/mcm/identity" -p 127.0.0.1:18443:8443 "$image" >/dev/null
first=$(pin_of "$tag-a")
serving_tls "$tag-a" 18443
if docker logs "$tag-a" 2>&1 | grep -c "will not survive" >/dev/null; then
  echo "a container with a volume was told its key will not survive" >&2
  exit 1
fi
docker logs "$tag-a" 2>&1 | grep -c "key pin $first" >/dev/null
docker rm -fv "$tag-a" >/dev/null

docker run -d --name "$tag-b" -v "$vol:/home/mcm/identity" -p 127.0.0.1:18443:8443 "$image" >/dev/null
second=$(pin_of "$tag-b")
serving_tls "$tag-b" 18443
[ "$first" = "$second" ] || { echo "the pin changed across a replacement on one volume: $first then $second" >&2; exit 1; }
# Asked from inside the container, so the answer does not depend on the host's curl.
versions=$(docker exec "$tag-b" python -c '
import socket, ssl
def shake(top):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if top is not None:
        ctx.maximum_version = top
    try:
        with socket.create_connection(("127.0.0.1", 8443), timeout=10) as raw:
            with ctx.wrap_socket(raw) as tls:
                return tls.version()
    except (ssl.SSLError, OSError):
        return "refused"
print(shake(None), shake(ssl.TLSVersion.TLSv1_2))
')
[ "$versions" = "TLSv1.3 refused" ] || { echo "wanted TLS 1.3 served and TLS 1.2 refused, got: $versions" >&2; exit 1; }
docker rm -fv "$tag-b" >/dev/null

docker run -d --name "$tag-c" -p 127.0.0.1:18443:8443 "$image" >/dev/null
third=$(pin_of "$tag-c")
docker logs "$tag-c" 2>&1 | grep -c "will not survive" >/dev/null || {
  docker logs "$tag-c" >&2
  echo "a container with no volume did not say its key will not survive" >&2
  exit 1
}
[ "$third" != "$first" ] || { echo "control failed: a container with no volume has the volume's key" >&2; exit 1; }
[ "$(docker inspect -f '{{.State.Health.Status}}' "$tag-c")" != "unhealthy" ]
echo "identity smoke ok: $first kept on the volume; no volume is said"
