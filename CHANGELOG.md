# CHANGELOG

## Version 2.7.5
* NFS: Fixed node transport metrics (`csi_node_nfs_xprt_*`) (OCTO-2150):
  * Metrics were no longer collected after the plugin rename.
  * Mounts by DNS name or with `remoteports` are now matched to their transports using the kernel-resolved server address.
  * Per-destination gauges now combine all transports to a server (for example with `nconnect`) instead of showing only the last one.

## Version 2.7.4
* COSI: after a successful `DriverDeleteBucket`, the driver asks extensions-manager to strip stock `bucket-protection` / `bucketaccess-bucket-protection` on the Terminating Bucket (`ClearCOSIBucketFinalizer`). Fixes Buckets stuck when objectstorage-sidecar hits a resourceVersion conflict then claim-not-found and never clears the finalizer. Clear failure fails the delete RPC so the sidecar retries; live Buckets are not stripped (VCSI-738)
* Helm: `sslCert` / `sslCertsSecretName` with `verifySsl: false` no longer fails install; chart CA is not mounted or created (same ignore rule as credentials/SC `ssl_cert` from VCSI-724) (VCSI-730)
* COSI: extensions-manager pokes stock objectstorage-sidecar when a `BucketAccess`, `Bucket`, or `BucketClaim` stays Terminating with its stock `*-protection` finalizer under bulk teardown (`cosi.vastdata.com/delete-reconcile-poke` on the stuck object — prefer `Bucket` when that hop is wedged; never strips the finalizer). Complements post-delete `ClearCOSIBucketFinalizer` (VCSI-738) for cases where the sidecar never calls delete. Also strips orphan `bucketaccess-bucket-protection` from live Buckets when no `BucketAccess` still binds through the claim (bulk BA delete / revoke-heal leftover) (VCSI-699)
* COSI: extensions-manager GCs orphan credentials Secrets left after BucketAccess delete when stock objectstorage-sidecar swallows a Secret Delete error but still removes the BA finalizer (no ownerRef on the Secret). Also drops leftover `*-flat` siblings for that credentials name (VCSI-720)
* NFS: NodePublishVolume mounts ReadOnlyMany / SingleNodeReaderOnly with `ro` even when the pod omits `volumeMount.readOnly` (VCSI-718)
* **Breaking (security):** CSI inline ephemeral volumes may still create new volumes from Pod `volumeAttributes`, but attach-to-existing is blocked — `bucket_name`, `schema`, and `export_path` on inline EV are rejected (use a StorageClass + PVC or generic ephemeral). Inline EV also requires `nodePublishSecretRef` (chart-global VMS credentials are not used). Both rules are on by default via Helm `inlineEphemeralStrictTrust`; set `false` only for legacy (VCSI-688)
* Images: rebuild CSI and operator bases so `ca-certificates` pulls the RH fix for CVE-2026-114406 (distrusted eMudhra / emSign ECC roots). Driver/operator images that fall back to the system trust store for VMS TLS no longer accept certs chained to those roots; scanners stop flagging the old package (VCSI-716)
* **Breaking:** VMS TLS verification defaults on for the Python driver (`verifySsl` / `X_CSI_ENABLE_VMS_SSL_VERIFICATION`) and extensions-controller (`--ssl-verify`). Helm `verifySsl` defaults to true for `vastcsi`, `vastblock`, `vastcosi`, `vastcsi-gke`, `VastCSIDriver`, and `VastExtensionsManager`; charts that ship extensions also pass `--ssl-verify` and mount the VMS CA bundle (CA-only on extensions-controller containers; plugin containers still mount `/opt/vms-auth` when `secretName` is set). Self-signed VMS needs a CA (`sslCert` / `sslCertsSecretName` / credentials `ssl_cert`) or `verifySsl: false`. With verify on and no custom CA, the driver uses the chart-mounted bundle if present, otherwise the system trust store — untrusted/self-signed VMS then fails at **runtime TLS** (not `helm install`). StorageClass `ssl_cert` is loaded via `SSLContext` `cadata` (no disk write); with verification disabled, credentials/SC `ssl_cert` is ignored and a WARNING is logged (`verifySsl` is pure on/off). Credentials `endpoint` must be `host[:port]` with no path separators or parent references (`/`, `\\`; schemes/paths rejected). Disabled verification alone does not log a WARNING (customer chose verify off); Python still suppresses per-request `InsecureRequestWarning` (VCSI-673, VCSI-691, VCSI-693, VCSI-724)
* COSI: tighten `sourceBucket` clone authorization (**breaking** for clones without opt-in) — BucketClass must set `allow_clones=true` (Helm `allowClones`, default false); webhook requires the source Bucket's BucketClaim in the same namespace (or `cosi.vastdata.com/shareClonesWith` naming the requester); driver rejects sources whose view path is not the driver path for the class `root_export` or whose `bucket_owner` is outside the class owner context; records a Bucket Event with source bucket and requesting namespace (VCSI-689)
* COSI: default bucket endpoint `scheme` is `https` (driver + chart); set `scheme: http` to opt back to cleartext — driver logs a WARNING; reject values other than `http`/`https`. On Helm upgrade, BucketClasses that omitted `scheme` (relied on chart default) are re-rendered with `https`; existing bucket credentials stay unchanged, but new claims need VIP TLS on 443 or an explicit `scheme: http` (VCSI-692)
* COSI: redact S3 credentials in `DriverGrantBucketAccess` RPC response logs (secret keys were previously written at INFO). After upgrade, rotate issued S3 keys by deleting and recreating BucketAccess resources — historical plugin logs may still contain keys (VCSI-690)
* NFS/Block: NodeUnpublishVolume decides umount from the mount table (not path `stat`). Soft EIO/ESTALE/ENOTCONN/EHOSTDOWN/ENODEV/ETIMEDOUT and a hung stat no longer skip cleanup; with `forceLazyUmountOnTimeout`, umount falls back to lazy on timeout or any umount failure (e.g. EBUSY). A corrupted or timed-out stat lazy-unmounts and skips further stats (`exists`/`rmdir`). Only ENOENT skips publish-dir removal. Bounded `os.stat` (`probe_path`) and NodeGetVolumeStats `statvfs` use `mountUmountTimeout` / `X_CSI_MOUNT_UMOUNT_TIMEOUT` (default 90s) (VCSI-701)
* NFS: with `node.nfsServices.tlshd` ConfigMap/Secret overrides, refuse to start sidecar `tlshd` when a host `tlshd` process is already running (kernel handshake is node-global; host would ignore the mounted truststore). Stop/disable host `tlshd` on the node before enabling overrides (VCSI-678)
* Image: pin upstream `ktls-utils` **1.5.0** `tlshd` in the CSI image for NFS mTLS with CSI keyring client certs (CS10 `1.2.1-3.el10` and upstream `1.4.0` are unsuitable for that path). With `node.nfsServices.tlshd` overrides, stop host `tlshd` on CSI nodes; leaving both running makes the sidecar refuse to start (VCSI-678)
* COSI: extensions-manager heals BucketClaims left as `bucketReady=true` with empty `bucketName` (stock controller/sidecar race under parallel create) by filling `status.bucketName` from the bound Bucket and restoring the claim protection finalizer when missing (VCSI-694)
* COSI: managed bucket-owner UID via BucketClass `user_uid_min` + `user_uid_count` (Helm `userUidPool`; chart default `[50000, 1050000)`). Clear both to omit uid (VAST ≥ 5.4; fails hard below that). Pool path retries on UID collision without reusing a tried uid (VCSI-699)

