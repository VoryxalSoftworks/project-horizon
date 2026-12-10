{{- define "horizon-api.name" -}}{{ .Release.Name }}{{- end -}}
{{- define "horizon-api.labels" -}}
app.kubernetes.io/name: horizon-api
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Values.image.tag | default .Chart.AppVersion | quote }}
horizon.dev/environment: {{ .Values.environment }}
{{- end -}}
{{- define "horizon-api.image" -}}
{{- if .Values.image.digest -}}{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}{{- end -}}
{{- end -}}
