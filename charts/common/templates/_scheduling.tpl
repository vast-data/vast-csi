{{/*
Pod scheduling helpers shared by public helm charts and operator CRD charts.

Pass a scheduling *section* (controller / extensions / …) that has:

  runOnMaster       bool
  runOnControlPlane bool
  nodeSelector      map   (optional)
  tolerations       list  (optional)

When runOnMaster or runOnControlPlane is set, standard Exists/NoSchedule
tolerations for control-plane and master roles are prepended (additive).

Preferred call site (emits both keys; use `| nindent N`):

  {{- include "vast.common.scheduling.fromSection" .Values.controller | nindent 6 }}

Building blocks `nodeSelector` / `tolerations` remain for rare one-off use.
*/}}

{{- define "vast.common.scheduling.nodeSelector" -}}
{{- $ns := merge (dict) (.nodeSelector | default dict) -}}
{{- if .runOnMaster -}}
{{- $_ := set $ns "node-role.kubernetes.io/master" "" -}}
{{- end -}}
{{- if .runOnControlPlane -}}
{{- $_ := set $ns "node-role.kubernetes.io/control-plane" "" -}}
{{- end -}}
{{- toYaml $ns -}}
{{- end -}}

{{- define "vast.common.scheduling.tolerations" -}}
{{- $t := .tolerations | default list -}}
{{- if or .runOnControlPlane .runOnMaster -}}
{{- $auto := list
  (dict "key" "node-role.kubernetes.io/control-plane" "operator" "Exists" "effect" "NoSchedule")
  (dict "key" "node-role.kubernetes.io/master" "operator" "Exists" "effect" "NoSchedule")
-}}
{{- $t = concat $auto $t -}}
{{- end -}}
{{- toYaml $t -}}
{{- end -}}

{{- define "vast.common.scheduling.fromSection" -}}
nodeSelector:
{{- include "vast.common.scheduling.nodeSelector" . | nindent 2 }}
tolerations:
{{- include "vast.common.scheduling.tolerations" . | nindent 2 }}
{{- end -}}
