package controller

import (
	"context"
	"errors"
	"fmt"
	"time"

	"go.uber.org/zap"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/client-go/util/retry"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const (
	bucketClaimStatusHealControllerName = "cosi-bucketclaim-status-heal"
	bucketDeleteHealControllerName      = "cosi-bucket-delete-heal"

	eventReasonClaimStatusHealed         = "BucketClaimStatusHealed"
	eventReasonClaimHealAmbiguous        = "BucketClaimHealAmbiguous"
	eventReasonBCDeleteReconcilePoke     = "BucketClaimDeleteReconcilePoke"
	eventReasonBucketDeleteReconcilePoke = "BucketDeleteReconcilePoke"
)

// BucketClaimStatusHealReconciler heals two stock COSI races on BucketClaim:
//   - ready-without-name (and missing protection finalizer) under parallel create
//   - Terminating stuck with bucketclaim-protection (see pokeTerminatingClaim;
//     Bucket poke owned by BucketDeleteHealReconciler)
//
// Fill-only on the create path: never clears bucketReady, never overwrites a
// non-empty bucketName, never invents a name without exactly one matching Bucket.
type BucketClaimStatusHealReconciler struct {
	K8s    *k8s_client.K8sClient
	Events *events.EventReporter
	// Now defaults to time.Now; tests inject a fixed clock for delete heal.
	Now func() time.Time
}

// BucketDeleteHealReconciler pokes Terminating Buckets that still hold stock
// sidecar finalizers so a missed Bucket watch event cannot wedge delete forever.
type BucketDeleteHealReconciler struct {
	K8s    *k8s_client.K8sClient
	Events *events.EventReporter
	Now    func() time.Time
}

// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketclaims,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketclaims/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=buckets,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch

func (r *BucketClaimStatusHealReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	claim, err := r.K8s.GetBucketClaim(ctx, req.Name, req.Namespace)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if !claim.GetDeletionTimestamp().IsZero() {
		return r.pokeTerminatingClaim(ctx, claim)
	}
	if !claim.Status.BucketReady {
		return ctrl.Result{}, nil
	}

	needName := claim.Status.BucketName == ""
	needFinalizer := !controllerutil.ContainsFinalizer(claim, cosi.BucketClaimProtectionFinalizer)
	if !needName && !needFinalizer {
		return ctrl.Result{}, nil
	}

	var healedName string
	if needName {
		bucket, err := r.K8s.FindCOSIBucketForClaim(ctx, claim)
		if err != nil {
			if errors.Is(err, k8s_client.ErrCOSIBucketNotFound) {
				logger.V(1).Info("claim ready without bucketName; waiting for Bucket watch",
					"claim", req.NamespacedName)
				return ctrl.Result{}, nil
			}
			if errors.Is(err, k8s_client.ErrCOSIBucketAmbiguous) {
				r.Events.For(ctx, claim).Warning(eventReasonClaimHealAmbiguous, err.Error())
				return ctrl.Result{}, nil
			}
			return ctrl.Result{}, err
		}
		healedName = bucket.Name
		if err := r.fillClaimBucketName(ctx, req, healedName); err != nil {
			return ctrl.Result{}, err
		}
		// Fresh Get so EnsureFinalizer mutates current metadata/RV.
		claim, err = r.K8s.GetBucketClaim(ctx, req.Name, req.Namespace)
		if err != nil {
			return ctrl.Result{}, err
		}
	}

	if !controllerutil.ContainsFinalizer(claim, cosi.BucketClaimProtectionFinalizer) {
		if _, err := r.K8s.EnsureFinalizer(ctx, claim, cosi.BucketClaimProtectionFinalizer); err != nil {
			return ctrl.Result{}, err
		}
	}

	if healedName != "" {
		r.Events.For(ctx, claim).Normalf(eventReasonClaimStatusHealed,
			"set status.bucketName=%q from Bucket (stock COSI ready-without-name race)", healedName)
	} else {
		logger.Info("restored BucketClaim protection finalizer",
			"claim", req.NamespacedName, "bucketName", claim.Status.BucketName)
	}
	return ctrl.Result{}, nil
}

// pokeTerminatingClaim wakes the stuck delete hop:
//   - Terminating Bucket still holding stock finals → requeue only
//     (BucketDeleteHealReconciler owns the Bucket poke — avoid dual writers)
//   - live Bucket, Terminating Bucket with no stock finals, or NotFound → claim poke
func (r *BucketClaimStatusHealReconciler) pokeTerminatingClaim(
	ctx context.Context,
	claim *objectstoragev1alpha1.BucketClaim,
) (ctrl.Result, error) {
	if name := claim.Status.BucketName; name != "" {
		bucket, err := r.K8s.GetBucket(ctx, name)
		if err == nil {
			if bucketNeedsDeleteHeal(bucket) {
				return ctrl.Result{RequeueAfter: deleteHealPokeInterval}, nil
			}
		} else if !apierrors.IsNotFound(err) {
			return ctrl.Result{}, err
		}
	}
	return pokeStuckDelete(ctx, r.K8s, r.Events, r.Now, claim,
		"BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
}

func pokeBucketStuckDelete(
	ctx context.Context,
	k8s *k8s_client.K8sClient,
	ev *events.EventReporter,
	nowFn func() time.Time,
	bucket *objectstoragev1alpha1.Bucket,
) (ctrl.Result, error) {
	return pokeStuckDelete(ctx, k8s, ev, nowFn, bucket,
		"Bucket", eventReasonBucketDeleteReconcilePoke, cosi.BucketStockDeleteFinalizers...)
}

func (r *BucketDeleteHealReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	bucket, err := r.K8s.GetBucket(ctx, req.Name)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if bucket.GetDeletionTimestamp().IsZero() {
		return ctrl.Result{}, nil
	}
	return pokeBucketStuckDelete(ctx, r.K8s, r.Events, r.Now, bucket)
}

func (r *BucketClaimStatusHealReconciler) fillClaimBucketName(ctx context.Context, req ctrl.Request, bucketName string) error {
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		claim, err := r.K8s.GetBucketClaim(ctx, req.Name, req.Namespace)
		if err != nil {
			return err
		}
		if !claim.Status.BucketReady || claim.Status.BucketName != "" {
			return nil
		}
		claim.Status.BucketName = bucketName
		return r.K8s.Client().Status().Update(ctx, claim)
	})
}

