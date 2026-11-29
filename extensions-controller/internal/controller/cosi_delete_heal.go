package controller

import (
	"context"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/log"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const (
	// Grace before delete-reconcile poke: healthy bulk deletes usually finish in
	// tens of seconds. Debounce interval also absorbs the self-wake from our own
	// annotation patch.
	deleteHealStuckAfter   = 45 * time.Second
	deleteHealPokeInterval = 30 * time.Second
)

// pokeStuckDelete annotates a Terminating COSI resource so stock
// objectstorage-sidecar re-enqueues delete reconcile. Never strips protection
// finalizers. Emits an Event on the first poke only.
//
// protectionFinalizers: poke only if the object still holds at least one of
// these stock finalizers (pass every finalizer that can block deletion).
func pokeStuckDelete(
	ctx context.Context,
	k8s *k8s_client.K8sClient,
	ev *events.EventReporter,
	nowFn func() time.Time,
	obj client.Object,
	kind, eventReason string,
	protectionFinalizers ...string,
) (ctrl.Result, error) {
	if !hasAnyFinalizer(obj, protectionFinalizers...) {
		return ctrl.Result{}, nil
	}
	ts := obj.GetDeletionTimestamp()
	if ts.IsZero() {
		return ctrl.Result{}, nil
	}

	now := time.Now()
	if nowFn != nil {
		now = nowFn()
	}
	deletedAt := ts.Time
	if age := now.Sub(deletedAt); age < deleteHealStuckAfter {
		return ctrl.Result{RequeueAfter: deleteHealStuckAfter - age}, nil
	}

	raw, hadPoke := k8s.GetAnnotation(obj, cosi.AnnotationDeleteReconcilePoke)
	if hadPoke {
		if pokedAt, err := time.Parse(time.RFC3339Nano, raw); err == nil {
			if since := now.Sub(pokedAt); since < deleteHealPokeInterval {
				return ctrl.Result{RequeueAfter: deleteHealPokeInterval - since}, nil
			}
		}
	}

	poke := now.UTC().Format(time.RFC3339Nano)
	if err := k8s.SetAnnotationAndUpdate(ctx, obj, cosi.AnnotationDeleteReconcilePoke, poke); err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}

	if !hadPoke {
		ev.For(ctx, obj).Normalf(eventReason,
			"annotated %s=%s to re-enqueue objectstorage-sidecar delete reconcile",
			cosi.AnnotationDeleteReconcilePoke, poke)
	} else {
		log.FromContext(ctx).V(1).Info("re-poked stock sidecar delete reconcile on stuck Terminating resource",
			"kind", kind, "object", client.ObjectKeyFromObject(obj), "deletedAt", deletedAt, "poke", poke)
	}
	return ctrl.Result{RequeueAfter: deleteHealPokeInterval}, nil
}

func hasAnyFinalizer(obj client.Object, finals ...string) bool {
	for _, f := range finals {
		if controllerutil.ContainsFinalizer(obj, f) {
			return true
		}
	}
	return false
}
