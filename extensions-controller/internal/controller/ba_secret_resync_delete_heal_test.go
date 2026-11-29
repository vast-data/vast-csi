package controller

import (
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
)

func makeDeletingBA(name, ns string, deletedAt time.Time, withProtection bool) *objectstoragev1alpha1.BucketAccess {
	ba := &objectstoragev1alpha1.BucketAccess{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			DeletionTimestamp: &metav1.Time{Time: deletedAt},
			Finalizers:        []string{},
		},
		Spec: objectstoragev1alpha1.BucketAccessSpec{
			BucketClaimName:       "claim",
			BucketAccessClassName: "bac",
			CredentialsSecretName: "creds",
			Protocol:              objectstoragev1alpha1.ProtocolS3,
		},
		Status: objectstoragev1alpha1.BucketAccessStatus{
			AccessGranted: true,
			AccountID:     "acct",
		},
	}
	if withProtection {
		controllerutil.AddFinalizer(ba, cosi.BucketAccessProtectionFinalizer)
	}
	return ba
}

func TestBADeleteHeal_wiring(t *testing.T) {
	t.Run("live BA is not poked", func(t *testing.T) {
		ns := "ns-delheal-live"
		ba := makeGrantedBA("ba", ns, "claim", "creds", "acct", true)
		c := newFakeResyncClient(t, ba)
		r := newResyncReconciler(t, c)
		r.Now = func() time.Time { return time.Date(2026, 11, 15, 20, 10, 0, 0, time.UTC) }

		reconcileResync(t, r, ba)
		got := getBA(t, c, ns, "ba")
		if _, ok := got.Annotations[cosi.AnnotationDeleteReconcilePoke]; ok {
			t.Fatal("must not poke live BucketAccess")
		}
	})

	t.Run("terminating BA past grace routes to poke", func(t *testing.T) {
		ns := "ns-delheal-poke"
		deletedAt := time.Date(2026, 11, 15, 20, 0, 0, 0, time.UTC)
		ba := makeDeletingBA("ba", ns, deletedAt, true)
		c := newFakeResyncClient(t, ba)
		now := deletedAt.Add(deleteHealStuckAfter + time.Second)
		r := newResyncReconciler(t, c)
		r.Now = func() time.Time { return now }

		reconcileResync(t, r, ba)
		got := getBA(t, c, ns, "ba")
		if got.Annotations[cosi.AnnotationDeleteReconcilePoke] != now.UTC().Format(time.RFC3339Nano) {
			t.Fatalf("poke=%q, want %q",
				got.Annotations[cosi.AnnotationDeleteReconcilePoke], now.UTC().Format(time.RFC3339Nano))
		}
		if !controllerutil.ContainsFinalizer(got, cosi.BucketAccessProtectionFinalizer) {
			t.Fatal("must not strip stock protection finalizer")
		}
	})
}

func TestClaimReadyOrRenamedPredicate(t *testing.T) {
	p := claimReadyOrRenamed()
	ready := makeClaim("c", "ns", "bucket-a", true)
	notReady := makeClaim("c", "ns", "", false)
	renamed := makeClaim("c", "ns", "bucket-b", true)
	deleting := makeClaim("c", "ns", "bucket-a", true)
	now := metav1.Now()
	deleting.DeletionTimestamp = &now

	if !p.Create(event.CreateEvent{Object: ready}) {
		t.Fatal("want Create true for ready claim")
	}
	if p.Create(event.CreateEvent{Object: notReady}) || p.Create(event.CreateEvent{Object: deleting}) {
		t.Fatal("want Create false for unready or deleting claim")
	}
	if !p.Update(event.UpdateEvent{ObjectOld: notReady, ObjectNew: ready}) {
		t.Fatal("want Update true when BucketReady flips true")
	}
	if !p.Update(event.UpdateEvent{ObjectOld: ready, ObjectNew: renamed}) {
		t.Fatal("want Update true when BucketName changes")
	}
	if p.Update(event.UpdateEvent{ObjectOld: ready, ObjectNew: ready.DeepCopy()}) {
		t.Fatal("want Update false for unchanged ready claim")
	}
	if p.Update(event.UpdateEvent{ObjectOld: ready, ObjectNew: deleting}) {
		t.Fatal("want Update false for deleting claim")
	}
	if p.Delete(event.DeleteEvent{Object: ready}) {
		t.Fatal("want Delete false")
	}
}
