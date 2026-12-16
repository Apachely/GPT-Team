# Signed Online Updates

The web application uses `RELEASE_UPDATE_SOCKET=/run/team-update/control.sock`.
Only a super-admin session with CSRF protection can check or request updates.
The application container must never receive the Docker socket or the Gitee token.
The old `/admin/updates/*` endpoints remain retired.

## Host Setup

Install `deploy/release_agent.py` and `deploy/release_trust.py` into a root-owned
directory outside the application image. Run the agent under a dedicated systemd
service with a root-readable JSON configuration containing `root`, `socket`,
`public_key`, and, for a private repository, `token`.

The deployment root contains `.env`, `data/`, `incoming/`, `releases/`,
`backups/`, `evidence/` and `deployment.json`. The last file contains the current
`image`, `source`, `container` and semantic `version`.

Install `deploy/release-agent-docker.conf` as a systemd drop-in for this service.
It creates a private, writable Docker CLI state directory outside `/root`, while
preserving `ProtectHome=true` and `ProtectSystem=strict`. Install the Buildx plugin
system-wide, not inside a protected user's home. Do not copy a user's Docker
credentials into this state directory merely to make a public image build work.
Reload systemd and restart only the updater while no update job is active.

Release preflight must run the actual `docker build -t IMAGE SOURCE` command
under the updater's service restrictions and environment, not only from a root
shell. A successful `docker build --help` exit code alone is insufficient: an
unavailable plugin can return Docker's general help without supporting `--tag`.
Keep build-only checks separate from applying a release to production.

Nginx must return 503 while `/run/team-update/maintenance` exists. This prevents
orders and callbacks from writing during migration and rollback. The loopback
readiness endpoint must remain accessible to the updater.

Include `deploy/nginx-update-status.conf` inside the HTTPS server after adapting
its maintenance marker path and loopback upstream to the existing deployment.
While maintenance is active, this exact status URL returns a non-cacheable 503
JSON marker instead of the generic HTML maintenance page. It discloses no job,
version, token, or operator information. Normal status reads still pass through
the application's super-admin authentication; check/apply stay unchanged and
blocked during maintenance. Never proxy the privileged updater socket publicly.
Validate `nginx -t` before a graceful reload; no application restart is needed.

### Restricted Network Transport

Direct Gitee HTTPS remains the default. A host that cannot reach Gitee directly
may set `gitee_tunnel_port` to an integer from 1024 to 65535 in the root-owned
release-agent configuration. This changes only the updater's TCP destination to
`127.0.0.1:<port>`; URLs, HTTP Host, TLS SNI, certificate/hostname verification,
repository restrictions and release signature verification remain unchanged.
Ambient HTTP proxies are ignored in this mode, and a failed tunnel fails closed
without trying an alternate download source.
Read-only requests retry a transient timeout, connection failure, or temporary
DNS failure at most twice, with a short backoff. Certificate, HTTP authorization,
redirect, payload and signature failures are not retried.

For a host with unreliable DNS or unreachable regional Gitee endpoints,
`gitee_connect_addresses` may map `gitee.com` and/or `foruda.gitee.com` to
operator-verified public IP addresses. This mode preserves the original TLS
hostnames, certificate checks, repository restrictions and credential-free CDN
handoff. It cannot be combined with tunnel mode and ignores ambient proxies.
Never populate these routes from release metadata. Revalidate them when the
provider changes endpoints; this does not change system-wide DNS.

The operator must provide a persistent loopback-only forwarder to `gitee.com:443`.
For SSH, use a dedicated key held only on the forwarding host, a pinned server
host key, and a forwarding-only relay account restricted to the test host's IP
and the single destination. Disable shell access, password authentication, reverse
forwarding, agent forwarding and PTY allocation. The application and production
updater do not need this configuration when direct HTTPS works.
If the relay's resolver is unreliable, restrict both SSH authorization layers to
independently resolved, TLS-verified Gitee IPs and forward to one of those IPs.
Keep the original `gitee.com` TLS hostname. This is an operator-managed route:
revalidate endpoints when Gitee changes addresses, and retain the previous
forwarder and SSH configuration for rollback.

Order the updater after the forwarder with a systemd drop-in, and verify service
restart/reconnect behavior. Do not alter global DNS, disable certificate checks,
expose an open proxy, or replace Gitee URLs with an untrusted mirror.
To remove this mode, first verify direct access, remove `gitee_tunnel_port` and
the updater drop-in, restart the updater, then disable the forwarder and revoke
its dedicated relay key/account.

## Publishing

1. Generate a signing key once using `python scripts/sign_release.py --init-key
   --key PATH_OUTSIDE_REPOSITORY`. Install its printed public key on the host.
   Retain an offline copy of the private key. Never upload it to Gitee or the server.
