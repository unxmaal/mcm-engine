# mcm-engine Helm chart

Deploys the mcm-engine MCP daemon on Kubernetes in the "database is authoritative"
posture, the k8s equivalent of [`examples/docker-compose.yml`](../../../examples/docker-compose.yml).
Storage, counters, and search run on Postgres; all durable state lives there. The session
axis is in-memory only (live nudge counters, reset on restart), so the app pod is stateless
and can scale horizontally.

By default the chart bundles a minimal single-instance Postgres (a first-party StatefulSet
plus a PersistentVolumeClaim, pinned to `postgres:16-alpine`), so there is no external chart
dependency. Set `postgresql.enabled: false` to point at an external managed database instead.

## Install

```bash
helm install mcm deploy/helm/mcm-engine \
  --set postgresql.auth.password=<pick-a-password> \
  --set mcm.allowedHosts={mcm-engine.example.com}
```

Clients connect on the encrypted port, 8443, after being paired once. `helm install` prints
the two commands; they are:

```bash
kubectl exec deploy/mcm-mcm-engine -- mcm-engine status              # where things stand, and the next step
kubectl exec deploy/mcm-mcm-engine -- mcm-engine pair --name laptop  # one line; paste it into `mcm-hook pair` on the client
```

Give the Service an address clients can reach (`service.type=LoadBalancer` or `NodePort`; an
Ingress cannot carry this port) and set `mcm.publicUrl=https://HOST:8443` to it, so that
pairing strings carry the right address.

The old address, plain HTTP on 8080, is still published in this release. For a local client:

```bash
kubectl port-forward svc/mcm-mcm-engine 8080:8080
# then point an MCP client at http://127.0.0.1:8080/mcp
```

## An Ingress

Paired clients need no Ingress: give the Service an address. If you want one anyway, there
are two kinds, and only one of them works with paired clients.

An Ingress that **passes the connection through** hands the encrypted bytes to the server
untouched. The client still sees the server's own key, which is the thing it checks, so
pairing works as it does without an Ingress. Set `ingress.passthrough=true`: the Ingress then
goes to port 8443 and holds no certificate. Turning passthrough on is done on the ingress
controller and differs from one to the next, so the annotations are yours to add; the chart
cannot check that it is on.

An Ingress that **ends the connection itself** (one with a certificate, `ingress.tls`) shows
clients its own key, not the server's. A paired client would refuse it, correctly: that is
what a machine in the middle looks like. Such an Ingress can only carry plain HTTP on to the
server, from another pod. That is the old address. It still renders in this release, with a
note, and does not render with `mcm.pairedOnly=true`; 6.0.0 does not serve it.

`mcm.pairedOnly=true` is what 6.0.0 does by default. The server refuses to start with plain
HTTP open beyond its pod, the Service publishes the encrypted port only, and the probes go on
working because they run inside the pod.

## The server's key

The server makes a key on its first start and clients know it by that key. The chart keeps it
on a PersistentVolumeClaim (`<release>-mcm-engine-identity`, 64Mi, kept when the release is
uninstalled), mounted at `identity.mountPath`, so a replaced pod is the same server. Because
that claim is `ReadWriteOnce` by default, the Deployment is recreated, not rolled, on an
upgrade: the new pod could not mount the volume beside the old one.

More than one replica needs every pod to hold the same key. Set
`identity.persistence.accessModes={ReadWriteMany}` with a storage class that supports it, or
name such a claim in `identity.persistence.existingClaim` with `existingClaimShared=true`.
Without one of those `replicaCount` above 1 does not render, and the error says why: each
replica would make its own key, and a paired client would meet a different server from one
connection to the next. A Secret is not offered for the key: the server writes beside it
(the certificate it remakes from the key, and the key it signs clients with).

## External database

```bash
helm install mcm deploy/helm/mcm-engine \
  --set postgresql.enabled=false \
  --set externalDatabase.dsn='postgresql://user:pass@host:5432/db' \
  --set mcm.allowedHosts={mcm-engine.example.com}
```

