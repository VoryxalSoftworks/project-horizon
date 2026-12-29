{{- /* The same conventions in every role's chart: names, labels, the environment and the image. */ -}}
{{- define "horizon.role.name" -}}{{ .Release.Name }}-{{ .Chart.Name }}{{- end -}}
{{- define "horizon.role.environment" -}}{{ .Values.global.environment | default "local" }}{{- end -}}
{{- define "horizon.role.selector" -}}
app.kubernetes.io/name: horizon-{{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "horizon.role.labels" -}}
{{ include "horizon.role.selector" . }}
app.kubernetes.io/part-of: horizon
app.kubernetes.io/version: {{ .Values.image.tag | default .Chart.AppVersion | quote }}
horizon.dev/environment: {{ include "horizon.role.environment" . }}
{{- end -}}
{{- /* Deployed environments run the digest built for the commit, never a moving tag. */ -}}
{{- define "horizon.role.image" -}}
{{- $local := has (include "horizon.role.environment" .) (list "local" "ci" "preview") -}}
{{- if .Values.image.digest -}}{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else if $local -}}{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- else -}}{{ required (printf "%s.image.digest is required in a deployed environment" .Chart.Name) .Values.image.digest }}
{{- end -}}
{{- end -}}
