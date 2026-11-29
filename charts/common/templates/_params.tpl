{{/*
Parameter serializers for StorageClass / SnapshotClass / BucketClass maps.
*/}}

{{/*
Decimal string for class parameters. YAML unquoted numbers are float64 in Helm;
toString/quote then emit scientific notation (1e+06, 2.147483647e+09).
Integral floats → %.0f; non-integral floats keep toString.
*/}}
{{- define "vast.common.params.decimalString" -}}
{{- if kindIs "float64" . -}}
{{- if eq (floor .) . -}}
{{- printf "%.0f" . -}}
{{- else -}}
{{- . | toString -}}
{{- end -}}
{{- else -}}
{{- . | toString -}}
{{- end -}}
{{- end -}}

{{- define "vast.common.params.keyValue" -}}
{{- range $key, $value := .values }}
  {{- if or (kindIs "int" $value) (kindIs "int64" $value) (kindIs "float64" $value) }}
  {{- if $value }}
{{ $key }}: {{ include "vast.common.params.decimalString" $value | quote }}
  {{- end }}
  {{- else if and $value (ne $value (quote "")) }}
{{ $key }}: {{ $value }}
  {{- end }}
{{- end }}
{{- end -}}

{{- define "vast.common.params.bool" -}}
{{- range $key, $value := .values }}
  {{- if kindIs "bool" $value }}
    {{- if $value }}
{{ $key }}: "true"
    {{- else }}
{{ $key }}: "false"
    {{- end }}
  {{- else }}
    {{- $normalized := trimAll "\"" (toString $value) | lower }}
    {{- if or (eq $normalized "true") (eq $normalized "1") (eq $normalized "on") }}
{{ $key }}: "true"
    {{- else if or (eq $normalized "false") (eq $normalized "0") (eq $normalized "off") }}
{{ $key }}: "false"
    {{- end }}
  {{- end }}
{{- end }}
{{- end -}}

{{- define "vast.common.params.json" -}}
{{- if or (kindIs "map" .value) (kindIs "slice" .value) }}
{{ .key }}: {{ .value | toJson | quote }}
{{- else }}
{{- fail (printf "Invalid format. Expected a map or array for JSON serialization but got:\n%s" (toYaml .value)) }}
{{- end }}
{{- end -}}
