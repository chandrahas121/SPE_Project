{{- define "loopserve.name" -}}loopserve{{- end -}}

{{- define "loopserve.selectorLabels" -}}
app.kubernetes.io/name: {{ include "loopserve.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "loopserve.labels" -}}
{{ include "loopserve.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "loopserve.image" -}}
{{- if not .Values.image.tag -}}
{{- fail "image.tag is required (set it in deploy/env/<env>/values.yaml)" -}}
{{- end -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}

{{/* True when a LoRA adapter is served; such a release must name the adapter's sha256. */}}
{{- define "loopserve.hasAdapter" -}}
{{- if ne .Values.adapter.version "base" -}}
{{- if not (regexMatch "^[0-9a-f]{64}$" .Values.adapter.sha256) -}}
{{- fail (printf "adapter.sha256 must be the 64-hex sha256 of %s/adapter.gguf" .Values.adapter.version) -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/* Locked-down container settings shared by the app's own containers. */}}
{{- define "loopserve.restrictedSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
readOnlyRootFilesystem: true
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end -}}