// bucketClaimNeedsHeal gates primary BucketClaim events: status heal for ready
// races, or delete-heal for Terminating claims still holding protection.
func bucketClaimNeedsHeal(obj client.Object) bool {
	claim, ok := obj.(*objectstoragev1alpha1.BucketClaim)
	if !ok {
		return false
	}
	if !claim.GetDeletionTimestamp().IsZero() {
		return controllerutil.ContainsFinalizer(claim, cosi.BucketClaimProtectionFinalizer)
	}
	if !claim.Status.BucketReady {
		return false
	}
	if claim.Status.BucketName == "" {
		return true
	}
	return !controllerutil.ContainsFinalizer(claim, cosi.BucketClaimProtectionFinalizer)
}

// bucketNeedsDeleteHeal gates primary Bucket events for stuck Terminating deletes.
func bucketNeedsDeleteHeal(obj client.Object) bool {
	bucket, ok := obj.(*objectstoragev1alpha1.Bucket)
	if !ok || bucket.GetDeletionTimestamp().IsZero() {
		return false
	}
	return hasAnyFinalizer(bucket, cosi.BucketStockDeleteFinalizers...)
}

// bucketBoundToClaim filters Bucket watch events so bulk Bucket teardown does
// not enqueue claims on every finalizer/status/delete event; only newly created
// (or newly claim-bound) Buckets can wake a stuck ready-without-name claim.
func bucketBoundToClaim() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc: func(e event.CreateEvent) bool {
			b, ok := e.Object.(*objectstoragev1alpha1.Bucket)
			return ok && b.Spec.BucketClaim != nil
		},
		UpdateFunc: func(e event.UpdateEvent) bool {
			oldB, ok1 := e.ObjectOld.(*objectstoragev1alpha1.Bucket)
			newB, ok2 := e.ObjectNew.(*objectstoragev1alpha1.Bucket)
			return ok1 && ok2 && oldB.Spec.BucketClaim == nil && newB.Spec.BucketClaim != nil
		},
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// SetupBucketClaimStatusHealController registers ready-without-name heal and
// claim-side Terminating poke (prefers bound Bucket). COSI Bucket indexes must
// already be registered (RegisterCOSIIndexes).
func SetupBucketClaimStatusHealController(mgr ctrl.Manager, k8s *k8s_client.K8sClient, logger *zap.Logger) error {
	claimReporter, err := events.NewEventReporterForManager(mgr, logger, bucketClaimStatusHealControllerName)
	if err != nil {
		return fmt.Errorf("event reporter: %w", err)
	}
	claimR := &BucketClaimStatusHealReconciler{
		K8s:    k8s,
		Events: claimReporter,
	}

	mapBucketToClaim := handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
		bucket, ok := obj.(*objectstoragev1alpha1.Bucket)
		if !ok {
			return nil
		}
		key := k8s_client.ClaimKeyFromBucket(bucket)
		if key.Name == "" || key.Namespace == "" {
			return nil
		}
		return []reconcile.Request{{NamespacedName: key}}
	})

	return ctrl.NewControllerManagedBy(mgr).
		For(&objectstoragev1alpha1.BucketClaim{}, builder.WithPredicates(predicate.NewPredicateFuncs(bucketClaimNeedsHeal))).
		Watches(&objectstoragev1alpha1.Bucket{}, mapBucketToClaim, builder.WithPredicates(bucketBoundToClaim())).
		Named(bucketClaimStatusHealControllerName).
		Complete(claimR)
}

// SetupBucketDeleteHealController registers primary watch on Terminating Buckets
// still holding stock sidecar finals (edge-triggered sidecar miss).
func SetupBucketDeleteHealController(mgr ctrl.Manager, k8s *k8s_client.K8sClient, logger *zap.Logger) error {
	bucketReporter, err := events.NewEventReporterForManager(mgr, logger, bucketDeleteHealControllerName)
	if err != nil {
		return fmt.Errorf("bucket delete-heal event reporter: %w", err)
	}
	return ctrl.NewControllerManagedBy(mgr).
		For(&objectstoragev1alpha1.Bucket{}, builder.WithPredicates(predicate.NewPredicateFuncs(bucketNeedsDeleteHeal))).
		Named(bucketDeleteHealControllerName).
		Complete(&BucketDeleteHealReconciler{K8s: k8s, Events: bucketReporter})
}
