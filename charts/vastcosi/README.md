# Install COSI driver with Helm 3

## Prerequisites
 - [install Helm](https://helm.sh/docs/intro/quickstart/#install-helm)


### install production version of the driver:
```console
helm repo add vast https://vast-data.github.io/vastcsi
helm install cosi-driver vast/vastcosi -f values.yaml -n vast-cosi --create-namespace
```

### install beta version of the driver:
```console
helm repo add vast https://raw.githubusercontent.com/vast-data/vast-csi/gh-pages-beta
helm install cosi-driver vast/vastcosi -f values.yaml -n vast-cosi --create-namespace
```

> **NOTE:** Optionally modify values.yaml or set overrides via Helm command line 


### install a specific version
```console
helm install cosi-driver vast/vastcosi -f values.yaml -n vast-cosi --create-namespace --version 2.7.5
```

### Upgrade driver
```console
helm upgrade cosi-driver vast/vastcosi -f values.yaml -n vast-cosi
```

### Upgrade helm repository
```console
helm repo update vast
```

### Uninstall driver
```console
helm uninstall cosi-driver  -n vast-cosi
```

### BucketAccess / Bucket / BucketClaim delete heal

Permanent with the COSI driver (extensions-manager): if a `BucketAccess`, `Bucket`, or `BucketClaim` stays Terminating with the stock `cosi.objectstorage.k8s.io/*-protection` finalizer (sidecar sometimes skips delete reconcile under bulk teardown), it annotates `cosi.vastdata.com/delete-reconcile-poke` after a short grace window so objectstorage-sidecar re-runs delete. For stuck claim deletes whose bound `Bucket` still holds `bucket-protection`, the poke is applied to the **Bucket** (sidecar’s Bucket controller is edge-triggered on Buckets; claim-only annotate does not wake it). Poke does not remove the finalizer itself. Separately, if a live Bucket still holds `bucketaccess-bucket-protection` after all `BucketAccess`es for its claim are gone, extensions-manager strips only that orphan finalizer (never `bucket-protection`). For BucketAccess, complementary revoke-heal covers Terminating when the credentials Secret is already gone or grant never finished.

### Credentials flattener

Permanent with the COSI driver: Rook-style flat env vars (`AWS_*` / `BUCKET_*`) from annotated `BucketAccess`.

Flattener uses the extensions-controller image (`{csiVastPlugin.tag}-extensions`). Override with `image.vastExtensionController.repository` / `tag` if needed.

Annotate access with `cosi.vastdata.com/flatten-credentials: "true"`. See `examples/cosi/flatten-credentials.yaml`.

**RBAC / security:** The flattener uses a **ClusterRole** (not a namespaced Role) because `BucketAccess` objects and their credential Secrets can live in application namespaces while the flattener pod runs in the COSI driver namespace — same pattern as the COSI provisioner. That SA can **get/list/watch/create/update/patch/delete Secrets and ConfigMaps in every namespace** on the cluster. The flattener creates sibling `*-flat` objects only for `BucketAccess` annotated with `cosi.vastdata.com/flatten-credentials: "true"`; it does not read arbitrary Secrets. Flat objects duplicate credentials (another copy in the namespace); treat `*-flat` Secrets like the source COSI credential Secret.

### Writable bucket clones (BucketClaim annotations)

Permanent: the extensions-manager sidecar merges per-claim `cosi.vastdata.com/*` annotations into `Bucket.spec.parameters` before provisioning.

Cloning is **opt-in per BucketClass**: set Helm `allowClones: true` (emits parameter `allow_clones=true`). Default is disabled.

Annotate `BucketClaim` (not `BucketClass`):

- `cosi.vastdata.com/sourceBucket: <source-s3-bucket-name>` (selects clone mode; must be a driver-provisioned Bucket)
- `cosi.vastdata.com/blockingClones: "true"` (optional; wait for GSS completion)

Source ownership (namespace / `shareClonesWith`) is enforced by the bucket-params webhook; the driver only checks VMS path and `bucket_owner`. The source Bucket's `BucketClaim` must be in the same namespace as the requesting claim, or the source claim must list the requester with `cosi.vastdata.com/shareClonesWith: "ns-a,ns-b"`. The driver rejects sources whose VMS path is not the exact driver path for that bucket name under the class `root_export`.

See `examples/cosi/cosi-bucket-clone.yaml`.

### Per-bucket quota (BucketClaim annotations)

The bucket-params webhook also passes claim-level quota overrides. Annotate `BucketClaim` with `cosi.vastdata.com/maxSize` (claim wins over BucketClass `max_size` from VCSI-261):

```yaml
metadata:
  annotations:
    cosi.vastdata.com/maxSize: "5Gi"
```

See `examples/cosi/bucketclaim-quota.yaml`.

### search for all available chart versions
```console
helm search repo -l vast
```

### troubleshooting
 - Add `--wait -v=5 --debug` in `helm install` command to get detailed error
 - Use `kubectl describe` to acquire more info

## Multitenancy (per-BucketClass VMS credentials)

COSI supports per-BucketClass VMS credentials via `secretName` /
`secretNamespace` Helm keys (same naming as other charts). The chart emits
`vastdata.com/secret-name` and `vastdata.com/secret-namespace` on the BucketClass.
Create uses those parameters directly; delete, grant, and revoke resolve the same
credentials via `ResolveCOSIBucketAuth`, which looks up the Bucket CR by `bucket_id`
and reads the persisted secret ref — without embedding secrets in `bucket_id`.
If the Bucket has no secret refs (pre-multitenancy buckets), auth falls back to the
chart-level mounted secret at `/opt/vms-auth`.

### VMS auth Secret shape

Create a Kubernetes Secret in the namespace referenced by the BucketClass (or the Helm
release namespace when `secretNamespace` is omitted):

```yaml
# Api-Token (cluster-admin or tenant-scoped token) — omit tenant
apiVersion: v1
kind: Secret
metadata:
  name: team-a-vast-auth
  namespace: app-team
stringData:
  endpoint: vms.example.com
  token: <API token>
```

```yaml
# Username/password tenant-admin — set tenant (driver sends X-Tenant-Name)
apiVersion: v1
kind: Secret
metadata:
  name: team-a-vast-auth
  namespace: app-team
stringData:
  endpoint: vms.example.com
  username: <tenant-admin user>
  password: <password>
  tenant: team-a
```

```yaml
# Username/password cluster-admin — omit tenant
apiVersion: v1
kind: Secret
metadata:
  name: cluster-vast-auth
  namespace: app-team
stringData:
  endpoint: vms.example.com
  username: <cluster-admin user>
  password: <password>
```

**`tenant:` rule**

| Identity | Auth | `tenant:` |
|----------|------|-----------|
| Tenant-admin | username/password | **set** |
| Cluster-admin | username/password or Api-Token | **omit** |
| Any identity | Api-Token | **omit** |

Api-Token + `tenant:` can make VMS return HTTP 400. Cluster-admin user/pass + `tenant:` fails VMS login (driver sends `X-Tenant-Name` on `/token/`).

Bucket placement still comes from BucketClass `view_policy` (that VMS policy’s `tenant_id`), not from Secret `tenant:`.

### BucketClass parameters

In Helm `bucketClasses`, set `secretName` and optionally `secretNamespace`
(defaults to the release namespace). Choose **either** `vipPool` (VMS picks a
random VIP IP once at bucket create) **or** `vipPoolFQDN` (bare FQDN in the
S3 endpoint; client DNS). COSI does not support NFS-style random FQDN prefixes
(VAST S3 would treat the left hostname label as a virtual-hosted bucket name).

`scheme` defaults to `https` (`bucketClassDefaults.scheme` and the driver).
That value is embedded in every BucketAccess credentials Secret endpoint.
To use cleartext S3 (lab / VIP pool without TLS), set `scheme: http` on the
BucketClass or in `bucketClassDefaults`; the driver emits a WARNING when
`http` is chosen.

**Upgrade note:** Helm re-applies managed `bucketClasses` on upgrade. Classes
that omitted `scheme` and relied on the old chart default (`http`) flip to
`https`. Already-issued BucketAccess Secrets are unchanged; new claims after
upgrade use `https://…:443`. If the VIP pool has no S3 TLS, pin
`bucketClassDefaults.scheme: http` (or per-class `scheme: http`) in values
before upgrading.

```yaml
bucketClasses:
  team-a-buckets:
    storagePath: /cosi/team-a
    viewPolicy: s3-policy-team-a
    secretName: team-a-vast-auth
    secretNamespace: app-team
    vipPoolFQDN: s3-team-a.example.com
    # scheme defaults to https; omit unless you need cleartext:
    # scheme: http
```

The rendered BucketClass includes:

```yaml
parameters:
  vastdata.com/secret-name: team-a-vast-auth
  vastdata.com/secret-namespace: app-team
```

> **NOTE:** BucketClass parameters are immutable. Adding `secretName` to an existing
> BucketClass requires recreating the BucketClass and any buckets provisioned from it.

### Legacy single-tenant installs

Set the chart-level `secretName` value to mount global credentials at `/opt/vms-auth`.
BucketClasses without per-class `secretName` continue to use that fallback for create.
Delete, grant, and revoke on buckets that never stored secret refs on the Bucket CR
also fall back to `/opt/vms-auth`, so upgrading the driver does not break lifecycle
of pre-multitenancy buckets when the chart secret is still mounted.
For multitenant clusters, leave chart `secretName` empty and configure secrets per
BucketClass instead.
