package controller

import (
	"context"
	"fmt"

	"go.uber.org/zap"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const (
	baRevokeHealControllerName = "cosi-ba-revoke-heal"

	eventReasonBARevokeHealed = "BucketAccessRevokeHealed"
)

// BucketAccessRevokeHealReconciler finishes BucketAccess delete when the
// credentials Secret is already gone but stock objectstorage-sidecar still holds
// bucketaccess-protection. Sidecar revoke does Get(Secret) and returns NotFound
// as a hard error, so the BA stays Terminating and FailedRevokeAccess loops.
//
// Safe because sidecar runs DriverRevokeBucketAccess before Get(Secret); when we
// observe Terminating + Secret NotFound, revoke already succeeded on this or a
// prior attempt. We only remove the sidecar BA finalizer — same outcome as
// treating Secret NotFound as success in deleteBucketAccessOp.
//
// Also handles Terminating + Secret present + grant status incomplete: stock
// sidecar Grant-retries instead of Revoke, so BA sticks. Drop the Secret only
// when it is a COSI credentials candidate, no other BucketAccess still
// references credentialsSecretName (live List, same many-to-one rule as
// credentials GC), then strip protection. Soft VMS key leak if BucketInfo
// already held keys — prefer that over stuck Terminating or sibling wipe-all.
type BucketAccessRevokeHealReconciler struct {
	K8s *k8s_client.K8sClient
	// Reader must be mgr.GetAPIReader() (or equivalent uncached reader in
	// tests). Used for a live BA List + this-BA re-Get before never-granted
	// Secret Delete (closes informer lag on AccessGranted).
	Reader client.Reader
	Events *events.EventReporter
}

// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses/finalizers,verbs=update
// +kubebuilder:rbac:groups="",resources=secrets,verbs=get;list;watch;update;patch;delete
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch

func (r *BucketAccessRevokeHealReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	ba, err := r.K8s.GetBucketAccess(ctx, req.Name, req.Namespace)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if ba.GetDeletionTimestamp().IsZero() {
		return ctrl.Result{}, nil
	}
	if !controllerutil.ContainsFinalizer(ba, cosi.BucketAccessProtectionFinalizer) {
		return ctrl.Result{}, nil
	}

	credName := ba.Spec.CredentialsSecretName
	if credName == "" {
		return ctrl.Result{}, r.stripBAFinalizer(ctx, ba, "credentialsSecretName empty while deleting")
	}

	sec, err := r.K8s.GetSecret(ctx, credName, ba.Namespace)
	if apierrors.IsNotFound(err) {
		return ctrl.Result{}, r.stripBAFinalizer(ctx, ba,
			fmt.Sprintf("credentials Secret %q already gone", credName))
	}
	if err != nil {
		return ctrl.Result{}, err
	}

	// Grant never finished: sidecar Grant-retries on Terminating instead of
	// Revoke. Strip so BA can finish. Delete Secret only when COSI-shaped and
	// this BA is the sole live credentialsSecretName reference.
	// AccessGranted true → sidecar owns revoke; leave Secret even if AccountID
	// is empty (deleting would recreate Secret-NotFound stuck + soft key leak).
	if !ba.Status.AccessGranted {
		shared, err := r.otherBucketAccessReferencesCredentialsLive(ctx, ba, credName)
		if err != nil {
			return ctrl.Result{}, err
		}
		if shared {
			return ctrl.Result{}, r.stripBAFinalizer(ctx, ba,
				fmt.Sprintf("grant never finished; left credentials Secret %q (still referenced)", credName))
		}
		if !cosi.IsCredentialsSecretCandidate(sec) {
			return ctrl.Result{}, r.stripBAFinalizer(ctx, ba,
				fmt.Sprintf("grant never finished; left Secret %q (not a COSI credentials candidate)", credName))
		}
		// Cache may have seen !AccessGranted while grant finished between
		// sibling List and Delete. Live re-Get: if granted now, leave Secret
		// for sidecar revoke (do not strip protection either).
		liveBA := &objectstoragev1alpha1.BucketAccess{}
		if err := r.Reader.Get(ctx, client.ObjectKey{Namespace: ba.Namespace, Name: ba.Name}, liveBA); err != nil {
			if apierrors.IsNotFound(err) {
				return ctrl.Result{}, nil
			}
			return ctrl.Result{}, err
		}
		if liveBA.Status.AccessGranted {
			return ctrl.Result{}, nil
		}
		if err := cosi.DeleteCredentialsSecret(ctx, r.K8s, sec); err != nil {
			return ctrl.Result{}, err
		}
		return ctrl.Result{}, r.stripBAFinalizer(ctx, ba,
			fmt.Sprintf("credentials Secret %q present but grant never finished", credName))
	}

	// Secret still present and grant completed — sidecar owns revoke/delete.
	return ctrl.Result{}, nil
}

// otherBucketAccessReferencesCredentialsLive reports whether any BucketAccess
// other than ba still points at credName. Uncached List immediately before
// Secret Delete (same informer-gap close as credentials GC).
func (r *BucketAccessRevokeHealReconciler) otherBucketAccessReferencesCredentialsLive(
	ctx context.Context,
	ba *objectstoragev1alpha1.BucketAccess,
	credName string,
) (bool, error) {
	var live objectstoragev1alpha1.BucketAccessList
	if err := r.Reader.List(ctx, &live, client.InNamespace(ba.Namespace)); err != nil {
		return false, err
	}
	for i := range live.Items {
		other := &live.Items[i]
		if other.Spec.CredentialsSecretName != credName {
			continue
		}
		if other.Name != ba.Name || other.Namespace != ba.Namespace {
			return true, nil
		}
	}
	return false, nil
}

func (r *BucketAccessRevokeHealReconciler) stripBAFinalizer(
	ctx context.Context,
	ba *objectstoragev1alpha1.BucketAccess,
	reason string,
) error {
	if err := r.K8s.RemoveFinalizer(ctx, ba, cosi.BucketAccessProtectionFinalizer); err != nil {
		return err
	}
	r.Events.For(ctx, ba).Normalf(eventReasonBARevokeHealed,
		"removed %s (%s)", cosi.BucketAccessProtectionFinalizer, reason)
	return nil
}

// baNeedsRevokeHeal gates primary BA events to deleting objects that still hold
// the sidecar protection finalizer.
func baNeedsRevokeHeal(obj client.Object) bool {
	ba, ok := obj.(*objectstoragev1alpha1.BucketAccess)
	if !ok {
		return false
	}
	if ba.GetDeletionTimestamp().IsZero() {
		return false
	}
	return controllerutil.ContainsFinalizer(ba, cosi.BucketAccessProtectionFinalizer)
}

// credentialsSecretDeleteOnly wakes revoke-heal only when a credentials-shaped
// Secret disappears (the stuck path). Create/Update and unrelated Secrets under
// scale grant churn are ignored.
func credentialsSecretDeleteOnly() predicate.Predicate {
	return predicate.Funcs{
		CreateFunc: func(event.CreateEvent) bool { return false },
		UpdateFunc: func(event.UpdateEvent) bool { return false },
		DeleteFunc: func(e event.DeleteEvent) bool {
			sec, ok := e.Object.(*corev1.Secret)
			if !ok {
				return false
			}
			return cosi.IsCredentialsSecretCandidate(sec)
		},
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// SetupBucketAccessRevokeHealController registers the Terminating+Secret-missing heal.
// Requires COSICredentialsSecretNameIndex (RegisterCOSIIndexes) for Secret→BA enqueue.
func SetupBucketAccessRevokeHealController(mgr ctrl.Manager, k8s *k8s_client.K8sClient, logger *zap.Logger) error {
	reporter, err := events.NewEventReporterForManager(mgr, logger, baRevokeHealControllerName)
	if err != nil {
		return fmt.Errorf("event reporter: %w", err)
	}
	r := &BucketAccessRevokeHealReconciler{
		K8s:    k8s,
		Reader: mgr.GetAPIReader(),
		Events: reporter,
	}

	return ctrl.NewControllerManagedBy(mgr).
		For(&objectstoragev1alpha1.BucketAccess{}, builder.WithPredicates(predicate.NewPredicateFuncs(baNeedsRevokeHeal))).
		Watches(&corev1.Secret{}, handler.EnqueueRequestsFromMapFunc(enqueueBucketAccessesForCredentialsSecret(r.K8s.Client())),
			builder.WithPredicates(credentialsSecretDeleteOnly())).
		Named(baRevokeHealControllerName).
		Complete(r)
}
