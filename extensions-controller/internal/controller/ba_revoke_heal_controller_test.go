package controller

import (
	"context"
	"testing"

	"go.uber.org/zap"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

func newFakeRevokeHealClient(t *testing.T, objs ...client.Object) client.Client {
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
		WithIndex(&objectstoragev1alpha1.BucketAccess{}, k8s_client.COSICredentialsSecretNameIndex, func(obj client.Object) []string {
			ba := obj.(*objectstoragev1alpha1.BucketAccess)
			if ba.Spec.CredentialsSecretName == "" {
				return nil
			}
			return []string{ba.Spec.CredentialsSecretName}
		}).
		WithObjects(objs...).
		Build()
}

func newRevokeHealReconciler(t *testing.T, c client.Client) *BucketAccessRevokeHealReconciler {
	t.Helper()
	return &BucketAccessRevokeHealReconciler{
		K8s:    k8s_client.NewK8sClient(c, zap.NewNop()),
		Reader: c, // fake client stands in for APIReader in unit tests
		Events: newTestEventReporter(t),
	}
}

func terminatingBA(name, ns, cred string) *objectstoragev1alpha1.BucketAccess {
	now := metav1.Now()
	return &objectstoragev1alpha1.BucketAccess{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			DeletionTimestamp: &now,
			Finalizers:        []string{cosi.BucketAccessProtectionFinalizer},
		},
		Spec: objectstoragev1alpha1.BucketAccessSpec{
			CredentialsSecretName: cred,
		},
	}
}

func reconcileRevokeHeal(t *testing.T, r *BucketAccessRevokeHealReconciler, ns, name string) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), ctrl.Request{
		NamespacedName: client.ObjectKey{Namespace: ns, Name: name},
	}); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
}

func TestBucketAccessRevokeHeal_stripsWhenSecretGone(t *testing.T) {
	ns := "ns-ba-heal-gone"
	ba := terminatingBA("ba", ns, "creds")
	c := newFakeRevokeHealClient(t, ba)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got)
	if err == nil && controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("BA protection finalizer should be stripped when Secret is gone")
	}
	// Fake client may fully remove the object once the last finalizer is cleared.
}

func TestBucketAccessRevokeHeal_keepsWhenSecretPresent(t *testing.T) {
	ns := "ns-ba-heal-keep"
	ba := terminatingBA("ba", ns, "creds")
	ba.Status.AccessGranted = true
	ba.Status.AccountID = "AKIAEXAMPLEKEY12345"
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	c := newFakeRevokeHealClient(t, ba, sec)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got); err != nil {
		t.Fatalf("get BA: %v", err)
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("BA protection finalizer must stay while credentials Secret exists after grant")
	}
}

func TestBucketAccessRevokeHeal_keepsWhenAccessGrantedEmptyAccountID(t *testing.T) {
	// AccessGranted means sidecar is on revoke; do not delete Secret just
	// because AccountID is empty.
	ns := "ns-ba-heal-granted-empty-acct"
	ba := terminatingBA("ba", ns, "creds")
	ba.Status.AccessGranted = true
	ba.Status.AccountID = ""
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	c := newFakeRevokeHealClient(t, ba, sec)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got); err != nil {
		t.Fatalf("get BA: %v", err)
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("BA protection finalizer must stay when AccessGranted even if AccountID empty")
	}
	secGot := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "creds"}, secGot); err != nil {
		t.Fatalf("credentials Secret must stay for sidecar revoke: %v", err)
	}
}

func TestBucketAccessRevokeHeal_neverGrantedSecretPresent(t *testing.T) {
	// Sidecar Grant-retries on Terminating without AccessGranted; heal must
	// drop Secret + strip when this BA is the sole credentialsSecretName ref.
	ns := "ns-ba-heal-never"
	ba := terminatingBA("ba", ns, "creds")
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	c := newFakeRevokeHealClient(t, ba, sec)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got)
	if err == nil && controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("never-granted Terminating BA should strip protection finalizer")
	}
	secGot := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "creds"}, secGot); err == nil {
		t.Fatal("credentials Secret should be deleted when grant never finished")
	}
}

func TestBucketAccessRevokeHeal_neverGrantedKeepsSharedSecret(t *testing.T) {
	// Two BAs can reuse credentialsSecretName; never-granted heal must not
	// delete a Secret another BA still references.
	ns := "ns-ba-heal-shared"
	ba := terminatingBA("ba-dying", ns, "creds")
	sibling := makeBA("ba-live", ns, "creds", false)
	sibling.Status.AccessGranted = true
	sibling.Status.AccountID = "AKIASIBLINGKEY123456"
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	c := newFakeRevokeHealClient(t, ba, sibling, sec)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba-dying")

	got := &objectstoragev1alpha1.BucketAccess{}
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba-dying"}, got)
	if err == nil && controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("never-granted Terminating BA should strip protection finalizer")
	}
	secGot := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "creds"}, secGot); err != nil {
		t.Fatalf("shared credentials Secret must stay: %v", err)
	}
	live := &objectstoragev1alpha1.BucketAccess{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba-live"}, live); err != nil {
		t.Fatalf("sibling BA: %v", err)
	}
}

