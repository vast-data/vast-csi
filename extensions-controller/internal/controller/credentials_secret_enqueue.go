package controller

import (
	"context"

	"k8s.io/apimachinery/pkg/types"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

// enqueueBucketAccessesByIndex maps obj.GetName() through a BucketAccess field
// index in obj's namespace (e.g. credentialsSecretName or bucketClaimName).
func enqueueBucketAccessesByIndex(c client.Client, fieldIndex, sourceKind string) handler.MapFunc {
	return func(ctx context.Context, obj client.Object) []reconcile.Request {
		var list objectstoragev1alpha1.BucketAccessList
		if err := c.List(ctx, &list,
			client.InNamespace(obj.GetNamespace()),
			client.MatchingFields{fieldIndex: obj.GetName()},
		); err != nil {
			log.FromContext(ctx).Error(err, "list BucketAccess for enqueue failed",
				"sourceKind", sourceKind, "name", obj.GetName(), "namespace", obj.GetNamespace())
			return nil
		}
		reqs := make([]reconcile.Request, 0, len(list.Items))
		for i := range list.Items {
			reqs = append(reqs, reconcile.Request{
				NamespacedName: types.NamespacedName{
					Namespace: list.Items[i].Namespace,
					Name:      list.Items[i].Name,
				},
			})
		}
		return reqs
	}
}

// enqueueBucketAccessesForCredentialsSecret maps a credentials Secret to
// BucketAccesses that reference it (COSICredentialsSecretNameIndex).
func enqueueBucketAccessesForCredentialsSecret(c client.Client) handler.MapFunc {
	return enqueueBucketAccessesByIndex(c, k8s_client.COSICredentialsSecretNameIndex, "Secret")
}
