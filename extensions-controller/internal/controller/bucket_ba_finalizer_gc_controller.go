package controller

import (
	"context"
	"sync"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const (
	bucketBAFinalizerGCControllerName = "cosi-bucket-ba-finalizer-gc"

	// liveBAListTTL coalesces uncached namespace BA Lists during bulk BA delete
	// while still refreshing within about a second (MEMORY: live confirm required).
	liveBAListTTL = time.Second
)

// BucketBAFinalizerGCReconciler strips orphan stock
// bucketaccess-bucket-protection from Buckets when no BucketAccess still
// binds through the Bucket's claim. Bulk BA delete / revoke-heal often leave
// that finalizer on live Buckets (delete-reconcile poke only runs when
// Terminating). Never strips bucket-protection.
type BucketBAFinalizerGCReconciler struct {
	K8s *k8s_client.K8sClient
	// Reader must be mgr.GetAPIReader() (or equivalent uncached reader in
	// tests). Used for a live BA List immediately before strip.
	Reader client.Reader

	liveBAMu   sync.Mutex
	liveBAByNS map[string]*liveBANamespaceSnap
}

type liveBANamespaceSnap struct {
	claims map[string]struct{}
	at     time.Time
	wait   chan struct{} // non-nil while a List is in flight
	err    error
}

// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=buckets,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=buckets/finalizers,verbs=update
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses,verbs=get;list;watch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketclaims,verbs=get;list;watch

func (r *BucketBAFinalizerGCReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	bucket, err := r.K8s.GetBucket(ctx, req.Name)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if !hasAnyFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer) {
		return ctrl.Result{}, nil
	}

	for _, live := range []bool{false, true} {
		referenced, err := r.bucketReferencedByAccess(ctx, bucket, live)
		if err != nil {
			return ctrl.Result{}, err
		}
		if referenced {
			return ctrl.Result{}, nil
		}
	}

	if err := r.K8s.RemoveFinalizer(ctx, bucket, cosi.BucketAccessOnBucketProtectionFinalizer); err != nil {
		return ctrl.Result{}, err
	}
	log.FromContext(ctx).Info("removed orphan bucketaccess-bucket-protection (no BucketAccess bound through claim)",
		"bucket", bucket.Name)
	return ctrl.Result{}, nil
}

// bucketReferencedByAccess reports whether any BA still binds this Bucket via
// its claim. live=false uses the claim-name index; live=true Lists the
// namespace via Reader (closes informer lag before strip).
func (r *BucketBAFinalizerGCReconciler) bucketReferencedByAccess(
	ctx context.Context, bucket *objectstoragev1alpha1.Bucket, live bool,
) (bool, error) {
	ref := bucket.Spec.BucketClaim
	if ref == nil || ref.Name == "" || ref.Namespace == "" {
		// Cannot prove unreferenced — keep finalizer (conservative).
		return true, nil
	}
	hasBA, err := r.claimHasBucketAccess(ctx, ref, live)
	if err != nil || !hasBA {
		return hasBA, err
	}
	return r.claimStillBindsBucket(ctx, bucket, ref, live)
}

func (r *BucketBAFinalizerGCReconciler) claimHasBucketAccess(
	ctx context.Context, ref *corev1.ObjectReference, live bool,
) (bool, error) {
	if live {
		return r.liveClaimHasBucketAccess(ctx, ref.Namespace, ref.Name)
	}
	var list objectstoragev1alpha1.BucketAccessList
	if err := r.K8s.Client().List(ctx, &list,
		client.InNamespace(ref.Namespace),
		client.MatchingFields{k8s_client.COSIBucketAccessClaimNameIndex: ref.Name},
	); err != nil {
		return false, err
	}
	return len(list.Items) > 0, nil
}

// liveClaimHasBucketAccess coalesces uncached namespace Lists (singleflight + TTL)
// so bulk BA delete does not issue one full-ns List per Bucket.
func (r *BucketBAFinalizerGCReconciler) liveClaimHasBucketAccess(ctx context.Context, ns, claimName string) (bool, error) {
	r.liveBAMu.Lock()
	if r.liveBAByNS == nil {
		r.liveBAByNS = map[string]*liveBANamespaceSnap{}
	}
	snap := r.liveBAByNS[ns]
	if snap != nil && snap.wait == nil && time.Since(snap.at) < liveBAListTTL {
		_, has := snap.claims[claimName]
		r.liveBAMu.Unlock()
		return has, snap.err
	}
	if snap != nil && snap.wait != nil {
		wait := snap.wait
		r.liveBAMu.Unlock()
		select {
		case <-ctx.Done():
			return false, ctx.Err()
		case <-wait:
		}
		r.liveBAMu.Lock()
		snap = r.liveBAByNS[ns]
		var has bool
		var err error
		if snap != nil {
			_, has = snap.claims[claimName]
			err = snap.err
		}
		r.liveBAMu.Unlock()
		return has, err
	}

	snap = &liveBANamespaceSnap{wait: make(chan struct{})}
	r.liveBAByNS[ns] = snap
	r.liveBAMu.Unlock()

	var list objectstoragev1alpha1.BucketAccessList
	err := r.Reader.List(ctx, &list, client.InNamespace(ns))
	claims := map[string]struct{}{}
	if err == nil {
		for i := range list.Items {
			if n := list.Items[i].Spec.BucketClaimName; n != "" {
				claims[n] = struct{}{}
			}
		}
	}

	r.liveBAMu.Lock()
	snap.claims = claims
	snap.err = err
	snap.at = time.Now()
	close(snap.wait)
	snap.wait = nil
	_, has := claims[claimName]
	r.liveBAMu.Unlock()
	return has, err
}

