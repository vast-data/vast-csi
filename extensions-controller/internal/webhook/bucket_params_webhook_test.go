package webhook

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/logging"
	"go.uber.org/zap"
	admissionv1 "k8s.io/api/admission/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
)

func newBucketParamsInjector(c client.Client) *BucketParamsInjector {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)
	decoder := admission.NewDecoder(scheme)
	return &BucketParamsInjector{
		Client:     c,
		Decoder:    decoder,
		Rainbow:    logging.New(zap.NewNop(), false),
		DriverName: "csi.vastdata.com",
		Recorder:   record.NewFakeRecorder(10),
	}
}

func bucketAdmissionRequest(bucket *objectstoragev1alpha1.Bucket) admission.Request {
	raw, err := json.Marshal(bucket)
	if err != nil {
		panic(err)
	}
	return admission.Request{
		AdmissionRequest: admissionv1.AdmissionRequest{
			Namespace: bucket.Namespace,
			Name:      bucket.Name,
			Object:    runtime.RawExtension{Raw: raw},
		},
	}
}

func TestBucketParamsInjector_claimNotFound(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)
	c := fake.NewClientBuilder().WithScheme(scheme).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "missing-claim",
				Namespace: "default",
			},
			Parameters: map[string]string{"root_export": "/cosi"},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if resp.Allowed {
		t.Fatalf("expected deny when BucketClaim missing, got allowed: %s", resp.AdmissionResponse.Result.Message)
	}
}

func TestBucketParamsInjector_mergeClaimAnnotations_sameNamespaceClone(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	// Same-namespace auth uses BucketClaim ref on source Bucket only — no Claim GET.
	sourceBucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-data"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "prod-claim",
				Namespace: "default",
			},
		},
	}
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "clone-claim",
			Namespace: "default",
			Annotations: map[string]string{
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(sourceBucket, claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "default",
			},
			Parameters: map[string]string{
				"root_export":       "/cosi",
				"view_policy":       "default",
				cosi.ParamAllowClones: "true",
			},
		},
	}

	injector := newBucketParamsInjector(c)
	resp := injector.Handle(context.Background(), bucketAdmissionRequest(bucket))
	if !resp.Allowed {
		t.Fatalf("expected allowed patch, got: %s", resp.AdmissionResponse.Result.Message)
	}
	if len(resp.Patches) == 0 {
		t.Fatal("expected JSON patch")
	}

	mergedJSON, err := json.Marshal(resp.Patches)
	if err != nil {
		t.Fatalf("marshal patches: %v", err)
	}
	if !containsAll(string(mergedJSON), "cosi.vastdata.com~1sourceBucket", "prod-data") {
		t.Fatalf("patch missing clone params: %s", string(mergedJSON))
	}

	recorder, ok := injector.Recorder.(*record.FakeRecorder)
	if !ok {
		t.Fatal("expected FakeRecorder")
	}
	select {
	case ev := <-recorder.Events:
		if !containsAll(ev, cosi.EventReasonBucketCloneAccepted, "prod-data", "default") {
			t.Fatalf("unexpected event: %s", ev)
		}
	default:
		t.Fatal("expected BucketCloneAccepted event")
	}
}

func TestBucketParamsInjector_alreadyMergedCloneNoEvent(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	sourceBucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-data"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "prod-claim",
				Namespace: "default",
			},
		},
	}
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "clone-claim",
			Namespace: "default",
			Annotations: map[string]string{
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(sourceBucket, claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "default",
			},
			Parameters: map[string]string{
				"root_export":               "/cosi",
				cosi.ParamAllowClones:       "true",
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}

	injector := newBucketParamsInjector(c)
	resp := injector.Handle(context.Background(), bucketAdmissionRequest(bucket))
	if !resp.Allowed {
		t.Fatalf("expected allow when params already merged, got: %s", resp.AdmissionResponse.Result.Message)
	}
	if len(resp.Patches) != 0 {
		t.Fatalf("expected no patch on re-admit, got %d", len(resp.Patches))
	}

	recorder := injector.Recorder.(*record.FakeRecorder)
	select {
	case ev := <-recorder.Events:
		t.Fatalf("re-admit must not emit clone event, got: %s", ev)
	default:
	}
}

func TestBucketParamsInjector_crossNamespaceCloneDenied(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	sourceClaim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-claim", Namespace: "ns-a"},
	}
	sourceBucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-data"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "prod-claim",
				Namespace: "ns-a",
			},
		},
	}
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "clone-claim",
			Namespace: "ns-b",
			Annotations: map[string]string{
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(sourceClaim, sourceBucket, claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "ns-b",
			},
			Parameters: map[string]string{
				"root_export":         "/cosi",
				cosi.ParamAllowClones: "true",
			},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if resp.Allowed {
		t.Fatal("expected deny for cross-namespace clone without share")
	}
	if !strings.Contains(resp.AdmissionResponse.Result.Message, "ns-a") {
		t.Fatalf("deny message should mention owner ns: %s", resp.AdmissionResponse.Result.Message)
	}
}

