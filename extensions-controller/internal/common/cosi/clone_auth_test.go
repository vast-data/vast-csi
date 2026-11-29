package cosi

import "testing"

func TestAllowClonesEnabled(t *testing.T) {
	if AllowClonesEnabled(nil) || AllowClonesEnabled(map[string]string{}) {
		t.Fatal("default must be false")
	}
	if AllowClonesEnabled(map[string]string{ParamAllowClones: "false"}) {
		t.Fatal("false must stay false")
	}
	if !AllowClonesEnabled(map[string]string{ParamAllowClones: "true"}) {
		t.Fatal("true must enable")
	}
	if !AllowClonesEnabled(map[string]string{ParamAllowClones: "yes"}) {
		t.Fatal("yes must enable")
	}
}

func TestCloneSourceAuthorized_sameNamespace(t *testing.T) {
	if err := CloneSourceAuthorized("app-a", "app-a", nil); err != nil {
		t.Fatalf("same ns: %v", err)
	}
}

func TestCloneSourceAuthorized_crossNamespaceDenied(t *testing.T) {
	err := CloneSourceAuthorized("ns-a", "ns-b", nil)
	if err == nil {
		t.Fatal("expected deny")
	}
}

func TestCloneSourceAuthorized_shareAllows(t *testing.T) {
	ann := map[string]string{AnnotationShareClonesWith: "ns-b, ns-c"}
	if err := CloneSourceAuthorized("ns-a", "ns-b", ann); err != nil {
		t.Fatalf("share should allow: %v", err)
	}
	if err := CloneSourceAuthorized("ns-a", "ns-d", ann); err == nil {
		t.Fatal("unlisted ns must deny")
	}
}
