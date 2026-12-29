{{- /* The object store's origin for the Content-Security-Policy; the identity provider's is horizon.origin.ofIssuer. Only
scheme://host[:port]: anything else could widen the policy. */ -}}
{{- define "horizon.web.objectStoreOrigin" -}}
{{- with .Values.objectStore.origin -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9.-]+(:[0-9]+)?$" .) -}}
{{- fail (printf "web.objectStore.origin must be scheme://host[:port] without a path, not %q" .) -}}
{{- end -}}
{{- . -}}
{{- end -}}
{{- end -}}
