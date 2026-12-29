# Callback SSRF protection

## Feature flag

SSRF protection is controlled by the temporary `FF_CALLBACK_SSRF_PROTECTION`
environment variable. Remove it 1-2 weeks after it is enabled in production.

| Environment | Default | Set by |
|---|---|---|
| Local development and tests | on | `Development` config class |
| Deployed dev and staging | on | `notification-manifests` |
| Production | off | `notification-manifests` |

With the flag off, the API only requires an HTTPS URL that does not reference
localhost or a loopback address, and workers send callbacks with `requests`
(redirects followed, proxy environment variables used, no address checks).
Worker retries, logging and metrics are the same in both modes, so some
`safe_https` messages and metrics also appear with the flag off.

The API and the Celery workers must use the same value. `notification-admin`
runs its own URL health check and needs the same flag.

To roll back, set the flag to `false` for all components. Callbacks suspended
while it was on stay suspended and must be reactivated.

The rest of this document describes the behaviour with the flag on.

## Behaviour

Callback URLs are validated with `notifications_utils.safe_https` before callback
records are created or updated. Policy failures return HTTP 400 with this
stable response shape:

```json
{
  "result": "error",
  "message": {
    "url": ["Callback URL must use HTTPS and point to a public destination; localhost, private, and internal addresses are not allowed."],
    "code": "callback_url_not_allowed"
  }
}
```

For a DNS lookup failure or no DNS answers, the API returns HTTP 503:

```json
{
  "result": "error",
  "message": {
    "url": ["Unable to resolve the callback URL. Please try again later."],
    "code": "callback_url_unresolvable"
  }
}
```

DNS failures (including bounded DNS lookup timeouts) can be transient resolver
outages; clients must treat 503 as a system failure, not a permanent URL-policy
rejection. Preflight validation and outbound callback delivery both default to
`DNSAddressResolver` (`CALLBACK_DNS_TIMEOUT_SECONDS=2.0`,
`CALLBACK_DNS_LIFETIME_SECONDS=5.0`) so slow or non-responsive authoritative DNS
servers cannot hold workers indefinitely. Setting
`CALLBACK_DNS_USE_SYSTEM_RESOLVER=true` switches resolution back to
`SystemAddressResolver` (`socket.getaddrinfo`) while retaining the same SSRF and
numeric-connection guarantees. Other server and transport failures must also
retain generic system-error handling. Validate a URL on creation or when it
changes; token-only updates and reactivation do not revalidate the existing URL.

Delivery-status, complaint, and inbound-SMS callback workers use the shared
pooled `SafeHTTPSClient` for the complete POST exchange. Redirects are
disabled, proxy environment variables are not used, TLS verification remains
enabled, and the response body is bounded by the shared client. A 3xx response
is a permanent callback failure; it is not followed, retried, or logged as a
successful delivery.

Policy failures are never retried. Delivery-status and complaint callbacks are
suspended after a policy failure; retryable transport failures retain the
existing retry behavior, while non-retryable safe-HTTPS failures suspend the
callback immediately. This includes TLS certificate failures, which can mean
an expired or untrusted certificate or a hostname mismatch. DNS failures are
retryable and suspend delivery-status or complaint callbacks only after retry
exhaustion. Inbound-SMS callbacks do not have a suspension mechanism; policy
failures are dropped without a retry.
The existing reactivation endpoint does not change the URL.

The new `callback.safe_https.<type>` metrics count policy rejections, transport
failures (per attempt), retry exhaustion, and actual suspensions separately.
One exhausted retry can produce both an exhaustion and a suspension event; they
measure different outcomes. Callback logs include only the sanitized origin
(scheme, host, and port), not URL paths, queries, userinfo, tokens, payloads, or
response bodies.

Existing production callback URLs were manually checked once: the failures
were unresolved addresses belonging to services that no longer exist. This was
not an automated or recurring audit. Existing queued tasks are protected only
after a worker running the safe transport consumes them; rollout must ensure no
older workers remain.

Deploy `notifications-utils` 54.3.3 before enabling workers that send callback
traffic. Apart from turning off the feature flag, a rollback must retain the
safe callback transport and must not restore an ordinary `requests`, `urllib3`,
proxy, or hostname-based callback client. Keep production egress controls
enabled as defense in depth.