## Version 2.7.3
* NFS: a `mount`/`umount` that runs past `mountUmountTimeout` is killed with its process group. The timeout used to abandon the child, so a wedged `mount.nfs` stayed in the kernel and the next attempt started another beside it; those two deadlocked on `nfs_clid_init_mutex` and kubelet retries piled up until the node plugin was OOM-killed (VCSI-706)
* Plugin containers set `GLIBC_TUNABLES=glibc.malloc.arena_max=1:glibc.malloc.tcache_count=0:glibc.malloc.tcache_max=0`. glibc's per-thread cache kept freed blocks out of the shared heap, so controller RssAnon climbed across create/delete waves after the plugin had already freed them. Sharing one heap and disabling that cache is the best setting measured; a second arena was worse (VCSI-702)
* Drop the `real-easypy` dependency. Its helpers are replaced by small modules in `vast_csi/common/` (`bunch`, `units`, `semver`, `timing`, `caching`, `iterables`, `resilience`, `exceptions`), with `tenacity` for retries. This also removes easypy's uninitialized class-level logging MagicMock, which kept every log call forever (VCSI-702)

## Version 2.7.1
* Operator: kube-rbac-proxy sidecar moved from `docker.io/kubebuilder/kube-rbac-proxy` to `quay.io/brancz/kube-rbac-proxy` (digest-pinned). Air-gap must mirror the new image.
* VMS HTTPS: pin a single `SSLContext` on the requests session so TLS connections are reused instead of rebuilt per request
* VastExtensions gRPC requires TLS on TCP and unix. Charts generate a self-signed serving cert and reuse it on upgrade.
* Extensions manager image ships the `vcsi` CLI at `/usr/local/bin/vcsi`.
* NFS: `deletionMountOptions` (default empty) for DeleteVolume local-mount cleanup.
* NFS: local DeleteVolume get-or-creates the parent view and mounts the parent directory by path (no temporary NFSv3 alias).

