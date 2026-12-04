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
