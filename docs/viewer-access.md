# Private viewer access

The default `mail_access_mode` is `principal_map`: only the existing
`mail_principals` login-to-account map grants browser access. Existing
configurations retain that behavior.

A deployment may explicitly opt into trusting any authenticated user supplied
by its existing tailnet-only Tailscale Serve ingress:

```json
{
  "mail_access_mode": "tailnet_serve_user",
  "mail_access_account_ids": ["account-a"]
}
```

These are additions to the deployment configuration, not a complete config.
Every listed ID must exist in `mail_accounts`. The list is required in this
mode; an empty list grants nothing. Duplicate or unknown IDs are configuration
errors. This mode ignores `mail_principals` when choosing browser accounts;
it does not union the two lists. In default mode the new list grants nothing.

The runner still uses `ServeIdentityVerifier` and the existing
`Tailscale-User-Login` assertion through `identity_verifier`. The boundary is the
existing private Serve proxy replacing that header, the loopback-only listener,
and the explicit account list. Tagged nodes have no authenticated user assertion
and cannot establish a session. Missing or empty assertions are denied, including
on requests carrying a previously issued session cookie. This is not a public
header authentication scheme; direct untrusted access to the listener is outside
the deployment boundary. No additional enrollment or verification step is added.

Each authenticated user receives the same configured account scope. Sessions and
reply operations remain bound to that user's asserted identity. Account checks
still run on reads, preview preparation and submit, including the immediate
pre-transport check. Config changes require a runner restart and renewed sessions.

This changes only browser account authorization. It does not grant agent CLI
capabilities, discover accounts, prove provider identity or sender eligibility,
add From aliases, change locator resolution or error mapping, alter sanitization,
or remove session, same-origin or CSRF requirements. Opening a link and preparing
a reply send nothing. Sending still requires the explicit human Send action.