## Version 2.7.0
* NFS/Block: truncate VMS snapshot names via `truncateSnapshotName` (default 128) so OpenShift long project/snapshot names do not exceed the VMS 128-char limit (VCSI-553)
* COSI: bump objectstorage-sidecar to `registry.k8s.io/sig-storage/objectstorage-sidecar:v0.2.2` so BucketAccess grant runs on Update as well as Add (fixes intermittent missing credentials Secret; VCSI-520). Sidecar container runs as root so it can dial the plugin unix socket (image defaults to non-root). Follow-ups not in this release: non-root sidecar via shared socket perms/`fsGroup` (for Restricted PSS); air-gap must mirror `registry.k8s.io/sig-storage/objectstorage-sidecar:v0.2.2`.
* NFS `xprtsec` (TLS/mTLS): for NFSv3, set `mountproto=tcp` in StorageClass `mountOptions`; omit `mountproto` for NFSv4 (VCSI-602)
* Docs: VMS Secret `tenant:` is for tenant-admin username/password only — omit for cluster-admin (user/pass or Api-Token) and omit with any Api-Token (Api-Token + `tenant:` can make VMS return HTTP 400; VCSI-633)
* Block: treat missing nvme_core multipath sysfs as enabled when iopolicy is present (RHEL 10); keep fail-closed when both are absent (VCSI-634)
* COSI: dropped `truncateVolumeName`; reject bucket names longer than 63 characters instead of truncating (VCSI-533, VCSI-532)
* COSI: optional BucketClass `lifecycleRules` (Helm values list) creates VMS S3 lifecycle rules on bucket create and deletes them on bucket delete (VCSI-327)
* COSI: optional BucketClass parameter `max_size` (Helm `maxSize`) creates a VAST path quota with `hard_limit` on the bucket view path (VCSI-261). The quota applies to all protocols on that view (S3, NFS, SMB), not S3 object count alone. Changing `max_size` on a BucketClass does not resize buckets already provisioned from it.
* COSI: optional per-bucket quota via BucketClaim annotation `cosi.vastdata.com/maxSize` (VCSI-499). Claim annotation overrides BucketClass `max_size`; merged by the permanent bucket-params webhook into `Bucket.spec.parameters`.
* **Breaking:** extensions-controller container entrypoints renamed: `pvc-label-webhook` → `webhook`; replication sidecar now invokes `replication` and `server` subcommands. Helm charts are updated; custom manifests pinning the old args must be updated on upgrade (VCSI-447)
* COSI: writable bucket clones via BucketClaim annotation `cosi.vastdata.com/sourceBucket` (optional `cosi.vastdata.com/blockingClones`). Permanent extensions-manager bucket-params webhook merges full annotation keys into `Bucket.spec.parameters`; CreateBucket validates. Backed by VAST snapshot and Global Snapshot Stream (VCSI-325)
* Added COSI credentials flattener (`cosi` extensions-controller namespace), permanent with the COSI chart. Annotated `BucketAccess` resources get sibling `*-flat` Secret and ConfigMap with Rook-style `AWS_*` and `BUCKET_*` env keys. Runs as the `extensions-manager` sidecar in the COSI provisioner pod via the extensions-controller image (`{csi-tag}-extensions`) (VCSI-447)
* COSI: per-BucketClass VMS credentials via `vastdata.com/secret-name` / `vastdata.com/secret-namespace` on BucketClass (VCSI-310)
* COSI: secret lookup via extensions-controller `ResolveSecret` gRPC (MR 535) instead of in-driver Kubernetes API access
* COSI: `ResolveCOSIBucketAuth` gRPC resolves per-BucketClass VMS credentials from persisted `Bucket.spec.parameters` for delete, grant, and revoke when the sidecar sends no secret params; buckets without secret refs fall back to chart-mounted `/opt/vms-auth` (VCSI-310)
* COSI: `vipPoolFQDN` and `vipPoolFQDNRandomPrefix` BucketClass parameters for DNS-based bucket endpoints (VCSI-310)
* COSI: optional global `secretName` Helm value for legacy single-tenant installs (create and lifecycle fallback when Bucket has no secret refs)
* COSI: BucketAccessClass `credentialsSecretName` / `credentialsSecretNamespace` installs externally managed S3 keys from a Kubernetes input Secret on the bucket VAST local user (VCSI-326). Requires VAST ≥ 5.4. To rotate keys, update the input Secret and delete/recreate the BucketAccess
* COSI: optional existing VMS/AD user as S3 bucket owner via BucketClass parameters `bucket_owner` / `bucket_owner_context` (Helm `bucketOwner` / `bucketOwnerContext`); grant/revoke target the owner user; bucket delete skips removal of external owners (VCSI-328)
* NFS: inline CSI volumes with `volumeAttributes.bucket_name` mount an existing S3 bucket view over NFS (VCSI-146).
* NFS: `csi-nfs-services` sidecar can mount a ConfigMap for `tlshd.conf` and a Secret for TLS truststore/client PEM files (`node.nfsServices.tlshd`), enabling NFS mTLS with per-tenant CA without host `tlshd` configuration. With those overrides, sidecar `tlshd` uses the mounted conf/certs and client certs load into the `vastcsi` keyring only (matching `keyrings=vastcsi`); host/non-override setups still prefer kernel `.nfs`. Host `tlshd` must not be running when overrides are set (see 2.7.4)