Or reference an existing secret (key `dsn`) with `externalDatabase.existingSecret`.

## Key values

| Key | Default | Purpose |
|-----|---------|---------|
| `image.repository` / `image.tag` | `ghcr.io/unxmaal/mcm-engine` / chart appVersion | Image to run. **Pin an immutable ref**: a release `X.Y.Z`, a per-commit `sha-<commit>`, or best of all a digest via `image.digest` — never `:main`/`:latest` in a real deployment (they move). See [docs/releasing.md](../../../docs/releasing.md). |
| `replicaCount` | `1` | Daemon replicas. **Keep at 1 unless you have session affinity.** KB state is in Postgres, but per-session governance state (`ScopedTracker`, #83) and the streamable-HTTP session transport live **in-process** — a client's requests must reach the pod that ran its `initialize`. See [docs/scaling.md](../../../docs/scaling.md) before raising this. |
| `mcm.allowedHosts` | `[]` | Host values clients connect by. Ingress hosts are added automatically. Required past the DNS-rebinding guard. |
| `mcm.dnsRebindingProtection` | `true` | Set false to accept any Host header (trusted networks only). |
| `mcm.authRequired` | `false` | Require a bearer token on the HTTP transport. |
| `postgresql.enabled` | `true` | Bundle Postgres. False uses `externalDatabase`. |
| `postgresql.auth.password` | `""` | Required when bundling Postgres. |
| `postgresql.persistence.size` | `8Gi` | Bundled-Postgres PVC size. |
| `mcm.tlsPort` | `8443` | The encrypted port, for paired clients. `0` turns it off; no key is made. |
| `mcm.publicUrl` | `""` | The address clients use for the encrypted port, `https://HOST:PORT`. Goes into pairing strings; its host is let past the Host check. |
| `identity.persistence.enabled` | `true` | Keep the server's key on a PersistentVolumeClaim. False loses it with the pod. |
| `identity.persistence.accessModes` | `[ReadWriteOnce]` | `ReadWriteMany` is required for more than one replica. |
| `identity.persistence.existingClaim` / `existingClaimShared` | `""` / `false` | Use a claim made elsewhere; say whether every replica can mount it. |
| `service.type` | `ClusterIP` | Service type. |
| `service.port` | `8080` | Plain HTTP, the old address. `0` stops publishing it and keeps plain HTTP inside the pod, which 6.0.0 requires. Not with `ingress.enabled`. |
| `service.tlsPort` | `8443` | The Service port of the encrypted port. |
| `podSecurityContext.fsGroup` | `1000` | Lets the image's user write the key to the volume. |
| `deploymentStrategy` | `{}` | Left empty: `Recreate` when the key's volume is one a single pod can mount. |
| `ingress.enabled` | `false` | Enable an Ingress (hosts add themselves to `allowedHosts`). |
| `ingress.passthrough` | `false` | Send the Ingress to the encrypted port. Your controller must pass connections through untouched. Not with `ingress.tls`. |
| `mcm.pairedOnly` | `false` | What 6.0.0 does: `MCM_PAIRED_ONLY=1`, no plain port on the Service, no Ingress to plain HTTP. |

## Probes

Liveness asks `GET /healthz` and readiness `GET /readyz`, with `curl` run inside the pod over
plain HTTP on loopback. They do not use the encrypted port, which serves paired clients only,
and they keep working when plain HTTP is no longer served to other machines. With bundled
Postgres the server waits for the database in an init container before it starts.

## Upgrades and schema

Schema migrations run automatically on daemon startup, idempotent and `IF NOT EXISTS`-guarded.
Back up the database before an upgrade on live data. With bundled Postgres:

```bash
kubectl exec sts/mcm-postgres -- pg_dump -U mcm -d mcm -Fc > backup.dump
```