func TestBucketParamsInjector_crossNamespaceCloneWithShare(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	sourceClaim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "prod-claim",
			Namespace: "ns-a",
			Annotations: map[string]string{
				cosi.AnnotationShareClonesWith: "ns-b",
			},
		},
	}
	sourceBucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-data"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "prod-claim",
				Namespace: "ns-a",
			},
		},
	}
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "clone-claim",
			Namespace: "ns-b",
			Annotations: map[string]string{
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(sourceClaim, sourceBucket, claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "ns-b",
			},
			Parameters: map[string]string{
				"root_export":         "/cosi",
				cosi.ParamAllowClones: "true",
			},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if !resp.Allowed {
		t.Fatalf("expected allow with share annotation, got: %s", resp.AdmissionResponse.Result.Message)
	}
}

func TestBucketParamsInjector_sourceBucketInParametersWithoutClaimAnnotation(t *testing.T) {
	// Attacker injects sourceBucket on Bucket.spec.parameters; claim has no annotation.
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	sourceClaim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-claim", Namespace: "ns-a"},
	}
	sourceBucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "prod-data"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "prod-claim",
				Namespace: "ns-a",
			},
		},
	}
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{Name: "clone-claim", Namespace: "ns-b"},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(sourceClaim, sourceBucket, claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "ns-b",
			},
			Parameters: map[string]string{
				"root_export":              "/cosi",
				cosi.ParamAllowClones:      "true",
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if resp.Allowed {
		t.Fatal("expected deny when sourceBucket is only on Bucket parameters (cross-ns, no share)")
	}
	if !strings.Contains(resp.AdmissionResponse.Result.Message, "ns-a") {
		t.Fatalf("deny message should mention owner ns: %s", resp.AdmissionResponse.Result.Message)
	}
}

func TestBucketParamsInjector_clonesDisabledByDefault(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "clone-claim",
			Namespace: "default",
			Annotations: map[string]string{
				cosi.AnnotationSourceBucket: "prod-data",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "clone-claim",
				Namespace: "default",
			},
			Parameters: map[string]string{"root_export": "/cosi"},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if resp.Allowed {
		t.Fatal("expected deny when allow_clones unset")
	}
	if !strings.Contains(resp.AdmissionResponse.Result.Message, cosi.ParamAllowClones) {
		t.Fatalf("deny should mention allow_clones: %s", resp.AdmissionResponse.Result.Message)
	}
}

func TestBucketParamsInjector_incompleteCloneStillMerged(t *testing.T) {
	// Mutation webhook does not validate orphan clone flags; CreateBucket validates later.
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)

	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "bad-clone",
			Namespace: "default",
			Annotations: map[string]string{
				"cosi.vastdata.com/blockingClones": "true",
			},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(claim).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			DriverName: "csi.vastdata.com",
			BucketClaim: &corev1.ObjectReference{
				Name:      "bad-clone",
				Namespace: "default",
			},
			Parameters: map[string]string{"root_export": "/cosi"},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if !resp.Allowed {
		t.Fatalf("mutation webhook must allow incomplete clone params, got: %s", resp.AdmissionResponse.Result.Message)
	}
	if len(resp.Patches) == 0 {
		t.Fatal("expected JSON patch merging blockingClones")
	}
}

func TestBucketParamsInjector_noDriverNameSkipped(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)
	c := fake.NewClientBuilder().WithScheme(scheme).Build()

	bucket := &objectstoragev1alpha1.Bucket{
		ObjectMeta: metav1.ObjectMeta{Name: "bc-uid"},
		Spec: objectstoragev1alpha1.BucketSpec{
			BucketClassName: "some-class",
			Parameters:      map[string]string{"root_export": "/cosi"},
		},
	}

	resp := newBucketParamsInjector(c).Handle(context.Background(), bucketAdmissionRequest(bucket))
	if !resp.Allowed {
		t.Fatalf("expected allow when DriverName empty, got: %s", resp.AdmissionResponse.Result.Message)
	}
	if len(resp.Patches) != 0 {
		t.Fatal("expected no patch when DriverName empty")
	}
}

func TestBucketParamsInjector_decodeError(t *testing.T) {
	scheme := runtime.NewScheme()
	_ = objectstoragev1alpha1.AddToScheme(scheme)
	c := fake.NewClientBuilder().WithScheme(scheme).Build()

	resp := newBucketParamsInjector(c).Handle(context.Background(), admission.Request{
		AdmissionRequest: admissionv1.AdmissionRequest{
			Namespace: "default",
			Object:    runtime.RawExtension{Raw: []byte(`{not-json`)},
		},
	})
	if resp.Allowed {
		t.Fatal("expected Errored on decode failure, got Allowed")
	}
}

func containsAll(s string, parts ...string) bool {
	for _, p := range parts {
		if !strings.Contains(s, p) {
			return false
		}
	}
	return true
}
