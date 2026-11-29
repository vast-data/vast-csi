package cosi

import (
	"fmt"
	"strings"
)

// AllowClonesEnabled reports whether BucketClass/Bucket parameters opt into cloning.
// Missing or empty allow_clones is false (fail closed).
func AllowClonesEnabled(params map[string]string) bool {
	if params == nil {
		return false
	}
	return isTruthy(params[ParamAllowClones])
}

// ShareClonesAllowsNamespace reports whether shareClonesWith lists targetNamespace.
func ShareClonesAllowsNamespace(annotations map[string]string, targetNamespace string) bool {
	if annotations == nil || targetNamespace == "" {
		return false
	}
	raw := annotations[AnnotationShareClonesWith]
	if raw == "" {
		return false
	}
	for _, part := range strings.Split(raw, ",") {
		if strings.TrimSpace(part) == targetNamespace {
			return true
		}
	}
	return false
}

// CloneSourceAuthorized checks same-namespace ownership or an explicit share.
// sourceClaimNamespace is the namespace of the BucketClaim that owns the source Bucket.
func CloneSourceAuthorized(sourceClaimNamespace, requestNamespace string, sourceClaimAnnotations map[string]string) error {
	if sourceClaimNamespace == "" {
		return fmt.Errorf("source Bucket has no BucketClaim namespace")
	}
	if requestNamespace == "" {
		return fmt.Errorf("requesting BucketClaim namespace is empty")
	}
	if sourceClaimNamespace == requestNamespace {
		return nil
	}
	if ShareClonesAllowsNamespace(sourceClaimAnnotations, requestNamespace) {
		return nil
	}
	return fmt.Errorf(
		"source bucket is owned by namespace %q; requesting claim is in %q (set %s on the source BucketClaim to share)",
		sourceClaimNamespace, requestNamespace, AnnotationShareClonesWith,
	)
}

func isTruthy(v string) bool {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "1", "t", "true", "y", "yes", "on":
		return true
	default:
		return false
	}
}
