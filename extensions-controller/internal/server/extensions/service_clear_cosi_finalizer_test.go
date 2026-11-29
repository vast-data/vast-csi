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

package extensions

import (
	"context"
	"testing"
	"time"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/logging"
	extensionsv1 "github.com/vast-data/vast-csi/extensions-controller/internal/server/extensions/v1"
	"go.uber.org/zap"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func testClearService(t *testing.T, objs ...client.Object) *Service {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := objectstoragev1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(objs...).
		WithIndex(&objectstoragev1alpha1.Bucket{}, "status.bucketID", func(obj client.Object) []string {
			id := obj.(*objectstoragev1alpha1.Bucket).Status.BucketID
			if id == "" {
				return nil
			}
			return []string{id}
		}).
		Build()
	log := zap.NewNop()
	k := k8s_client.NewK8sClient(cl, log)
	return NewService(k, true, log, logging.New(log, false))
}

func TestClearCOSIBucketFinalizer_stripsProtection(t *testing.T) {
	wantID := "bkt@1@http://s3:80"
	deletedAt := metav1.NewTime(time.Now())
	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{
			Name:              "match",
			DeletionTimestamp: &deletedAt,
			Finalizers: []string{
				cosi.BucketProtectionFinalizer,
				cosi.BucketAccessOnBucketProtectionFinalizer,
			},
		},
		Status: objectstoragev1alpha1.BucketStatus{BucketID: wantID},
	}
	svc := testClearService(t, bucket)

	_, err := svc.ClearCOSIBucketFinalizer(context.Background(), &extensionsv1.ClearCOSIBucketFinalizerRequest{
		BucketId: wantID,
	})
	if err != nil {
		t.Fatal(err)
	}

	// Terminating + empty finals → fake client GCs the object (same as apiserver).
	got := &objectstoragev1alpha1.Bucket{}
	err = svc.k8sClient.Client().Get(context.Background(), client.ObjectKey{Name: "match"}, got)
	if apierrors.IsNotFound(err) {
		return
	}
	if err != nil {
		t.Fatal(err)
	}
	if len(got.Finalizers) != 0 {
		t.Fatalf("finalizers still present: %v", got.Finalizers)
	}
}

func TestClearCOSIBucketFinalizer_skipsLiveBucket(t *testing.T) {
	wantID := "bkt@1@http://s3:80"
	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{
			Name: "live",
			Finalizers: []string{
				cosi.BucketProtectionFinalizer,
				cosi.BucketAccessOnBucketProtectionFinalizer,
			},
		},
		Status: objectstoragev1alpha1.BucketStatus{BucketID: wantID},
	}
	svc := testClearService(t, bucket)

	_, err := svc.ClearCOSIBucketFinalizer(context.Background(), &extensionsv1.ClearCOSIBucketFinalizerRequest{
		BucketId: wantID,
	})
	if err != nil {
		t.Fatal(err)
	}

	got := &objectstoragev1alpha1.Bucket{}
	if err := svc.k8sClient.Client().Get(context.Background(), client.ObjectKey{Name: "live"}, got); err != nil {
		t.Fatal(err)
	}
	if len(got.Finalizers) != 2 {
		t.Fatalf("live Bucket finals stripped: %v", got.Finalizers)
	}
}

func TestClearCOSIBucketFinalizer_missingBucketIsOK(t *testing.T) {
	svc := testClearService(t)
	_, err := svc.ClearCOSIBucketFinalizer(context.Background(), &extensionsv1.ClearCOSIBucketFinalizerRequest{
		BucketId: "gone@1@http://s3:80",
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestClearCOSIBucketFinalizer_emptyBucketID(t *testing.T) {
	svc := testClearService(t)
	_, err := svc.ClearCOSIBucketFinalizer(context.Background(), &extensionsv1.ClearCOSIBucketFinalizerRequest{})
	if status.Code(err) != codes.InvalidArgument {
		t.Fatalf("want InvalidArgument, got %v", err)
	}
}