func TestBucketAccessRevokeHeal_neverGrantedKeepsNonCOSISecret(t *testing.T) {
	// credentialsSecretName colliding with a plain user Secret must not delete it.
	ns := "ns-ba-heal-plain"
	ba := terminatingBA("ba", ns, "creds")
	plain := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "creds", Namespace: ns},
		Data:       map[string][]byte{"password": []byte("hunter2")},
	}
	c := newFakeRevokeHealClient(t, ba, plain)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got)
	if err == nil && controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("never-granted Terminating BA should strip protection finalizer")
	}
	secGot := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "creds"}, secGot); err != nil {
		t.Fatalf("non-COSI Secret must stay: %v", err)
	}
}

// baAccessGrantedLiveReader simulates informer lag: List and other Gets come
// from the underlying Reader, but Get of this BA reports AccessGranted=true.
type baAccessGrantedLiveReader struct {
	client.Reader
	name, namespace string
}

func (r *baAccessGrantedLiveReader) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if err := r.Reader.Get(ctx, key, obj, opts...); err != nil {
		return err
	}
	if ba, ok := obj.(*objectstoragev1alpha1.BucketAccess); ok && key.Name == r.name && key.Namespace == r.namespace {
		ba.Status.AccessGranted = true
	}
	return nil
}

func TestBucketAccessRevokeHeal_neverGrantedKeepsWhenLiveAccessGranted(t *testing.T) {
	// Cache path saw !AccessGranted; live Reader re-Get shows grant finished —
	// leave Secret + finalizer for sidecar revoke.
	ns := "ns-ba-heal-stale-ungranted"
	ba := terminatingBA("ba", ns, "creds")
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	c := newFakeRevokeHealClient(t, ba, sec)
	r := newRevokeHealReconciler(t, c)
	r.Reader = &baAccessGrantedLiveReader{Reader: c, name: "ba", namespace: ns}
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got); err != nil {
		t.Fatalf("get BA: %v", err)
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("BA protection finalizer must stay when live AccessGranted")
	}
	secGot := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "creds"}, secGot); err != nil {
		t.Fatalf("credentials Secret must stay for sidecar revoke: %v", err)
	}
}

func TestBucketAccessRevokeHeal_ignoresNonDeleting(t *testing.T) {
	ns := "ns-ba-heal-live"
	ba := makeBA("ba", ns, "creds", false)
	ba.Finalizers = []string{cosi.BucketAccessProtectionFinalizer}
	c := newFakeRevokeHealClient(t, ba)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got); err != nil {
		t.Fatalf("get BA: %v", err)
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("must not strip finalizer on non-deleting BA")
	}
}

func TestBucketAccessRevokeHeal_emptyCredName(t *testing.T) {
	ns := "ns-ba-heal-empty"
	ba := terminatingBA("ba", ns, "")
	c := newFakeRevokeHealClient(t, ba)
	r := newRevokeHealReconciler(t, c)
	reconcileRevokeHeal(t, r, ns, "ba")

	got := &objectstoragev1alpha1.BucketAccess{}
	err := c.Get(context.Background(), client.ObjectKey{Namespace: ns, Name: "ba"}, got)
	if err == nil && controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
		t.Fatal("empty credentialsSecretName while deleting should strip BA finalizer")
	}
}

func TestBaNeedsRevokeHeal(t *testing.T) {
	if baNeedsRevokeHeal(makeBA("ba", "ns", "creds", false)) {
		t.Fatal("live BA must not need heal")
	}
	ba := terminatingBA("ba", "ns", "creds")
	if !baNeedsRevokeHeal(ba) {
		t.Fatal("Terminating BA with protection finalizer needs heal")
	}
	ba.Finalizers = nil
	if baNeedsRevokeHeal(ba) {
		t.Fatal("Terminating BA without protection finalizer must not need heal")
	}
}

func TestSetupBucketAccessRevokeHealController(t *testing.T) {
	if err := ensureCosiTestEnv(); err != nil {
		t.Fatalf("envtest: %v", err)
	}
	mgr, err := ctrl.NewManager(cosiTestCfg, ctrl.Options{
		Scheme:  cosiTestScheme,
		Metrics: metricsserver.Options{BindAddress: "0"},
	})
	if err != nil {
		t.Fatalf("manager: %v", err)
	}
	if err := k8s_client.RegisterCOSIIndexes(context.Background(), mgr.GetFieldIndexer()); err != nil {
		t.Fatalf("RegisterCOSIIndexes: %v", err)
	}
	k8s := k8s_client.NewK8sClient(mgr.GetClient(), zap.NewNop())
	if err := SetupBucketAccessRevokeHealController(mgr, k8s, zap.NewNop()); err != nil {
		t.Fatalf("Setup: %v", err)
	}
}
