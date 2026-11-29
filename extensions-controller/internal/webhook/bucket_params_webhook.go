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

package webhook

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"

	"github.com/vast-data/vast-csi/extensions-controller/internal/common/cosi"
	"github.com/vast-data/vast-csi/extensions-controller/internal/common/logging"
	"go.uber.org/zap"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
	objectstoragev1alpha1 "sigs.k8s.io/container-object-storage-interface/client/apis/objectstorage/v1alpha1"
)

const bucketParamsWebhookPath = "/mutate-bucket-parameters"

// BucketParamsInjector merges BucketClaim cosi.vastdata.com/* annotations into Bucket.spec.parameters.
// When sourceBucket is set, it also enforces allow_clones and source ownership before merging.
type BucketParamsInjector struct {
	Client     client.Client
	Decoder    admission.Decoder
	Rainbow    *logging.RainbowLogger
	DriverName string
	Recorder   record.EventRecorder
}

func (b *BucketParamsInjector) Handle(ctx context.Context, req admission.Request) admission.Response {
	log := b.Rainbow.For("bucket", req.Namespace+"/"+req.Name)

	bucket := &objectstoragev1alpha1.Bucket{}
	if err := b.Decoder.Decode(req, bucket); err != nil {
		log.Error("failed to decode Bucket", zap.Error(err))
		return admission.Errored(http.StatusBadRequest, err)
	}

	if bucket.Spec.DriverName == "" {
		return admission.Allowed("no driverName")
	}
	if bucket.Spec.DriverName != b.DriverName {
		return admission.Allowed("not a VAST COSI bucket")
	}

	if bucket.Spec.BucketClaim == nil {
		return admission.Allowed("no bucketClaim reference")
	}

	claim := &objectstoragev1alpha1.BucketClaim{}
	claimKey := types.NamespacedName{
		Namespace: bucket.Spec.BucketClaim.Namespace,
		Name:      bucket.Spec.BucketClaim.Name,
	}
	if claimKey.Namespace == "" {
		claimKey.Namespace = req.Namespace
	}
	if err := b.Client.Get(ctx, claimKey, claim); err != nil {
		if apierrors.IsNotFound(err) {
			return admission.Denied(fmt.Sprintf("BucketClaim %q not found", claimKey))
		}
		log.Error("failed to get BucketClaim", zap.String("claim", claimKey.String()), zap.Error(err))
		return admission.Errored(http.StatusInternalServerError, err)
	}

	claimParams := cosi.ParamsFromClaimAnnotations(claim.GetAnnotations())
	// Authorize clones from claim annotations OR from Bucket.spec.parameters already
	// on the object (blocks create/update that inject sourceBucket without a claim annotation).
	sourceBucket := claimParams[cosi.AnnotationSourceBucket]
	if sourceBucket == "" && bucket.Spec.Parameters != nil {
		sourceBucket = bucket.Spec.Parameters[cosi.AnnotationSourceBucket]
	}
	if sourceBucket != "" {
		if err := b.authorizeClone(ctx, bucket, claim, sourceBucket); err != nil {
			log.Info("clone denied", zap.String("sourceBucket", sourceBucket), zap.Error(err))
			return admission.Denied(err.Error())
		}
	}

	if len(claimParams) == 0 {
		return admission.Allowed("no cosi claim parameters")
	}

	merged := cosi.MergeParameters(bucket.Spec.Parameters, claimParams)
	if maps.Equal(bucket.Spec.Parameters, merged) {
		return admission.Allowed("parameters unchanged")
	}

	// Event only when we actually patch — re-admits of already-merged Buckets stay quiet.
	if sourceBucket != "" {
		b.Recorder.Eventf(
			bucket,
			corev1.EventTypeNormal,
			cosi.EventReasonBucketCloneAccepted,
			"cloning source bucket %q requested by namespace %q",
			sourceBucket,
			claim.Namespace,
		)
	}

	bucket.Spec.Parameters = merged
	modified, err := json.Marshal(bucket)
	if err != nil {
		log.Error("failed to marshal Bucket", zap.Error(err))
		return admission.Errored(http.StatusInternalServerError, err)
	}

	return admission.PatchResponseFromRaw(req.Object.Raw, modified)
}

// authorizeClone enforces BucketClass allow_clones and source BucketClaim ownership/share.
func (b *BucketParamsInjector) authorizeClone(
	ctx context.Context,
	bucket *objectstoragev1alpha1.Bucket,
	claim *objectstoragev1alpha1.BucketClaim,
	sourceBucketName string,
) error {
	if !cosi.AllowClonesEnabled(bucket.Spec.Parameters) {
		return fmt.Errorf(
			"bucket clones are disabled on this BucketClass (set parameter %s=true to allow)",
			cosi.ParamAllowClones,
		)
	}

	sourceBucket := &objectstoragev1alpha1.Bucket{}
	if err := b.Client.Get(ctx, types.NamespacedName{Name: sourceBucketName}, sourceBucket); err != nil {
		if apierrors.IsNotFound(err) {
			return fmt.Errorf(
				"sourceBucket %q does not match a known Bucket (only driver-provisioned buckets can be cloned)",
				sourceBucketName,
			)
		}
		return fmt.Errorf("failed to get source Bucket %q: %w", sourceBucketName, err)
	}
	if sourceBucket.Spec.DriverName != b.DriverName {
		return fmt.Errorf("sourceBucket %q is not a VAST COSI bucket", sourceBucketName)
	}
	if sourceBucket.Spec.BucketClaim == nil {
		return fmt.Errorf("sourceBucket %q has no BucketClaim reference", sourceBucketName)
	}

	sourceClaimNS := sourceBucket.Spec.BucketClaim.Namespace
	sourceClaimName := sourceBucket.Spec.BucketClaim.Name
	if sourceClaimNS == "" || sourceClaimName == "" {
		return fmt.Errorf("sourceBucket %q BucketClaim reference is incomplete", sourceBucketName)
	}

	// Same-namespace clones need no share annotation — skip the Claim GET.
	if sourceClaimNS == claim.Namespace {
		return nil
	}

	sourceClaim := &objectstoragev1alpha1.BucketClaim{}
	if err := b.Client.Get(ctx, types.NamespacedName{Namespace: sourceClaimNS, Name: sourceClaimName}, sourceClaim); err != nil {
		if apierrors.IsNotFound(err) {
			return fmt.Errorf("source BucketClaim %s/%s not found", sourceClaimNS, sourceClaimName)
		}
		return fmt.Errorf("failed to get source BucketClaim: %w", err)
	}

	return cosi.CloneSourceAuthorized(sourceClaimNS, claim.Namespace, sourceClaim.GetAnnotations())
}

// SetupBucketParamsWebhook registers the Bucket parameter merge webhook.
// driverName must match Bucket.spec.driverName (pass via --csi-driver-name).
func SetupBucketParamsWebhook(mgr ctrl.Manager, rainbow *logging.RainbowLogger, driverName string) error {
	decoder := admission.NewDecoder(mgr.GetScheme())
	mgr.GetWebhookServer().Register(bucketParamsWebhookPath, &admission.Webhook{
		Handler: &BucketParamsInjector{
			Client:     mgr.GetClient(),
			Decoder:    decoder,
			Rainbow:    rainbow,
			DriverName: driverName,
			Recorder:   mgr.GetEventRecorderFor("bucket-params-injector"),
		},
	})
	return nil
}
