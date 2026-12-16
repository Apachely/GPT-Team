# Console Static Cache

Install `deploy/nginx-console-assets-map.conf` once in Nginx's `http` context.
Include `deploy/nginx-console-assets-location.conf` in the application server.
Adjust the loopback upstream only if that installation uses a different port.
Validate with `nginx -t` before a graceful reload.

The location matches only compiled console JavaScript and CSS filenames with an
eight-character content hash. Successful responses can be cached for one year;
errors receive `no-store`. Assets remain publicly readable during an application
maintenance window, but business routes retain their existing maintenance gate.

Requests to these public immutable assets do not forward cookies or credentials.
The response strips session cookies and CSRF tokens and varies only by accepted
content encoding. Do not apply these rules to HTML, API responses, user uploads,
downloads, account data, payment routes, or unversioned static files.

New builds must publish assets before the HTML entry, keep old hashes while old
pages may still refer to them, and never replace a hash-named asset with different
bytes. The application HTML entry must continue to use `no-store`.

This reduces repeat transfers; it cannot remove network latency or prove that
all authenticated pages are fast. Validate cold and warm loading separately.
