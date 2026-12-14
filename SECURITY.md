# Security

## Report a problem privately

Use **Security → Report a vulnerability** on GitHub if available, or contact the maintainer privately through the repository owner's profile. Include the affected commit or image, the impact and a minimal reproduction using synthetic inputs. Avoid posting a real token, workflow credential, profile, browser state, private itinerary, raw fare response or database in a public issue.

## Trust boundaries

- The FastAPI worker has **no application-level authentication**. The production Compose file publishes no API port. Restrict its shared Docker bridge to trusted services. It can start real searches, inspect retained data and change delivery state.
- The dedicated Chrome bridge binds to loopback and authenticates a local bearer token. Keep `data/browser.env`, the browser profile and its log private. The live worker may receive a Travelpayouts token through an ignored environment file. Keep SMTP secrets in n8n.
- The dashboard reads a filtered export, but even a filtered export can reveal travel plans. The demo exposes its UIs only on loopback and uses test addresses, synthetic prices and passwordless local Mailpit. Its cookie settings and webhook are intended for local use.
- Protect backups, SQLite sidecars, n8n execution history and claim tokens like the data they contain. Use `docker compose config -q` for validation; full rendered configuration can contain secrets.

If a credential is exposed, revoke or rotate it at the source, update the affected service and review its usage history. Removing a string in a later commit does not remove it from published history.
