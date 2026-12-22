# Response headers of every location (nginx.conf).
add_header X-Content-Type-Options nosniff always;
add_header Referrer-Policy strict-origin-when-cross-origin always;
# Scripts only from the app's own files, never inline, and requests only to the app's origin, the identity provider
# and the object store of export downloads (csp-origins.inc). Sign-out posts a form to the identity provider.
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; connect-src 'self' $csp_identity_provider $csp_object_store; form-action 'self' $csp_identity_provider; frame-ancestors 'none'; base-uri 'none'; object-src 'none'" always;
