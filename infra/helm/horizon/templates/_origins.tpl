{{- /* Origins for a Content-Security-Policy. Only scheme://host[:port]: anything else could widen the policy.
Shared by the roles that serve pages (web, console): templates are global to a release. */ -}}
{{- /* The origin of a realm's address. Takes `value`, and `name` for the message. */ -}}
{{- define "horizon.origin.ofIssuer" -}}
{{- with .value -}}
{{- if not (regexMatch "^https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$" .) -}}
{{- fail (printf "%s must be the realm's http(s) address, not %q" $.name .) -}}
{{- end -}}
{{- regexFind "^https?://[^/]+" . -}}
{{- end -}}
{{- end -}}
