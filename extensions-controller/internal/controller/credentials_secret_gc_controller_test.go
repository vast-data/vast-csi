package controller

import (
	"context"
	"testing"

	"go.uber.org/zap"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

func newFakeGCClient(t *testing.T, objs ...client.Object) client.Client {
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

func newGCReconciler(c client.Client) *CredentialsSecretGCReconciler {
	return &CredentialsSecretGCReconciler{
		K8s:    k8s_client.NewK8sClient(c, zap.NewNop()),
		Reader: c, // fake client stands in for APIReader in unit tests
	}
}

func reconcileGCSecret(t *testing.T, r *CredentialsSecretGCReconciler, ns, name string) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), ctrl.Request{
		NamespacedName: client.ObjectKey{Namespace: ns, Name: name},
	}); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
}

func labeledFlatSecret(name, ns, baUID string) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: ns,
			Labels:    map[string]string{cosi.LabelBucketAccessUID: baUID},
		},
		Data: map[string][]byte{"AWS_ACCESS_KEY_ID": []byte("x")},
	}
}

func labeledFlatCM(name, ns, baUID string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: ns,
			Labels:    map[string]string{cosi.LabelBucketAccessUID: baUID},
		},
		Data: map[string]string{"BUCKET_NAME": "my-bucket"},
	}
}

func TestCredentialsSecretGC_orphanDeleted(t *testing.T) {
	ns := "ns-gc-orphan"
	sec := makeCredSecret("creds", ns, goodBucketInfo)

	c := newFakeGCClient(t, sec)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	_, err := getSecret(t, c, ns, "creds")
	if !apierrors.IsNotFound(err) {
		t.Fatalf("orphan credentials Secret should be deleted, err=%v", err)
	}
}

func TestCredentialsSecretGC_liveBAKeepsSecret(t *testing.T) {
	ns := "ns-gc-live"
	ba := makeBA("ba", ns, "creds", false)
	sec := makeCredSecret("creds", ns, goodBucketInfo)

	c := newFakeGCClient(t, ba, sec)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	if _, err := getSecret(t, c, ns, "creds"); err != nil {
		t.Fatalf("credentials Secret must stay while BA exists: %v", err)
	}
}

func TestCredentialsSecretGC_terminatingBAKeepsSecret(t *testing.T) {
	ns := "ns-gc-terminating"
	ba := terminatingBA("ba", ns, "creds")
	sec := makeCredSecret("creds", ns, goodBucketInfo)

	c := newFakeGCClient(t, ba, sec)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	if _, err := getSecret(t, c, ns, "creds"); err != nil {
		t.Fatalf("credentials Secret must stay while Terminating BA references it: %v", err)
	}
}

func TestCredentialsSecretGC_stuckFinalizerCleared(t *testing.T) {
	ns := "ns-gc-finalizer"
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	sec.Finalizers = []string{cosi.SecretProtectionFinalizer}
	now := metav1.Now()
	sec.DeletionTimestamp = &now

	c := newFakeGCClient(t, sec)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	_, err := getSecret(t, c, ns, "creds")
	if !apierrors.IsNotFound(err) {
		t.Fatalf("Secret with stuck secret-protection should be gone, err=%v", err)
	}
}

func TestCredentialsSecretGC_ignoreFlat(t *testing.T) {
	ns := "ns-gc-flat"
	flat := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "creds-flat",
			Namespace:  ns,
			Finalizers: []string{cosi.SecretProtectionFinalizer},
			Labels:     map[string]string{cosi.LabelBucketAccessUID: "ba-uid"},
		},
		Data: map[string][]byte{"AWS_ACCESS_KEY_ID": []byte("x")},
	}

	c := newFakeGCClient(t, flat)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds-flat")

	if _, err := getSecret(t, c, ns, "creds-flat"); err != nil {
		t.Fatalf("*-flat Secret must not be GC'd as credentials candidate: %v", err)
	}
}

