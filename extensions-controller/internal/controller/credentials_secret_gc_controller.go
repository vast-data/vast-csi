package controller

import (
	"context"
	"strings"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

const credentialsSecretGCControllerName = "cosi-credentials-secret-gc"

// CredentialsSecretGCReconciler deletes orphan COSI credentials Secrets after
// their BucketAccess is gone. Stock objectstorage-sidecar can leave Secrets
// behind when Secret Delete fails but the BA finalizer is still removed.
type CredentialsSecretGCReconciler struct {
	K8s *k8s_client.K8sClient
	// Reader must be mgr.GetAPIReader() (or an equivalent uncached reader in
	// tests). Used for a single live BA List immediately before Secret Delete.
	// MatchingFields indexes exist only on the cached client; the live List
	// closes a brief informer gap so a Terminating BucketAccess cannot lose
	// its Secret. Required — never nil.
	Reader client.Reader
}

// +kubebuilder:rbac:groups="",resources=secrets,verbs=get;list;watch;update;patch;delete
// +kubebuilder:rbac:groups="",resources=configmaps,verbs=get;list;watch;delete
// +kubebuilder:rbac:groups=objectstorage.k8s.io,resources=bucketaccesses,verbs=get;list;watch

func (r *CredentialsSecretGCReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	// Cache-only: a false "unreferenced" only delays GC until the next event.
	referenced, err := r.credentialsSecretReferencedCached(ctx, req.Namespace, req.Name)
	if err != nil {
		return ctrl.Result{}, err
	}
	if referenced {
		return ctrl.Result{}, nil
	}

	sec, err := r.K8s.GetSecret(ctx, req.Name, req.Namespace)
	if apierrors.IsNotFound(err) {
		return ctrl.Result{}, r.deleteOrphanFlatsIfUnreferenced(ctx, req.Namespace, req.Name)
	}
	if err != nil {
		return ctrl.Result{}, err
	}
	if !cosi.IsCredentialsSecretCandidate(sec) {
		return ctrl.Result{}, nil
	}

	logger.Info("deleting orphan COSI credentials Secret (no BucketAccess references it)",
		"secret", req.Name, "namespace", req.Namespace)
	return ctrl.Result{}, r.deleteOrphanCredentialsIfUnreferenced(ctx, req.Namespace, req.Name, sec)
}

// credentialsSecretReferencedCached uses the field index only (incl. Terminating BAs).
func (r *CredentialsSecretGCReconciler) credentialsSecretReferencedCached(ctx context.Context, namespace, credName string) (bool, error) {
	var list objectstoragev1alpha1.BucketAccessList
	if err := r.K8s.Client().List(ctx, &list,
		client.InNamespace(namespace),
		client.MatchingFields{k8s_client.COSICredentialsSecretNameIndex: credName},
	); err != nil {
		return false, err
	}
	return len(list.Items) > 0, nil
}

// credentialsSecretReferencedLive Lists all BAs in the namespace via Reader
// and filters by credentialsSecretName. Call only immediately before Delete.
func (r *CredentialsSecretGCReconciler) credentialsSecretReferencedLive(ctx context.Context, namespace, credName string) (bool, error) {
	var live objectstoragev1alpha1.BucketAccessList
	if err := r.Reader.List(ctx, &live, client.InNamespace(namespace)); err != nil {
		return false, err
	}
	for i := range live.Items {
		if live.Items[i].Spec.CredentialsSecretName == credName {
			return true, nil
		}
	}
	return false, nil
}

// deleteOrphanCredentialsIfUnreferenced live-confirms no BA references credName
// once, then Deletes. Do not add a BucketAccess finalizer for this race —
// OpenShift OwnerReferencesPermissionEnforcement friction on blockOwnerDeletion
// ownerRefs; stuck Terminating+missing-Secret is healed by cosi-ba-revoke-heal.
func (r *CredentialsSecretGCReconciler) deleteOrphanCredentialsIfUnreferenced(
	ctx context.Context, namespace, credName string, sec *corev1.Secret,
) error {
	referenced, err := r.credentialsSecretReferencedLive(ctx, namespace, credName)
	if err != nil {
		return err
	}
	if referenced {
		return nil
	}
	if err := cosi.DeleteCredentialsSecret(ctx, r.K8s, sec); err != nil {
		return err
	}
	return r.deleteOrphanFlatsIfUnreferenced(ctx, namespace, credName)
}

func (r *CredentialsSecretGCReconciler) deleteOrphanFlatsIfUnreferenced(ctx context.Context, namespace, credName string) error {
	// Cache-only: Secret Delete already required a live empty confirm (or the
	// credentials Secret was already gone and BA index is authoritative enough
	// for flat sibling cleanup).
	referenced, err := r.credentialsSecretReferencedCached(ctx, namespace, credName)
	if err != nil {
		return err
	}
	if referenced {
		return nil
	}
	return cosi.DeleteOrphanFlatSiblings(ctx, r.K8s.Client(), namespace, credName)
}

// mapFlatSiblingToCredentials enqueues the credentials Secret name for a
// flattener-owned *-flat Secret/ConfigMap so GC re-runs after late sibling create
// (credentials Secret may already be gone). Call only after isLabeledFlat.
func mapFlatSiblingToCredentials(_ context.Context, obj client.Object) []reconcile.Request {
	cred := strings.TrimSuffix(obj.GetName(), "-flat")
	if cred == "" || cred == obj.GetName() {
		return nil
	}
	return []reconcile.Request{{
		NamespacedName: types.NamespacedName{
			Namespace: obj.GetNamespace(),
			Name:      cred,
		},
	}}
}

// SetupCredentialsSecretGCController registers the orphan credentials Secret GC.
// Requires COSICredentialsSecretNameIndex (RegisterCOSIIndexes).
func SetupCredentialsSecretGCController(mgr ctrl.Manager, k8s *k8s_client.K8sClient) error {
	r := &CredentialsSecretGCReconciler{
		K8s:    k8s,
		Reader: mgr.GetAPIReader(),
	}

	mapBAToSecret := handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
		ba := obj.(*objectstoragev1alpha1.BucketAccess)
		cred := ba.Spec.CredentialsSecretName
		if cred == "" {
			return nil
		}
		return []reconcile.Request{{
			NamespacedName: types.NamespacedName{
				Namespace: ba.GetNamespace(),
				Name:      cred,
			},
		}}
	})

	isCandidate := predicate.NewPredicateFuncs(func(obj client.Object) bool {
		sec, ok := obj.(*corev1.Secret)
		if !ok {
			return false
		}
		return cosi.IsCredentialsSecretCandidate(sec)
	})

	isLabeledFlat := predicate.NewPredicateFuncs(func(obj client.Object) bool {
		return obj.GetLabels()[cosi.LabelBucketAccessUID] != "" &&
			strings.HasSuffix(obj.GetName(), "-flat")
	})

	return ctrl.NewControllerManagedBy(mgr).
		For(&corev1.Secret{}, builder.WithPredicates(isCandidate)).
		Watches(&objectstoragev1alpha1.BucketAccess{}, mapBAToSecret).
		Watches(&corev1.Secret{}, handler.EnqueueRequestsFromMapFunc(mapFlatSiblingToCredentials), builder.WithPredicates(isLabeledFlat)).
		Watches(&corev1.ConfigMap{}, handler.EnqueueRequestsFromMapFunc(mapFlatSiblingToCredentials), builder.WithPredicates(isLabeledFlat)).
		Named(credentialsSecretGCControllerName).
		Complete(r)
}