// claimStillBindsBucket: same claim UID or status.bucketName → keep. Claim
// recreate (new UID / other bucketName) must not keep the finalizer on the old
// Bucket. BA present but claim NotFound → keep (conservative). Empty claim UID
// with empty status.bucketName → keep (ready-without-name race).
func (r *BucketBAFinalizerGCReconciler) claimStillBindsBucket(
	ctx context.Context, bucket *objectstoragev1alpha1.Bucket, ref *corev1.ObjectReference, live bool,
) (bool, error) {
	claim := &objectstoragev1alpha1.BucketClaim{}
	key := client.ObjectKey{Namespace: ref.Namespace, Name: ref.Name}
	var err error
	if live {
		err = r.Reader.Get(ctx, key, claim)
	} else {
		claim, err = r.K8s.GetBucketClaim(ctx, ref.Name, ref.Namespace)
	}
	if apierrors.IsNotFound(err) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	if ref.UID == "" && claim.Status.BucketName == "" {
		return true, nil
	}
	return claim.UID == ref.UID || claim.Status.BucketName == bucket.Name, nil
}

func mapBADeleteToBuckets(k8s *k8s_client.K8sClient) handler.MapFunc {
	return func(ctx context.Context, obj client.Object) []reconcile.Request {
		ba, ok := obj.(*objectstoragev1alpha1.BucketAccess)
		if !ok || ba.Spec.BucketClaimName == "" {
			return nil
		}
		claim, err := k8s.GetBucketClaim(ctx, ba.Spec.BucketClaimName, ba.Namespace)
		if err == nil && claim.Status.BucketName != "" {
			return []reconcile.Request{{NamespacedName: types.NamespacedName{Name: claim.Status.BucketName}}}
		}
		// Claim gone or ready-without-name: find Buckets by claim ns/name index.
		var list objectstoragev1alpha1.BucketList
		key := k8s_client.COSIBucketClaimNamespacedName(ba.Namespace, ba.Spec.BucketClaimName)
		if err := k8s.Client().List(ctx, &list, client.MatchingFields{k8s_client.COSIBucketClaimNamespacedNameIndex: key}); err != nil {
			return nil
		}
		reqs := make([]reconcile.Request, 0, len(list.Items))
		for i := range list.Items {
			reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Name: list.Items[i].Name}})
		}
		return reqs
	}
}

func mapClaimDeleteToBucket(k8s *k8s_client.K8sClient) handler.MapFunc {
	return func(ctx context.Context, obj client.Object) []reconcile.Request {
		claim, ok := obj.(*objectstoragev1alpha1.BucketClaim)
		if !ok || claim.UID == "" {
			return nil
		}
		if claim.Status.BucketName != "" {
			return []reconcile.Request{{NamespacedName: types.NamespacedName{Name: claim.Status.BucketName}}}
		}
		bucket, err := k8s.FindCOSIBucketForClaim(ctx, claim)
		if err != nil {
			return nil
		}
		return []reconcile.Request{{NamespacedName: types.NamespacedName{Name: bucket.Name}}}
	}
}

func deleteOnly() predicate.Predicate {
	return predicate.Funcs{
		CreateFunc:  func(event.CreateEvent) bool { return false },
		UpdateFunc:  func(event.UpdateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return true },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// SetupBucketBAFinalizerGCController registers orphan BA-on-Bucket finalizer GC.
// Requires COSIBucketAccessClaimNameIndex + COSIBucketClaimNamespacedNameIndex
// (RegisterCOSIIndexes).
func SetupBucketBAFinalizerGCController(mgr ctrl.Manager, k8s *k8s_client.K8sClient) error {
	r := &BucketBAFinalizerGCReconciler{
		K8s:    k8s,
		Reader: mgr.GetAPIReader(),
	}

	return ctrl.NewControllerManagedBy(mgr).
		For(&objectstoragev1alpha1.Bucket{}, builder.WithPredicates(predicate.NewPredicateFuncs(func(obj client.Object) bool {
			return hasAnyFinalizer(obj, cosi.BucketAccessOnBucketProtectionFinalizer)
		}))).
		Watches(&objectstoragev1alpha1.BucketAccess{}, handler.EnqueueRequestsFromMapFunc(mapBADeleteToBuckets(k8s)),
			builder.WithPredicates(deleteOnly())).
		Watches(&objectstoragev1alpha1.BucketClaim{}, handler.EnqueueRequestsFromMapFunc(mapClaimDeleteToBucket(k8s)),
			builder.WithPredicates(deleteOnly())).
		Named(bucketBAFinalizerGCControllerName).
		Complete(r)
}
