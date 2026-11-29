/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package k8s_client

import (
	"context"

	"go.uber.org/zap"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
)

// HasFinalizer checks if an object has the specified finalizer.
// Uses controllerutil.ContainsFinalizer for consistency with standard Kubernetes patterns.
func (k *K8sClient) HasFinalizer(obj client.Object, finalizer string) bool {
	return controllerutil.ContainsFinalizer(obj, finalizer)
}

// AddFinalizer adds a finalizer to a resource if it doesn't already exist and updates it.
// Persists via PatchWithRetry so conflict retries re-Get the full object (finalizers +
// annotations) instead of a metadata-only refresh + full Update clobber.
func (k *K8sClient) AddFinalizer(ctx context.Context, obj client.Object, finalizer string) error {
	if controllerutil.ContainsFinalizer(obj, finalizer) {
		return nil
	}
	k.logger.Info("adding finalizer to resource",
		zap.String("kind", obj.GetObjectKind().GroupVersionKind().Kind),
		zap.String("name", obj.GetName()),
		zap.String("namespace", obj.GetNamespace()),
		zap.String("finalizer", finalizer))
	if err := k.PatchWithRetry(ctx, obj, func() {
		controllerutil.AddFinalizer(obj, finalizer)
	}); err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	return nil
}

// EnsureFinalizer ensures that a finalizer exists on the object.
// Returns (true, nil) when the finalizer was freshly added, (false, nil) when
// it was already present, and (false, err) on any API error.
func (k *K8sClient) EnsureFinalizer(ctx context.Context, obj client.Object, finalizer string) (bool, error) {
	if controllerutil.ContainsFinalizer(obj, finalizer) {
		return false, nil
	}
	k.logger.Info("adding finalizer to resource",
		zap.String("kind", obj.GetObjectKind().GroupVersionKind().Kind),
		zap.String("name", obj.GetName()),
		zap.String("namespace", obj.GetNamespace()),
		zap.String("finalizer", finalizer))
	var added bool
	if err := k.PatchWithRetry(ctx, obj, func() {
		added = controllerutil.AddFinalizer(obj, finalizer)
	}); err != nil {
		if apierrors.IsNotFound(err) {
			return false, nil
		}
		return false, err
	}
	return added, nil
}

// RemoveFinalizer removes a finalizer from a resource if it exists and updates it.
// NotFound is treated as success: if the object is already gone the finalizer
// is effectively removed (common when two reconciles race on deletion).
// Uses PatchWithRetry so concurrent annotation/finalizer writers are not clobbered.
func (k *K8sClient) RemoveFinalizer(ctx context.Context, obj client.Object, finalizer string) error {
	return k.RemoveFinalizers(ctx, obj, finalizer)
}

// RemoveFinalizers removes the named finalizers in a single PatchWithRetry.
// Skips the patch when none are present. NotFound is success. Does not touch
// other finalizers on the object.
func (k *K8sClient) RemoveFinalizers(ctx context.Context, obj client.Object, finalizers ...string) error {
	present := make([]string, 0, len(finalizers))
	for _, f := range finalizers {
		if controllerutil.ContainsFinalizer(obj, f) {
			present = append(present, f)
		}
	}
	if len(present) == 0 {
		return nil
	}
	k.logger.Info("removing finalizers from resource",
		zap.String("kind", obj.GetObjectKind().GroupVersionKind().Kind),
		zap.String("name", obj.GetName()),
		zap.String("namespace", obj.GetNamespace()),
		zap.Strings("finalizers", present))
	if err := k.PatchWithRetry(ctx, obj, func() {
		for _, f := range finalizers {
			controllerutil.RemoveFinalizer(obj, f)
		}
	}); err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	return nil
}

// ClearFinalizers removes ALL finalizers from an object in a single API call.
// Use this only for objects whose full lifecycle is owned by this controller so
// that clearing foreign finalizers (e.g. csi-addons' vgr-protection) is safe.
func (k *K8sClient) ClearFinalizers(ctx context.Context, obj client.Object) error {
	if len(obj.GetFinalizers()) == 0 {
		return nil
	}
	k.logger.Info("clearing all finalizers from resource",
		zap.String("kind", obj.GetObjectKind().GroupVersionKind().Kind),
		zap.String("name", obj.GetName()),
		zap.String("namespace", obj.GetNamespace()),
		zap.Strings("finalizers", obj.GetFinalizers()))
	if err := k.PatchWithRetry(ctx, obj, func() {
		obj.SetFinalizers(nil)
	}); err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	return nil
}
