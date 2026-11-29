package controller

import (
	"context"
	"testing"

	"go.uber.org/zap"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

func newFakeBAFinalizerGCClient(t *testing.T, objs ...client.Object) client.Client {
	t.Helper()
	s := runtime.NewScheme()
	if err := corev1.AddToScheme(s); err != nil {
		t.Fatalf("corev1 scheme: %v", err)
	}
	if err := objectstoragev1alpha1.AddToScheme(s); err != nil {
		t.Fatalf("cosi scheme: %v", err)
	}
	return fake.NewClientBuilder().
		WithScheme(s).
		WithIndex(&objectstoragev1alpha1.BucketAccess{}, k8s_client.COSIBucketAccessClaimNameIndex, func(obj client.Object) []string {
			name := obj.(*objectstoragev1alpha1.BucketAccess).Spec.BucketClaimName
			if name == "" {
				return nil
			}
			return []string{name}
		}).
		WithIndex(&objectstoragev1alpha1.Bucket{}, k8s_client.COSIBucketClaimNamespacedNameIndex, func(obj client.Object) []string {
			ref := obj.(*objectstoragev1alpha1.Bucket).Spec.BucketClaim
			if ref == nil || ref.Name == "" || ref.Namespace == "" {
				return nil
			}
			return []string{k8s_client.COSIBucketClaimNamespacedName(ref.Namespace, ref.Name)}
		}).
		WithObjects(objs...).
		Build()
}

func newBAFinalizerGCReconciler(t *testing.T, cached, live client.Client) *BucketBAFinalizerGCReconciler {
	t.Helper()
	return &BucketBAFinalizerGCReconciler{
		K8s:    k8s_client.NewK8sClient(cached, zap.NewNop()),
		Reader: live,
	}
}

func reconcileBAFinalizerGC(t *testing.T, r *BucketBAFinalizerGCReconciler, bucketName string) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), ctrl.Request{
		NamespacedName: types.NamespacedName{Name: bucketName},
	}); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
}

func makeBAForClaim(name, ns, claimName string) *objectstoragev1alpha1.BucketAccess {
	return &objectstoragev1alpha1.BucketAccess{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns},
		Spec: objectstoragev1alpha1.BucketAccessSpec{
			BucketClaimName:       claimName,
			BucketAccessClassName: "bac",
			CredentialsSecretName: "creds",
		},
	}
}

func getBucket(t *testing.T, c client.Client, name string) *objectstoragev1alpha1.Bucket {
	t.Helper()
	got := &objectstoragev1alpha1.Bucket{}
	if err := c.Get(context.Background(), client.ObjectKey{Name: name}, got); err != nil {
		t.Fatalf("get bucket: %v", err)
	}
	return got
}

func TestBucketBAFinalizerGC_stripsOrphan(t *testing.T) {
	ns := "ns-ba-fin-gc"
	uid := "aaaaaaaa-bbbb-cccc-dddd-111111111111"
	claim := makeHealClaim("claim", ns, uid, "bkt", true, true)
	bucket := makeBoundBucket("bkt", claim.Name, ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	controllerutil.AddFinalizer(bucket, cosi.BucketProtectionFinalizer)

	c := newFakeBAFinalizerGCClient(t, claim, bucket)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, c, bucket.Name)
	if controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("orphan bucketaccess-bucket-protection must be stripped")
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketProtectionFinalizer) {
		t.Fatal("must not strip bucket-protection")
	}
}

func TestBucketBAFinalizerGC_keepsWhenBAPresent(t *testing.T) {
	ns := "ns-ba-fin-keep"
	uid := "aaaaaaaa-bbbb-cccc-dddd-222222222222"
	claim := makeHealClaim("claim", ns, uid, "bkt", true, true)
	bucket := makeBoundBucket("bkt", claim.Name, ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	ba := makeBAForClaim("ba", ns, claim.Name)

	c := newFakeBAFinalizerGCClient(t, claim, bucket, ba)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, c, bucket.Name)
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("must keep finalizer while BA still binds claim")
	}
}

func TestBucketBAFinalizerGC_keepsWhenTerminatingBAPresent(t *testing.T) {
	ns := "ns-ba-fin-term"
	uid := "aaaaaaaa-bbbb-cccc-dddd-333333333333"
	claim := makeHealClaim("claim", ns, uid, "bkt", true, true)
	bucket := makeBoundBucket("bkt", claim.Name, ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	ba := makeBAForClaim("ba", ns, claim.Name)
	deletedAt := metav1.Now()
	ba.DeletionTimestamp = &deletedAt
	controllerutil.AddFinalizer(ba, cosi.BucketAccessProtectionFinalizer)

	c := newFakeBAFinalizerGCClient(t, claim, bucket, ba)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, c, bucket.Name)
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("must keep finalizer while Terminating BA still exists")
	}
}

