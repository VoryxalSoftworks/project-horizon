# The headers of /excel/ besides its Content-Security-Policy (nginx.conf): the same as headers.inc has.
add_header X-Content-Type-Options nosniff always;
add_header Referrer-Policy strict-origin-when-cross-origin always;
