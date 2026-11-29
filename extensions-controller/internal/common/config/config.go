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

package config

import (
	"fmt"
	"reflect"
	"strings"
)

// Config holds all CLI flags and configuration values.
// It is a singleton that should be initialized once during application startup.
// The structure aligns with the Helm values structure in charts/vastcsi/values.yaml
//
// Fields are tagged with component:"<name>" to indicate which subcommand owns
// them.  Display(component) uses this tag to filter the output.
type Config struct {
	// PVC Label Injection Webhook
	//
	// PvcLabelWebhookEnabled is set by the --enable-pvc-label-webhook CLI flag.
	// The Helm chart forwards extensions.replication.webhooks.pvcLabels.enabled.
	PvcLabelWebhookEnabled       bool   `component:"webhook"`
	VSCRValidationWebhookEnabled bool   `component:"webhook"`
	VVRValidationWebhookEnabled  bool   `component:"webhook"`
	WebhookCertPath              string `component:"webhook"`
	WebhookCertName              string `component:"webhook"`
	WebhookCertKey               string `component:"webhook"`
	StorageClassName             string `component:"webhook"`
	StorageClassNameRegex        string `component:"webhook"`
	PVCNameRegex                 string `component:"webhook"`
	CSIDriverName                string `component:"webhook"`
	CSIDriverNameRegex           string `component:"webhook"`

	// Format strings for replication resources
	PVCNameFormat                    string `component:"replication"`
	PVNameFormat                     string `component:"replication"`
	VolumeReplicationNameFormat      string `component:"replication"`
	VolumeGroupReplicationNameFormat string `component:"replication"`

	// SSL verification for VAST REST API calls (replication, webhook, server)
	SSLVerify bool `component:"replication,webhook,server"`

	// ApplyExistingPVCs, when true, injects the storageClass label (and the
	// subsystem label for block StorageClasses) onto all existing PVCs whose
	// backing VAST object is present in the VolumeMapping for that StorageClass.
	// This mirrors what the PVC label webhook does for newly created PVCs, but
	// targets PVCs that were created before the webhook was enabled.
	// Runs on PrimaryStorageClass change
	ApplyExistingPVCs bool `component:"replication"`

	// ExtensionsGRPCBindAddress is the listen address for the VastExtensions gRPC API.
	// Use TCP (e.g. ":9090") for cross-pod access via a Kubernetes Service, or a unix
	// socket path for co-located sidecars in the standalone Helm chart.
	ExtensionsGRPCBindAddress string `component:"server"`

	// ExtensionsGRPCTLS cert material for the gRPC listener (TCP and unix).
	// Defaults match the Helm-mounted Secret keys under ExtensionsGRPCCertPath.
	ExtensionsGRPCCertPath string `component:"server"`
	ExtensionsGRPCCertName string `component:"server"`
	ExtensionsGRPCCertKey  string `component:"server"`

	// Shared manager configuration (always displayed)
	HealthProbeBindAddress string
	MetricsBindAddress     string
	EnableHTTP2            bool
	// DevLogging enables human-readable console logging instead of JSON.
	// Use during development / debugging; leave false in production.
	DevLogging bool
	// MaxConcurrentReconciles is the worker count per controller-runtime controller.
	MaxConcurrentReconciles int
}

// Display prints the configuration in an aligned key-value format.
//
// component filters which fields are shown:
//   - "webhook"     → only fields whose component tag contains "webhook"
//   - "replication" → only fields whose component tag contains "replication"
//   - "server"      → only fields whose component tag contains "server"
//
// The component struct tag may list multiple values separated by commas, e.g.
// `component:"webhook,replication"` — such a field is included
// whenever the requested component matches any of the listed values.
//
// Fields with no component tag are only shown when component is "".
//
// Example output:
//
//   - key:    value
//   - key2:   value2
func (c *Config) Display(component string) string {
	if c == nil {
		return "Config: <nil>"
	}

	v := reflect.ValueOf(c).Elem()
	t := v.Type()

	type fieldInfo struct {
		name  string
		value reflect.Value
	}
	var fields []fieldInfo
	maxKeyLen := 0

	for i := 0; i < t.NumField(); i++ {
		f := t.Field(i)
		if !f.IsExported() {
			continue
		}
		tagVal := f.Tag.Get("component")
		if component != "" {
			// Check whether the requested component appears in the
			// comma-separated tag value.
			found := false
			for _, part := range strings.Split(tagVal, ",") {
				if strings.TrimSpace(part) == component {
					found = true
					break
				}
			}
			if !found {
				continue
			}
		}
		if len(f.Name) > maxKeyLen {
			maxKeyLen = len(f.Name)
		}
		fields = append(fields, fieldInfo{name: f.Name, value: v.Field(i)})
	}

	lines := make([]string, 0, len(fields)+1)
	header := "Configuration:"
	if component != "" {
		header = fmt.Sprintf("Configuration[%s]:", component)
	}
	lines = append(lines, header)
	for _, field := range fields {
		var valueStr string
		switch field.value.Kind() {
		case reflect.String:
			if s := field.value.String(); s == "" {
				valueStr = "-"
			} else {
				valueStr = s
			}
		case reflect.Bool:
			valueStr = fmt.Sprintf("%t", field.value.Bool())
		case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
			valueStr = fmt.Sprintf("%d", field.value.Int())
		case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
			valueStr = fmt.Sprintf("%d", field.value.Uint())
		case reflect.Float32, reflect.Float64:
			valueStr = fmt.Sprintf("%g", field.value.Float())
		case reflect.Slice:
			if field.value.Len() == 0 {
				valueStr = "-"
			} else {
				valueStr = fmt.Sprintf("%v", field.value.Interface())
			}
		default:
			valueStr = fmt.Sprintf("%v", field.value.Interface())
		}
		lines = append(lines, fmt.Sprintf("  - %-*s: %s", maxKeyLen, field.name, valueStr))
	}

	return strings.Join(lines, "\n")
}