## Version 2.6.8
* Alias of 2.6.6-hf3 to align GitHub tags, Helm charts, and Docker Hub images with the OpenShift Operator Hub version 2.6.8. No functional changes.

## Version 2.6.6-hf3
* Refreshed CSI base and CI container images and updated Python 3.12 packaging to remediate Trivy HIGH severity findings in the main CSI image
* Bumped extensions-controller Go module dependencies (including gRPC and golang.org/x/*) to patched versions

## Version 2.6.6-hf2
* CSI inline ephemeral volume (EV) credentials are now stored on a tmpfs overlay. New publishes always use tmpfs and JSON metadata; set `credSerializationSecret` to encrypt with AES-GCM
* Added `fallbackToDeser` (`X_CSI_FALLBACK_TO_DESER`) to unpublish EV volumes that still use the old on-disk pickle serializer. Defaults to `false`; set `true` only while old-format EVs remain mounted, then set `false` again after they unpublish

## Version 2.6.6-hf1
* Fixed block node startup crash on minimal OSes (e.g. Talos Linux) when `nvme-tcp` is preloaded but `modprobe` is unavailable. The driver now checks sysfs before attempting host `modprobe`, and resolves host `nvme`/`cryptsetup` via direct `chroot` without requiring host `/usr/bin/env` (VCSI-599)
* Added `hostBinarySearchDirs` (`X_CSI_BLOCK_HOST_BINARY_SEARCH_DIRS`) configuration option to customize host directories searched for block tools (`nvme`, `cryptsetup`, `e2fsck`, etc.)
* Snapshot `size_bytes` is now populated from the source volume size (block) or quota hard limit (NFS) instead of reporting unspecified, enabling CDI `restoreSize` support

## Version 2.6.6
* Added `ReadOnlyMany` (ROX) access mode support for the block CSI driver
* Changed default node pod `priorityClass` to `system-node-critical` to ensure node workloads are not evicted under resource pressure (VCSI-358)
* Added `ReadWriteOncePod` access mode support (VCSI-464)
* Added `csi_node_nvme_controller_info` Prometheus metric exposing NVMe controller state and metadata (`controller`, `subsysnqn`, `hostnqn`, etc) for block driver node pods. Auto-enabled for the block driver, sourced from nvme-cli and sysfs (VCSI-388)
* Added mTLS support for NFS mounts via a new `mtls_manager` component, enabling mutual TLS credential handling for secure NFS transport
* Added async volume replication support via the extensions operator. Introduces `VolumeReplication` and `VolumeGroupReplication` CRDs, an addons controller, and supporting Helm configuration for both NFS and block drivers
* Fixed an issue causing too many quotas in response (VCSI-380)
* Removed the `volume_id` label from metrics to prevent unbounded cardinality (VCSI-537)
* Fixed stage and unpublish failures when mounts encounter I/O errors. `realpath` is now tolerant of I/O errors while iterating over mounts (VCSI-446)
* `e2fsck` now runs outside the container namespace. Removed the `-f` flag from routine filesystem checks (VCSI-538)
* Added exponential backoff for VTask polling. Block volume map/unmap retries are now keyed by volume ID (VCSI-530)
* Added `forceLazyUmountOnTimeout` (`X_CSI_FORCE_LAZY_UMOUNT_ON_TIMEOUT`) option. When enabled, a timed-out umount operation is retried using `umount -l` (lazy unmount), allowing the filesystem to detach immediately while cleanup is deferred until all file descriptors are closed
* Block: enabled `passthru_err_log_enabled` during NVMe staging to improve error visibility
* Block: concurrent `NodePublishVolume` requests targeting the same mount path are now serialized
* Block: added integrity validation for XFS filesystems during staging
* Block: `ext_resize` now detects and recovers from dirty superblocks (for example, snapshots of live filesystems) before resizing. The `-f` flag has been removed from the standard staging path
* Block: mount operations now use the `-vvv` option to provide more detailed logging
* Block: volumes are now deleted without `force=True` by default. If the API returns "Volume is mapped to hosts", the operation is automatically retried with `force=True`
* Updated `csi-snapshotter` sidecar from v7.0.1 to v8.2.0
* Fixed an issue causing too many quotaS in response (VCSI-380)
* Increased default mount/umount timeout from 30s to 90s (`mountUmountTimeout` / `X_CSI_MOUNT_UMOUNT_TIMEOUT`) to reduce premature lazy unmounts under slow storage. Increased `xfs_db` superblock read timeout from 10s to 30s for XFS integrity checks during block volume staging

## Version 2.6.5
* Additional logging and timeout for mount/unmount operations (VCSI-343)
* Added `EXPAND_VOLUME` node capability and implemented `NodeExpandVolume` as a no-op for NFS filesystem volumes. (VCSI-345)
* Disabled NVMe controller timeout (`ctrl_loss_tmo=-1`) to prevent premature disconnection during temporary network issues. (VCSI-346)
* Added `resolveMountSymlinks` configuration option to enable symlink resolution when querying mount information. When enabled, mount paths containing symlinks (e.g., `/dev/disk/by-uuid/*`) are resolved to their canonical paths before comparison. (VCSI-367)
* Optimized mount info parsing by using `hostPid` and Python standard library instead of `chroot + cat` for reading `/proc/self/mountinfo`. This improves performance and prevents `DeadlineExceeded` timeouts during volume re-attachment operations. (VCSI-367)
* Fixed VMS API caching to prevent concurrent requests for token acquisition and cluster version retrieval, improving performance and reducing API load
* Added `cacheMaxAgeSeconds` configuration option to enable HTTP caching for VMS API requests via Cache-Control headers. When set to a value greater than 0, allows VMS to cache responses, useful for handling burst traffic patterns and reducing VMS load
* Added `disableUsageStats` configuration option to disable sending plugin usage statistics to VAST cluster. When set to true, the CSI driver will not report plugin usage metrics to VMS
* Added Prometheus metrics support for CSI controller with configurable metrics endpoint exposing CSI RPC operation metrics (`csi_plugin_operations_total`, `csi_plugin_operations_seconds`). Includes optional ServiceMonitor CRD support for Prometheus Operator integration (VCSI-342)
* Added Prometheus metrics support for CSI node with configurable metrics endpoint exposing CSI RPC operations, mount/umount operations, NVMe connect operations, and NFS transport statistics. Includes optional ServiceMonitor CRD support for Prometheus Operator integration (VCSI-342)

## Version 2.6.4
* Added `blockHostsAutoPrune` option to automatically remove unused VAST Host entries (NQNs), preventing host sprawl in dynamic Kubernetes environments (VCSI-263)
* Added default performance optimization flags: `--perf-same_cpu_crypt`, `--perf-submit_from_crypt_cpus`, `--perf-no_read_workqueue`, `--perf-no_write_workqueue` for host encryption (VCSI-306)
* Updated default csi plugin container memory limit to 500Mi

## Version 2.6.3
* Added support for host encryption of volumes using LUKS for block CSI driver (VCSI-250). Thanks to Vishal Varma <vishal1.verma@intel.com> (Intel) for the contribution.
* Added support for `blockingClones` option in the StorageClass.
  When enabled, the CSI driver waits for the Global Snapshot Stream (GSS) to fully complete
  before returning from a volume clone operation. (VCSI-255)
* Added qosPolicy parameter for Block. Allow optional qos_policy_id storage class argument (unsupported via helm) (VCSI-267)
* Added tenant-scoped authentication capabilities to the VAST CSI driver, allowing users to authenticate as tenant administrators (VCSI-224)

## Version 2.6.2
* Added support for locating mount paths via symlinks.

## Version 2.6.1
* Added support for token-based authentication as an alternative to username and password (ORION-226852)

## Version 2.6.0
* Block CSI Driver (VCSI-193)

## Version 2.5.2
* Added support for IPv6 addresses when mounting volumes. IPv6 addresses are now automatically wrapped in square brackets.

## Version 2.5.1
* Custom driver name
* Allow optional qos_policy_id storage class argument (unsupported via helm) (VCSI-226)

## Version 2.5.0
* CSI driver operator (VCSI-173)
* Allow using VIPPool DNS name instead of the CSI choosing IPs (VCSI-167)
* Expose existing data via Static PV (VCSI-150)

## Version 2.4.3
* Support for multiple clusters via a single global secret

## Version 2.4.2
* Support for ARM architecture (VCSI-191)
* Bug Fix - do not expect VMS credentials in a non-ephemeral mounting flow (VCSI-196)

## Version 2.4.1
* Support for multiple Vast Clusters via using StorageClass secrets (VCSI-140) 
* Set a timeout on requests to VMS, to prevent worker threads hanging (VCSI-183)
* Improve mounting performance by support the use of VIPPool DNS, skipping an API call to the VMS (VCSI-167)
* Bug fix - allow using "tenant-less" VIP pools when running in client-based tenancy (VCSI-188)

## Version 2.4.0
* added Container Object Storage Interface (COSI) support (VCSI-159)
* added formal support for multitenancy via StorageClasses (VCSI-147)
* added support for mounting using fixed-ips instead of VIP pool (VCSI-170)
* added support for host mount options propagation via /etc/nfsmount.conf.d (VCSI-169)
* changed Controller pod to use 'Deployment' instead of 'Statefulset' (VCSI-166)

## Version 2.3.1
* added volume stats metrics on Node (VCSI-125)

## Version 2.3.0
* added CLONE_VOLUME support (VCSI-83)
* clone volumes from snapshots in READ_WRITE mode (VCSI-103)

## Version 2.2.6
* added `sslCertsSecretName` parameter, which points to a user-defined secret for the CSI driver to utilize for custom CA bundles. (VCSI-120)
* removed kubernetes version check (VCSI-130)
* advanced resources usage and pod allocation for csi node/controller (VCSI-131)
* when using Trash API for deletions, disallow removal of volume if it has snapshots, as a workaround for a Vast Storage temporary limitation (VCI-128)

## Version 2.2.5
* added adjustable timeout and number of workers (VCSI-100)
* added k8s error events and more informative error logging (VCSI-97)
* added multitenancy awareness (VCSI-114)
* removed password and username fields from values.yaml. Created new required field `secretName` (VCSI-115)
* added QoS policy support (VCSI-113)
* Misc
    * added `CHANGELOG.mg` (VCSI-95)

## Version 2.2.1 (05/16/23)
* added NFS4 support (inferred from mount options) (VCSI-78)
* created `create_views.py` script which creates missing views for PVCs provisioned by version 2.1 of CSI driver. (VCSI-86)
* Misc
    * updated helm release action version (VCSI-78)
    * renamed env variable `X_CSI_DISABLE_VMS_SSL_VERIFICATION` -> `X_CSI_ENABLE_VMS_SSL_VERIFICATION` (VCSI-81)
    * "volume_name", "view_policy" and "protocol" included in volume context for using on Node side (if needed) (VCSI-87)
 
## Version 2.2.0 (03/09/23)
* docker based csi template generator is replaces with helm chart. (VCSI-39)
* implemented view per volume feature (VCSI-38)
* added ssl certificates support. (VCSI-42)
* added `deletion_vip_pool` and `deletion_view_policy` parameters specifically for the purpose of performing a volume cleanse.
* Misc
    * added unit tests (VCSI-38)
    * exceptions were moved to `exception.py` (VCSI-38)
    * added intermediate base csi image. (VCSI-50)

## Version 2.1.2 (01/28/23)
* added NFS4 support (VCSI-68)
    
## Version 2.1.1 (12/29/22)
* trim the names to 64 characters (VCSI-68)
* Fix quota create volume when quota exists (VCSI-66)

## Version 2.1.0 (12/29/22)
* added `CREATE_DELETE_SNAPSHOT` and `LIST_SNAPSHOTS` Controller capabilities support (VCSI-15)
* added Ephemeral volumes support (VCSI-37)
* added `mount options` support (VCSI-56)
* added multiple StorageClass support. (VCSI-65)
* Misc
    * updated sidecar containers tags (VCSI-15)
    * all methods and classes related to communication with VMS moved to `vms_session.py` (VCSI-15)
    * all methods related to provisioning new volume/snapshot moved to `volume_builder.py` (VCSI-15)
    * Config class moved to `configuration.py` (VCSI-15)
    * created `migrate-pv.py` script to enhance PVCs provisioned by version 2.0 of the driver by adding necessary volume attributes (VCSI-44)