func TestCredentialsSecretGC_deletesOrphanFlatSiblings(t *testing.T) {
	ns := "ns-gc-flat-sib"
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	flatSec := labeledFlatSecret("creds-flat", ns, "ba-uid")
	flatCM := labeledFlatCM("creds-flat", ns, "ba-uid")

	c := newFakeGCClient(t, sec, flatSec, flatCM)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	if _, err := getSecret(t, c, ns, "creds"); !apierrors.IsNotFound(err) {
		t.Fatalf("credentials Secret should be gone, err=%v", err)
	}
	if _, err := getSecret(t, c, ns, "creds-flat"); !apierrors.IsNotFound(err) {
		t.Fatalf("orphan labeled *-flat Secret should be gone, err=%v", err)
	}
	if _, err := getCM(t, c, ns, "creds-flat"); !apierrors.IsNotFound(err) {
		t.Fatalf("orphan labeled *-flat ConfigMap should be gone, err=%v", err)
	}
}

func TestCredentialsSecretGC_skipsUnlabeledNameCollisionFlat(t *testing.T) {
	ns := "ns-gc-flat-collision"
	sec := makeCredSecret("creds", ns, goodBucketInfo)
	// Same name as FlatName(creds) but not a flattener object.
	foreign := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "creds-flat", Namespace: ns},
		Data:       map[string][]byte{"other": []byte("keep")},
	}

	c := newFakeGCClient(t, sec, foreign)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	if _, err := getSecret(t, c, ns, "creds"); !apierrors.IsNotFound(err) {
		t.Fatalf("credentials Secret should be gone, err=%v", err)
	}
	if _, err := getSecret(t, c, ns, "creds-flat"); err != nil {
		t.Fatalf("unlabeled name-collision Secret must be kept: %v", err)
	}
}

func TestCredentialsSecretGC_finalizerOnlyNoBucketInfo(t *testing.T) {
	ns := "ns-gc-fin-only"
	sec := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "creds",
			Namespace:  ns,
			Finalizers: []string{cosi.SecretProtectionFinalizer},
		},
		Data: map[string][]byte{"other": []byte("x")},
	}

	c := newFakeGCClient(t, sec)
	r := newGCReconciler(c)
	reconcileGCSecret(t, r, ns, "creds")

	if _, err := getSecret(t, c, ns, "creds"); !apierrors.IsNotFound(err) {
		t.Fatalf("Secret with only secret-protection should be GC'd, err=%v", err)
	}
}

func TestMapFlatSiblingToCredentials(t *testing.T) {
	reqs := mapFlatSiblingToCredentials(context.Background(), &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "creds-flat",
			Namespace: "ns",
			Labels:    map[string]string{cosi.LabelBucketAccessUID: "uid"},
		},
	})
	if len(reqs) != 1 || reqs[0].Name != "creds" || reqs[0].Namespace != "ns" {
		t.Fatalf("want enqueue creds/ns, got %#v", reqs)
	}
	if reqs := mapFlatSiblingToCredentials(context.Background(), &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "creds", Namespace: "ns"},
	}); len(reqs) != 0 {
		t.Fatalf("non-*-flat name must not enqueue, got %#v", reqs)
	}
}

func TestIsCredentialsSecretCandidate(t *testing.T) {
	withInfo := makeCredSecret("creds", "ns", goodBucketInfo)
	if !cosi.IsCredentialsSecretCandidate(withInfo) {
		t.Fatal("BucketInfo Secret should be candidate")
	}
	withFin := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "creds2",
			Finalizers: []string{cosi.SecretProtectionFinalizer},
		},
	}
	if !cosi.IsCredentialsSecretCandidate(withFin) {
		t.Fatal("secret-protection Secret should be candidate")
	}
	flat := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "creds-flat",
			Finalizers: []string{cosi.SecretProtectionFinalizer},
		},
		Data: map[string][]byte{cosi.BucketInfoKey: []byte("{}")},
	}
	if cosi.IsCredentialsSecretCandidate(flat) {
		t.Fatal("*-flat must not be candidate")
	}
	plain := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "plain"}}
	if cosi.IsCredentialsSecretCandidate(plain) {
		t.Fatal("plain Secret must not be candidate")
	}
	if cosi.IsCredentialsSecretCandidate(nil) {
		t.Fatal("nil must not be candidate")
	}
}

func TestSetupCredentialsSecretGCController(t *testing.T) {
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
	if err := SetupCredentialsSecretGCController(mgr, k8s); err != nil {
		t.Fatalf("Setup: %v", err)
	}
}
