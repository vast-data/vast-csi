package controller

import (
	"context"
	"testing"
	"time"

	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/events"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/k8s_client"
)

func newObservedEventReporter(t *testing.T) (*events.EventReporter, *observer.ObservedLogs) {
	t.Helper()
	core, logs := observer.New(zap.InfoLevel)
	reporter, err := events.NewEventReporter([]events.RecorderOption{
		events.WithLogRecorder(zap.New(core)),
	})
	if err != nil {
		t.Fatalf("event reporter: %v", err)
	}
	return reporter, logs
}

func makeDeletingClaim(name, ns string, deletedAt time.Time, withProtection bool) *objectstoragev1alpha1.BucketClaim {
	claim := &objectstoragev1alpha1.BucketClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			DeletionTimestamp: &metav1.Time{Time: deletedAt},
			Finalizers:        []string{},
		},
		Spec: objectstoragev1alpha1.BucketClaimSpec{
			BucketClassName: "vastdata-bucket",
			Protocols:       []objectstoragev1alpha1.Protocol{objectstoragev1alpha1.ProtocolS3},
		},
		Status: objectstoragev1alpha1.BucketClaimStatus{
			BucketReady: true,
			BucketName:  "vastdata-bucket-x",
		},
	}
	if withProtection {
		controllerutil.AddFinalizer(claim, cosi.BucketClaimProtectionFinalizer)
	}
	return claim
}

