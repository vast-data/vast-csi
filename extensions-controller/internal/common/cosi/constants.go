package cosi

const (
	SecretNameParam      = "vastdata.com/secret-name"
	SecretNamespaceParam = "vastdata.com/secret-namespace"

	// AnnotationFlatten enables Rook-style flat credential Secret/ConfigMap creation.
	AnnotationFlatten = "cosi.vastdata.com/flatten-credentials"
	// AnnotationDeleteReconcilePoke is stamped on a Terminating BucketAccess,
	// Bucket, or BucketClaim to force stock objectstorage-sidecar to re-run
	// delete reconcile (Update path). Value is RFC3339Nano UTC of the last poke.
	// Never used to strip finalizers.
	AnnotationDeleteReconcilePoke = "cosi.vastdata.com/delete-reconcile-poke"
	// AnnotationSourceBucket selects writable clone mode (S3 / Bucket CR name).
	AnnotationSourceBucket = "cosi.vastdata.com/sourceBucket"
	// AnnotationShareClonesWith on a source BucketClaim lists namespaces allowed
	// to clone that bucket (comma-separated). Same-namespace clones need no share.
	AnnotationShareClonesWith = "cosi.vastdata.com/shareClonesWith"
	// ParamAllowClones is the BucketClass parameter that opts into cloning
	// (default false / unset). Not a claim annotation — claims cannot override.
	ParamAllowClones = "allow_clones"
	// LabelBucketAccessUID marks Secret/ConfigMap created by the flattener for a BucketAccess.
	LabelBucketAccessUID = "cosi.vastdata.com/bucketaccess-uid"
	// BucketInfoKey is the COSI credentials Secret data key holding BucketInfo JSON.
	BucketInfoKey = "BucketInfo"
	// SecretProtectionFinalizer is the stock objectstorage-sidecar finalizer on
	// credentials Secrets. Must be cleared or Delete stalls in Terminating.
	SecretProtectionFinalizer = "cosi.objectstorage.k8s.io/secret-protection"
	// BucketAccessProtectionFinalizer is the stock objectstorage-sidecar
	// finalizer on BucketAccess. Sidecar removes it after DriverRevokeBucketAccess.
	// Revoke-heal may strip it when Terminating and the credentials Secret is
	// already gone, or when grant status never finished (sidecar Grant-retries
	// instead of Revoke). Delete-reconcile poke never strips it.
	BucketAccessProtectionFinalizer = "cosi.objectstorage.k8s.io/bucketaccess-protection"
	// BucketClaimProtectionFinalizer is the stock objectstorage-controller
	// finalizer on BucketClaims. Stock COSI may skip adding it when a sidecar
	// race marks the claim ready before the controller finishes reconcile.
	BucketClaimProtectionFinalizer = "cosi.objectstorage.k8s.io/bucketclaim-protection"
	// BucketProtectionFinalizer is the stock objectstorage-sidecar finalizer on
	// Buckets. Sidecar removes it after DriverDeleteBucket.
	BucketProtectionFinalizer = "cosi.objectstorage.k8s.io/bucket-protection"
	// BucketAccessOnBucketProtectionFinalizer is the stock sidecar finalizer on
	// Buckets while any BucketAccess referenced them. Sidecar clears it with
	// BucketProtectionFinalizer on Bucket delete; cosi-bucket-ba-finalizer-gc
	// also strips it from live Buckets when no BA still binds the claim.
	BucketAccessOnBucketProtectionFinalizer = "cosi.objectstorage.k8s.io/bucketaccess-bucket-protection"

	// EventReasonBucketCloneAccepted is recorded on the destination Bucket when
	// a sourceBucket clone is authorized by the bucket-params webhook.
	EventReasonBucketCloneAccepted = "BucketCloneAccepted"
)

// BucketStockDeleteFinalizers are stock sidecar finals that can block Bucket
// deletion (both may remain after BucketAccesses are gone).
var BucketStockDeleteFinalizers = []string{
	BucketProtectionFinalizer,
	BucketAccessOnBucketProtectionFinalizer,
}
