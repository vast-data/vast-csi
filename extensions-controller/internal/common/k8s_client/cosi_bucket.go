package k8s_client

import (
	"context"
	"errors"
	"fmt"

	"k8s.io/apimachinery/pkg/types"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// cosiBucketIDIndex is the controller-runtime field index for Bucket.status.bucketID.
const cosiBucketIDIndex = "status.bucketID"

// COSIBucketClaimUIDIndex is the field index for Bucket.spec.bucketClaim.uid.
const COSIBucketClaimUIDIndex = "spec.bucketClaim.uid"

// COSIBucketClaimNamespacedNameIndex is the field index for
// Bucket.spec.bucketClaim as "<namespace>/<name>" (BA-on-Bucket finalizer GC
// when the claim is already gone).
const COSIBucketClaimNamespacedNameIndex = "spec.bucketClaim.namespacedName"

// COSICredentialsSecretNameIndex is the field index for
// BucketAccess.spec.credentialsSecretName (shared by flattener + credentials GC).
const COSICredentialsSecretNameIndex = "spec.credentialsSecretName"

// COSIBucketAccessClaimNameIndex is the field index for
// BucketAccess.spec.bucketClaimName (BA secret-resync + BA-on-Bucket finalizer GC).
const COSIBucketAccessClaimNameIndex = "spec.bucketClaimName"

// COSIBucketClaimNamespacedName builds the Bucket claim-ref index key.
func COSIBucketClaimNamespacedName(namespace, name string) string {
	return namespace + "/" + name
}

var (
	// ErrCOSIBucketNotFound means no Bucket matched the lookup.
	ErrCOSIBucketNotFound = errors.New("cosi bucket not found")
	// ErrCOSIBucketAmbiguous means more than one Bucket matched the lookup.
	ErrCOSIBucketAmbiguous = errors.New("multiple cosi buckets match")
)

// RegisterCOSIIndexes registers all Bucket / BucketAccess field indexes needed
// by the cosi namespace. Call only when objectstorage.k8s.io CRDs are present.
func RegisterCOSIIndexes(ctx context.Context, indexer client.FieldIndexer) error {
	if err := RegisterCOSIBucketIDIndex(ctx, indexer); err != nil {
		return err
	}
	if err := RegisterCOSIBucketClaimUIDIndex(ctx, indexer); err != nil {
		return err
	}
	if err := RegisterCOSIBucketClaimNamespacedNameIndex(ctx, indexer); err != nil {
		return err
	}
	if err := RegisterCOSICredentialsSecretNameIndex(ctx, indexer); err != nil {
		return err
	}
	return RegisterCOSIBucketAccessClaimNameIndex(ctx, indexer)
}

// RegisterCOSIBucketClaimNamespacedNameIndex indexes Bucket.spec.bucketClaim as ns/name.
func RegisterCOSIBucketClaimNamespacedNameIndex(ctx context.Context, indexer client.FieldIndexer) error {
	return indexer.IndexField(ctx, &objectstoragev1alpha1.Bucket{}, COSIBucketClaimNamespacedNameIndex,
		func(obj client.Object) []string {
			ref := obj.(*objectstoragev1alpha1.Bucket).Spec.BucketClaim
			if ref == nil || ref.Name == "" || ref.Namespace == "" {
				return nil
			}
			return []string{COSIBucketClaimNamespacedName(ref.Namespace, ref.Name)}
		},
	)
}

// RegisterCOSIBucketAccessClaimNameIndex indexes BucketAccess.spec.bucketClaimName.
func RegisterCOSIBucketAccessClaimNameIndex(ctx context.Context, indexer client.FieldIndexer) error {
	return indexer.IndexField(ctx, &objectstoragev1alpha1.BucketAccess{}, COSIBucketAccessClaimNameIndex,
		func(obj client.Object) []string {
			name := obj.(*objectstoragev1alpha1.BucketAccess).Spec.BucketClaimName
			if name == "" {
				return nil
			}
			return []string{name}
		},
	)
}

// RegisterCOSICredentialsSecretNameIndex indexes BucketAccess.spec.credentialsSecretName.
func RegisterCOSICredentialsSecretNameIndex(ctx context.Context, indexer client.FieldIndexer) error {
	return indexer.IndexField(ctx, &objectstoragev1alpha1.BucketAccess{}, COSICredentialsSecretNameIndex,
		func(obj client.Object) []string {
			name := obj.(*objectstoragev1alpha1.BucketAccess).Spec.CredentialsSecretName
			if name == "" {
				return nil
			}
			return []string{name}
		},
	)
}

// RegisterCOSIBucketIDIndex indexes Bucket.status.bucketID for O(1) lookup via MatchingFields.
func RegisterCOSIBucketIDIndex(ctx context.Context, indexer client.FieldIndexer) error {
	return indexer.IndexField(ctx, &objectstoragev1alpha1.Bucket{}, cosiBucketIDIndex,
		func(obj client.Object) []string {
			id := obj.(*objectstoragev1alpha1.Bucket).Status.BucketID
			if id == "" {
				return nil
			}
			return []string{id}
		},
	)
}

// RegisterCOSIBucketClaimUIDIndex indexes Bucket.spec.bucketClaim.uid for O(1) claim→Bucket lookup.
func RegisterCOSIBucketClaimUIDIndex(ctx context.Context, indexer client.FieldIndexer) error {
	return indexer.IndexField(ctx, &objectstoragev1alpha1.Bucket{}, COSIBucketClaimUIDIndex,
		func(obj client.Object) []string {
			ref := obj.(*objectstoragev1alpha1.Bucket).Spec.BucketClaim
			if ref == nil || ref.UID == "" {
				return nil
			}
			return []string{string(ref.UID)}
		},
	)
}

// uniqueCOSIBucket returns the sole Bucket in items, or a typed not-found/ambiguous error.
func uniqueCOSIBucket(items []objectstoragev1alpha1.Bucket, detail string) (*objectstoragev1alpha1.Bucket, error) {
	switch len(items) {
	case 0:
		return nil, fmt.Errorf("%w: %s", ErrCOSIBucketNotFound, detail)
	case 1:
		return &items[0], nil
	default:
		return nil, fmt.Errorf("%w: %s", ErrCOSIBucketAmbiguous, detail)
	}
}

// FindCOSIBucketByID returns the Bucket whose status.bucketID matches bucketID.
// Requires RegisterCOSIBucketIDIndex (or RegisterCOSIIndexes).
func (k *K8sClient) FindCOSIBucketByID(ctx context.Context, bucketID string) (*objectstoragev1alpha1.Bucket, error) {
	list := &objectstoragev1alpha1.BucketList{}
	if err := k.client.List(ctx, list, client.MatchingFields{cosiBucketIDIndex: bucketID}); err != nil {
		return nil, fmt.Errorf("list COSI Buckets by bucketID: %w", err)
	}
	return uniqueCOSIBucket(list.Items, fmt.Sprintf("bucketID %q", bucketID))
}

// FindCOSIBucketForClaim returns the unique Bucket bound to claim via
// spec.bucketClaim (name, namespace, UID). Requires RegisterCOSIBucketClaimUIDIndex
// (or RegisterCOSIIndexes). Matching ignores Bucket.status.bucketReady.
func (k *K8sClient) FindCOSIBucketForClaim(ctx context.Context, claim *objectstoragev1alpha1.BucketClaim) (*objectstoragev1alpha1.Bucket, error) {
	if claim == nil || claim.UID == "" {
		return nil, fmt.Errorf("claim UID is empty")
	}
	list := &objectstoragev1alpha1.BucketList{}
	if err := k.client.List(ctx, list, client.MatchingFields{COSIBucketClaimUIDIndex: string(claim.UID)}); err != nil {
		return nil, fmt.Errorf("list COSI Buckets by claim UID: %w", err)
	}
	var matches []objectstoragev1alpha1.Bucket
	for i := range list.Items {
		ref := list.Items[i].Spec.BucketClaim
		if ref == nil {
			continue
		}
		if ref.UID == claim.UID &&
			ref.Name == claim.Name &&
			ref.Namespace == claim.Namespace {
			matches = append(matches, list.Items[i])
		}
	}
	return uniqueCOSIBucket(matches, fmt.Sprintf("claim %s/%s uid=%s",
		claim.Namespace, claim.Name, claim.UID))
}

// ClaimKeyFromBucket returns namespaced name for a Bucket's claim ref, or empty if unset.
func ClaimKeyFromBucket(bucket *objectstoragev1alpha1.Bucket) types.NamespacedName {
	if bucket == nil || bucket.Spec.BucketClaim == nil {
		return types.NamespacedName{}
	}
	ref := bucket.Spec.BucketClaim
	return types.NamespacedName{Namespace: ref.Namespace, Name: ref.Name}
}

// GetBucket fetches a cluster-scoped COSI Bucket by name.
func (k *K8sClient) GetBucket(ctx context.Context, name string) (*objectstoragev1alpha1.Bucket, error) {
	bucket := &objectstoragev1alpha1.Bucket{}
	if err := k.GetObject(ctx, name, "", bucket); err != nil {
		return nil, fmt.Errorf("failed to get Bucket %s: %w", name, err)
	}
	return bucket, nil
}

// GetBucketAccess fetches a COSI BucketAccess by name and namespace.
func (k *K8sClient) GetBucketAccess(ctx context.Context, name, namespace string) (*objectstoragev1alpha1.BucketAccess, error) {
	ba := &objectstoragev1alpha1.BucketAccess{}
	if err := k.GetObject(ctx, name, namespace, ba); err != nil {
		return nil, fmt.Errorf("failed to get BucketAccess %s/%s: %w", namespace, name, err)
	}
	return ba, nil
}

// GetBucketClaim fetches a COSI BucketClaim by name and namespace.
func (k *K8sClient) GetBucketClaim(ctx context.Context, name, namespace string) (*objectstoragev1alpha1.BucketClaim, error) {
	claim := &objectstoragev1alpha1.BucketClaim{}
	if err := k.GetObject(ctx, name, namespace, claim); err != nil {
		return nil, fmt.Errorf("failed to get BucketClaim %s/%s: %w", namespace, name, err)
	}
	return claim, nil
}