func TestBucketBAFinalizerGC_liveReaderKeepsWhenCacheEmpty(t *testing.T) {
	ns := "ns-ba-fin-live"
	uid := "aaaaaaaa-bbbb-cccc-dddd-666666666666"
	claim := makeHealClaim("claim", ns, uid, "bkt", true, true)
	bucket := makeBoundBucket("bkt", claim.Name, ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	ba := makeBAForClaim("ba", ns, claim.Name)

	// Cache has Bucket+claim only; live Reader still sees the BA (informer lag).
	cached := newFakeBAFinalizerGCClient(t, claim, bucket)
	live := newFakeBAFinalizerGCClient(t, claim, bucket, ba)
	r := newBAFinalizerGCReconciler(t, cached, live)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, cached, bucket.Name)
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("live Reader BA must block strip when cache index is empty")
	}
}

func TestBucketBAFinalizerGC_stripsAfterClaimRecreatePointsElsewhere(t *testing.T) {
	ns := "ns-ba-fin-recreate"
	oldUID := "aaaaaaaa-bbbb-cccc-dddd-444444444444"
	newUID := "aaaaaaaa-bbbb-cccc-dddd-555555555555"
	oldBucket := makeBoundBucket("old-bkt", "claim", ns, oldUID)
	controllerutil.AddFinalizer(oldBucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	claim := makeHealClaim("claim", ns, newUID, "new-bkt", true, true)
	ba := makeBAForClaim("ba", ns, claim.Name)

	c := newFakeBAFinalizerGCClient(t, claim, oldBucket, ba)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, oldBucket.Name)

	got := getBucket(t, c, oldBucket.Name)
	if controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("old Bucket must drop finalizer when claim now names another Bucket")
	}
}

func TestBucketBAFinalizerGC_keepsWhenClaimRefNil(t *testing.T) {
	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "unbound"},
		Spec:       objectstoragev1alpha1.BucketSpec{DriverName: "csi.vastdata.com"},
	}
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	c := newFakeBAFinalizerGCClient(t, bucket)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, c, bucket.Name)
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("nil Spec.BucketClaim must not strip (cannot prove unreferenced)")
	}
}

func TestBucketBAFinalizerGC_keepsWhenClaimNotFoundButBAExists(t *testing.T) {
	ns := "ns-ba-fin-noclaim"
	uid := "aaaaaaaa-bbbb-cccc-dddd-777777777777"
	bucket := makeBoundBucket("bkt", "claim", ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	ba := makeBAForClaim("ba", ns, "claim")

	c := newFakeBAFinalizerGCClient(t, bucket, ba)
	r := newBAFinalizerGCReconciler(t, c, c)
	reconcileBAFinalizerGC(t, r, bucket.Name)

	got := getBucket(t, c, bucket.Name)
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessOnBucketProtectionFinalizer) {
		t.Fatal("claim NotFound with BA present must keep finalizer")
	}
}

func TestBucketBAFinalizerGC_bucketNotFoundIsOK(t *testing.T) {
	c := newFakeBAFinalizerGCClient(t)
	r := newBAFinalizerGCReconciler(t, c, c)
	if _, err := r.Reconcile(context.Background(), ctrl.Request{
		NamespacedName: types.NamespacedName{Name: "missing"},
	}); err != nil {
		t.Fatalf("NotFound Bucket must be nil error, got %v", err)
	}
}

func TestMapBADeleteToBuckets_fallsBackToClaimNameIndex(t *testing.T) {
	ns := "ns-map-ba"
	uid := "aaaaaaaa-bbbb-cccc-dddd-888888888888"
	bucket := makeBoundBucket("bkt", "claim", ns, uid)
	controllerutil.AddFinalizer(bucket, cosi.BucketAccessOnBucketProtectionFinalizer)
	ba := makeBAForClaim("ba", ns, "claim")
	c := newFakeBAFinalizerGCClient(t, bucket, ba)
	k8s := k8s_client.NewK8sClient(c, zap.NewNop())

	reqs := mapBADeleteToBuckets(k8s)(context.Background(), ba)
	if len(reqs) != 1 || reqs[0].Name != "bkt" {
		t.Fatalf("want enqueue bkt via claim ns/name index, got %#v", reqs)
	}
}

