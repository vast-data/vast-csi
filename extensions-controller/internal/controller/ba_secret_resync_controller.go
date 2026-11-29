package controller

import (
	"context"
	"fmt"
	"time"

	"go.uber.org/zap"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const (
	baSecretResyncControllerName = "cosi-ba-secret-resync"

	eventReasonBucketSecretMismatch  = "BucketSecretMismatch"
	eventReasonBucketInfoParseError  = "BucketInfoParseError"
	eventReasonBADeleteReconcilePoke = "BucketAccessDeleteReconcilePoke"
)

// BucketAccessSecretResyncReconciler pokes stock objectstorage-sidecar when:
//   - credentials Secret still names an old bucket after BucketClaim recreate, or
//   - a BucketAccess stays Terminating with bucketaccess-protection past a grace
//     window (sidecar sometimes drops delete reconcile under bulk teardown).
//
// Grant path never writes BucketInfo; cosi.PokeSidecarRegrant invalidates the
// credentials bundle and clears BA grant status so the sidecar re-runs Grant.
// Delete path only annotates cosi.vastdata.com/delete-reconcile-poke (never
// strips the stock finalizer; never calls Revoke). Complementary to
// BucketAccessRevokeHealReconciler, which strips when Secret is already gone
// or grant never finished.
//
// Watches BucketClaim: claim recreate → new status.bucketName.
// BA primary watch covers status/spec/deletion changes.
type BucketAccessSecretResyncReconciler struct {
	K8s    *k8s_client.K8sClient
	Events *events.EventReporter
	// Now defaults to time.Now; tests inject a fixed clock for delete heal.
	Now func() time.Time
}

// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketclaims,verbs=get;list;watch
// +kubebuilder:rbac:groups="",resources=secrets,verbs=get;list;watch;update;patch;delete
// +kubebuilder:rbac:groups="",resources=configmaps,verbs=get;list;watch;delete
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch

func (r *BucketAccessSecretResyncReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	ba, err := r.K8s.GetBucketAccess(ctx, req.Name, req.Namespace)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if !ba.GetDeletionTimestamp().IsZero() {
		return pokeStuckDelete(ctx, r.K8s, r.Events, r.Now, ba,
			"BucketAccess", eventReasonBADeleteReconcilePoke, cosi.BucketAccessProtectionFinalizer)
	}
	if !ba.Status.AccessGranted || ba.Status.AccountID == "" {
		return ctrl.Result{}, nil
	}

	claimName := ba.Spec.BucketClaimName
	credName := ba.Spec.CredentialsSecretName
	if claimName == "" || credName == "" {
		return ctrl.Result{}, nil
	}

	claim, err := r.K8s.GetBucketClaim(ctx, claimName, ba.Namespace)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if !claim.Status.BucketReady || claim.Status.BucketName == "" {
		return ctrl.Result{}, nil
	}

	sec, err := r.K8s.GetSecret(ctx, credName, ba.Namespace)
	if apierrors.IsNotFound(err) {
		// Secret already gone (prior poke deleted it; status clear may still be pending).
		logger.Info("credentials Secret missing while AccessGranted; poking sidecar re-grant",
			"secret", credName)
		return ctrl.Result{}, cosi.PokeSidecarRegrant(ctx, r.K8s, ba, nil)
	}
	if err != nil {
		return ctrl.Result{}, err
	}

	raw, ok := sec.Data[cosi.BucketInfoKey]
	if !ok {
		return ctrl.Result{}, nil
	}
	info, err := cosi.ParseBucketInfo(raw)
	if err != nil {
		r.Events.For(ctx, ba).Warning(eventReasonBucketInfoParseError, err.Error())
		return ctrl.Result{}, nil
	}
	if info.BucketName == claim.Status.BucketName {
		return ctrl.Result{}, nil
	}

	if err := cosi.PokeSidecarRegrant(ctx, r.K8s, ba, sec); err != nil {
		return ctrl.Result{}, err
	}

	r.Events.For(ctx, ba).Warningf(eventReasonBucketSecretMismatch,
		"Secret %q bucket %q != claim bucket %q; poked sidecar re-grant (invalidated credentials bundle, cleared accessGranted)",
		credName, info.BucketName, claim.Status.BucketName)
	return ctrl.Result{}, nil
}

// claimReadyOrRenamed filters BucketClaim watch events so bulk claim deletes
// (and delete-heal pokes) do not fan out into indexed BucketAccess Lists.
func claimReadyOrRenamed() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc: func(e event.CreateEvent) bool {
			c, ok := e.Object.(*objectstoragev1alpha1.BucketClaim)
			return ok && c.GetDeletionTimestamp().IsZero() && c.Status.BucketReady && c.Status.BucketName != ""
		},
		UpdateFunc: func(e event.UpdateEvent) bool {
			oldC, ok1 := e.ObjectOld.(*objectstoragev1alpha1.BucketClaim)
			newC, ok2 := e.ObjectNew.(*objectstoragev1alpha1.BucketClaim)
			if !ok1 || !ok2 || !newC.GetDeletionTimestamp().IsZero() || !newC.Status.BucketReady || newC.Status.BucketName == "" {
				return false
			}
			return !oldC.Status.BucketReady || oldC.Status.BucketName != newC.Status.BucketName
		},
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// SetupBucketAccessSecretResyncController registers the BA sidecar-poke reconciler
// (grant secret mismatch + stuck Terminating delete).
// Requires COSIBucketAccessClaimNameIndex (RegisterCOSIIndexes).
func SetupBucketAccessSecretResyncController(mgr ctrl.Manager, k8s *k8s_client.K8sClient, logger *zap.Logger) error {
	reporter, err := events.NewEventReporterForManager(mgr, logger, baSecretResyncControllerName)
	if err != nil {
		return fmt.Errorf("event reporter: %w", err)
	}
	r := &BucketAccessSecretResyncReconciler{
		K8s:    k8s,
		Events: reporter,
	}

	return ctrl.NewControllerManagedBy(mgr).
		For(&objectstoragev1alpha1.BucketAccess{}).
		Watches(&objectstoragev1alpha1.BucketClaim{},
			handler.EnqueueRequestsFromMapFunc(enqueueBucketAccessesByIndex(
				r.K8s.Client(), k8s_client.COSIBucketAccessClaimNameIndex, "BucketClaim")),
			builder.WithPredicates(claimReadyOrRenamed())).
		Named(baSecretResyncControllerName).
		Complete(r)
}
