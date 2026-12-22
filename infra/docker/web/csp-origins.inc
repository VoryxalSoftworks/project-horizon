# The other origins the Content-Security-Policy allows (headers.inc). None in the image, which is built once for
# every environment: the `web` chart mounts its own file here (web.signIn.issuer, web.objectStore.origin).
set $csp_identity_provider "";
set $csp_object_store "";