2. Set a strictly newer stable version consistently in `app/__init__.py`,
   `.release.json`, and `frontend/package.json`. Rebuild the frontend and regenerate
   the release manifest. Run the release tests and the credential scan.
3. Run `python scripts/sign_release.py --key PATH_OUTSIDE_REPOSITORY --output
   OUTPUT_DIRECTORY`.
4. Publish a stable release in `heimao666/team-manage-platform` with the same tag
   version, attaching `team-manage.tar.gz` and `team-manage-release.json`.
5. In the admin console open the sidebar version dialog, check, then confirm
   Backup and Update. Merely pushing main or adding a tag is not a deployable release.

## Recovery And Boundaries

The agent verifies the signature, repository, version, digest, size and archive
paths. It builds before downtime, stops writes, copies the full data directory,
checks the database backup, launches the candidate and checks readiness and version.
Failure restores the old data and container before reopening access.

An operator may explicitly disable automatic update snapshots with the strict
JSON boolean `"backup_enabled": false` in the root-owned host-agent configuration.
The default remains `true`. Restart only the updater while no update is running;
normal application updates do not replace this host configuration. Disabled mode
does not copy data or environment files, does not create or prune backup directories,
and reports `backup_policy.enabled=false` with `keep=0`. Disk preflight still
reserves 2 GiB before and after building, but excludes the three-times-data allowance.
This reserve is a minimum check, not a prediction of the next image's build size.

In disabled mode, download or build failures leave the old service and data intact.
A failure before the candidate can start may restart the old service. Once the
candidate may have accessed live data, a failed health check stops it, preserves
its container and the existing data directory, and leaves maintenance active with
`recovery_required`. It must not replace data, delete the failed container, or
automatically launch older code against a potentially migrated database.
Disabling snapshots does not guarantee that a failed candidate left data unchanged,
and existing external backup policies are not changed by this switch.

Logs and durable job records remain in `evidence/`; backups and previous containers
are retained for operator review. After a successful update, the agent retains
the latest two of its own successful update backups (`backup_keep`, integer 2-10).
Only exact job-ID directories with a valid ownership marker are eligible.
Manual/legacy snapshots, failed updates and recovery evidence are not removed.
An active or recovery-required job blocks pruning; the retained databases must
pass integrity checks before any older managed backup is removed.
Cleanup failures become warnings and never roll back an already reopened service.
This policy does not prune Docker images, previous containers or build caches.
An interrupted agent marks the job `recovery_required` and blocks further updates.
An operator must inspect state and backups before reopening access.

Progress and byte counts are persisted with the job. Downloads and backup copies
report measured bytes; the overall percentage is a phase-weighted estimate, not
an elapsed-time simulation. Building may stay at 30% until the build completes,
and 100% is reserved for a successfully checked deployment. Reconnecting clients
read the stored value instead of restarting an animation.
If the application is unavailable during the final switch, the dialog labels
the last confirmed progress as stale and automatically retries. It recognizes
maintenance only from the explicit 503 marker, not from an arbitrary network
error. Two minutes without status raises a warning rather than inventing failure
or success; it never resubmits the update. This is not an independent live
progress feed while the application is stopped.

Seat overview and redemption-status SSE subscriptions close when the host
maintenance marker appears. This lets graceful shutdown drain idle observers
instead of waiting for Docker's 45-second stop deadline. Closing a subscription
does not cancel its redemption/order task. Real in-flight requests still retain
the normal drain window. Data snapshots and migrations still require a short
maintenance period; this deployment does not claim zero downtime.

The installer does not update the host agent itself, Docker, Nginx or operating
system packages. These privileged components remain operator-managed.

Only one HTTP 302 handoff from this repository's exact release attachment download
endpoint to `https://foruda.gitee.com/attach_file/<id>/<expected filename>` is accepted.
The CDN query must contain only its signed `token`, `ts`, and matching `attname`.
The second request is created without Authorization, Cookie, Referer or other
repository headers, uses certificate-verified HTTPS, and cannot redirect again.
The CDN connects directly by default. When this endpoint is also unreachable,
`gitee_cdn_tunnel_port` explicitly selects a second loopback forwarder restricted
to independently resolved, TLS-verified `foruda.gitee.com:443` endpoints.
It requires `gitee_tunnel_port`; CDN TLS still authenticates `foruda.gitee.com`,
and no repository credentials are sent through that connection.
Other redirects are rejected. The manifest signature, size and archive hash remain mandatory.

The host updater is installed separately from the application container. Existing
`v4.0.1` tags and signed archives are immutable: the CDN compatibility hotfix must
be installed from the reviewed post-tag host-updater revision, not by moving the tag
or replacing a published archive. Retain and record the host-agent source hash.