func TestPokeStuckDelete_withoutProtectionFinalizer_noop(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	claim := makeDeletingClaim("c", "ns-nofin", deletedAt, false)
	claim.Finalizers = []string{"example.com/unrelated"}
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return deletedAt.Add(2 * time.Minute) },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	if res.RequeueAfter != 0 {
		t.Fatalf("expected no requeue, got %#v", res)
	}
	got := getClaim(t, c, "ns-nofin", "c")
	if _, ok := got.Annotations[cosi.AnnotationDeleteReconcilePoke]; ok {
		t.Fatal("must not poke when protection finalizer already gone")
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_withinGrace_requeuesWithoutPoke(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	claim := makeDeletingClaim("c", "ns-grace", deletedAt, true)
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return deletedAt.Add(10 * time.Second) },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	want := deleteHealStuckAfter - 10*time.Second
	if res.RequeueAfter != want {
		t.Fatalf("RequeueAfter=%v, want %v", res.RequeueAfter, want)
	}
	got := getClaim(t, c, "ns-grace", "c")
	if _, ok := got.Annotations[cosi.AnnotationDeleteReconcilePoke]; ok {
		t.Fatal("must not poke during grace window")
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketClaimProtectionFinalizer) {
		t.Fatal("must not strip stock protection finalizer")
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events during grace, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_pastGrace_pokesAndEmitsSingleEvent(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	claim := makeDeletingClaim("c", "ns-poke", deletedAt, true)
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)
	now := deletedAt.Add(deleteHealStuckAfter + time.Second)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return now },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	if res.RequeueAfter != deleteHealPokeInterval {
		t.Fatalf("RequeueAfter=%v, want %v", res.RequeueAfter, deleteHealPokeInterval)
	}
	got := getClaim(t, c, "ns-poke", "c")
	if got.Annotations[cosi.AnnotationDeleteReconcilePoke] != now.UTC().Format(time.RFC3339Nano) {
		t.Fatalf("poke=%q, want %q", got.Annotations[cosi.AnnotationDeleteReconcilePoke], now.UTC().Format(time.RFC3339Nano))
	}
	if !controllerutil.ContainsFinalizer(got, cosi.BucketClaimProtectionFinalizer) {
		t.Fatal("must not strip stock protection finalizer")
	}
	if logs.Len() != 1 {
		t.Fatalf("expected 1 event on first poke, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_recentPoke_skipsUntilInterval(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	pokeAt := deletedAt.Add(deleteHealStuckAfter)
	claim := makeDeletingClaim("c", "ns-debounce", deletedAt, true)
	claim.Annotations = map[string]string{
		cosi.AnnotationDeleteReconcilePoke: pokeAt.UTC().Format(time.RFC3339Nano),
	}
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return pokeAt.Add(5 * time.Second) },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	want := deleteHealPokeInterval - 5*time.Second
	if res.RequeueAfter != want {
		t.Fatalf("RequeueAfter=%v, want %v", res.RequeueAfter, want)
	}
	got := getClaim(t, c, "ns-debounce", "c")
	if got.Annotations[cosi.AnnotationDeleteReconcilePoke] != pokeAt.UTC().Format(time.RFC3339Nano) {
		t.Fatal("must not rewrite poke annotation before interval")
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events during debounce, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_stalePoke_repokesWithoutSecondEvent(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	oldPoke := deletedAt.Add(deleteHealStuckAfter)
	claim := makeDeletingClaim("c", "ns-repoke", deletedAt, true)
	claim.Annotations = map[string]string{
		cosi.AnnotationDeleteReconcilePoke: oldPoke.UTC().Format(time.RFC3339Nano),
	}
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)
	now := oldPoke.Add(deleteHealPokeInterval + time.Second)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return now },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	if res.RequeueAfter != deleteHealPokeInterval {
		t.Fatalf("RequeueAfter=%v, want %v", res.RequeueAfter, deleteHealPokeInterval)
	}
	got := getClaim(t, c, "ns-repoke", "c")
	if got.Annotations[cosi.AnnotationDeleteReconcilePoke] != now.UTC().Format(time.RFC3339Nano) {
		t.Fatalf("expected re-poke at %q, got %q",
			now.UTC().Format(time.RFC3339Nano), got.Annotations[cosi.AnnotationDeleteReconcilePoke])
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events on re-poke, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_malformedPoke_overwritesWithoutEvent(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	claim := makeDeletingClaim("c", "ns-badts", deletedAt, true)
	claim.Annotations = map[string]string{
		cosi.AnnotationDeleteReconcilePoke: "not-a-timestamp",
	}
	c := newFakeHealClient(t, claim)
	ev, logs := newObservedEventReporter(t)
	now := deletedAt.Add(deleteHealStuckAfter + time.Second)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return now },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("pokeStuckDelete: %v", err)
	}
	if res.RequeueAfter != deleteHealPokeInterval {
		t.Fatalf("RequeueAfter=%v, want %v", res.RequeueAfter, deleteHealPokeInterval)
	}
	got := getClaim(t, c, "ns-badts", "c")
	if got.Annotations[cosi.AnnotationDeleteReconcilePoke] != now.UTC().Format(time.RFC3339Nano) {
		t.Fatalf("expected overwrite with %q, got %q",
			now.UTC().Format(time.RFC3339Nano), got.Annotations[cosi.AnnotationDeleteReconcilePoke])
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events when poke annotation already present, got %d", logs.Len())
	}
}

func TestPokeStuckDelete_notFoundDuringPatch_noop(t *testing.T) {
	deletedAt := time.Date(2026, 11, 20, 5, 50, 0, 0, time.UTC)
	// Object not stored in fake client → simulates sidecar finishing delete
	// between Get and SetAnnotationAndUpdate.
	claim := makeDeletingClaim("gone", "ns-race", deletedAt, true)
	c := newFakeHealClient(t)
	ev, logs := newObservedEventReporter(t)

	res, err := pokeStuckDelete(context.Background(), k8s_client.NewK8sClient(c, zap.NewNop()), ev,
		func() time.Time { return deletedAt.Add(deleteHealStuckAfter + time.Second) },
		claim, "BucketClaim", eventReasonBCDeleteReconcilePoke, cosi.BucketClaimProtectionFinalizer)
	if err != nil {
		t.Fatalf("expected nil error on NotFound race, got %v", err)
	}
	if res.RequeueAfter != 0 {
		t.Fatalf("expected no requeue on NotFound race, got %#v", res)
	}
	if logs.Len() != 0 {
		t.Fatalf("expected 0 events on NotFound race, got %d", logs.Len())
	}
}
