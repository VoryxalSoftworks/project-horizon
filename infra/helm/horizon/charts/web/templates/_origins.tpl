{{- /* Origins for the Content-Security-Policy. Only scheme://host[:port]: anything else could widen the policy. */ -}}
{{- define "horizon.web.issuerOrigin" -}}
{{- with .Values.signIn.issuer -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$" .) -}}
{{- fail (printf "web.signIn.issuer must be the realm's http(s) address, not %q" .) -}}
{{- end -}}
{{- regexFind "^https?://[^/]+" . -}}
{{- end -}}
{{- end -}}
{{- define "horizon.web.objectStoreOrigin" -}}
{{- with .Values.objectStore.origin -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9.-]+(:[0-9]+)?$" .) -}}
{{- fail (printf "web.objectStore.origin must be scheme://host[:port] without a path, not %q" .) -}}
{{- end -}}
{{- . -}}
{{- end -}}
{{- end -}}
