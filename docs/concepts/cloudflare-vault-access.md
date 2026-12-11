# Cloudflare vault access

Aether requests short execution leases from a pinned Cloudflare Worker. Android uses device authentication to authorize an encrypted package for that Worker's X25519 recipient. The Worker and its administrator can decrypt the selected vault keys. Aether receives the keys needed for an individual execution lease and opens them into its existing protected key slots. The WebView, panel, and Aether's authorization records contain no clear category keys.

The owner selects a duration from one hour to seven days and can limit the authorization to 100,000 tasks. The Worker debits a new job after it verifies its scope. Renewal and status checks spend no additional uses. On count exhaustion, an admitted task can obtain leases until the authorization deadline. To stop Cloudflare access, choose **Lock the vault** on the paired phone. Once Aether receives the lock, the authorization stops and running and waiting jobs are cancelled. Cloudflare cleanup can finish after Aether acknowledges the lock. An offline phone sends the lock when it reconnects.

## Local verification

Install the pinned Worker package with `npm --prefix companion/vault-delegate ci`. Use a dedicated scratch PostgreSQL database and run:

```bash
npm --prefix companion/vault-delegate test
AETHER_TEST_DATABASE_URL=postgresql:///aether_scratch_ci AETHER_TEST_CLOUDFLARE=1 \
  python -m pytest tests/vault/test_cloudflare_delegate.py tests/vault/test_kotlin_vectors.py -q
```

The tests launch local Wrangler with SQLite-backed Durable Objects, a generated loopback TLS certificate, and synthetic signing and category keys. They exercise the production private read, durable admission, expiry and restart, revocation, and local reminder delivery through a simulated Telegram destination. The configured destination must return a receipt before the reminder is marked delivered. An ambiguous send is held for review.

## Operator setup

The interactive installer can create and configure the Worker after Android pairing. [Guided setup](../start/setup-wizard.md#cloudflare-vault-access)

Use a Workers Free account with billing disabled. Check your plan in the Cloudflare dashboard and confirm that the Durable Object namespace uses SQLite. The Worker uses its included HTTPS address. Aether and PostgreSQL continue to run on their existing hosts. For continuous capture, run Aether on an always-on machine. Telegram's provider queue and Discord's retained history are bounded upstream. An outage longer than the provider replay window can cause a gap.

Use the paired installation's vault ID, device ID, public phone signer, and public Aether signer from trusted provisioning. Generate the Worker bindings outside the repository:

```bash
python -m aether.vault.operator_delegate \
  --origin "https://YOUR-WORKER.YOUR-SUBDOMAIN.workers.dev" \
  --backend "https://YOUR-AETHER-HOST" \
  --vault "$AETHER_PUBLIC_VAULT_ID" \
  --device "$AETHER_PUBLIC_DEVICE_ID" \
  --phone "$AETHER_PUBLIC_PHONE_SIGNER" \
  --server "$AETHER_PUBLIC_SERVER_SIGNER" \
  --output "$AETHER_DELEGATE_SECRET_DIR"
```

The command creates a new private directory and prints the three public Aether settings plus the Android fingerprint. Once the Worker is deployed, rerun setup with the same state directory and choose **Connect an existing Worker**. Paste the Worker HTTPS address and both public keys. For scripted setup or to replace saved settings, supply all three values together through the environment or `--answers`. Share the fingerprint with the owner through a trusted channel separate from the setup response. Keep the protected files out of source control, build output, and terminal logs.

With separate authorization for hosting, use Wrangler from the Worker package. The `hosted-test` environment is for synthetic credentials.

```bash
cd companion/vault-delegate
npx --no-install wrangler secret put INSTALLATION --env hosted-test < "$AETHER_DELEGATE_SECRET_DIR/INSTALLATION"
npx --no-install wrangler secret put SIGNER_PRIVATE --env hosted-test < "$AETHER_DELEGATE_SECRET_DIR/SIGNER_PRIVATE"
npx --no-install wrangler secret put RECIPIENT_PRIVATE --env hosted-test < "$AETHER_DELEGATE_SECRET_DIR/RECIPIENT_PRIVATE"
npx --no-install wrangler deploy --env hosted-test
```

After pairing, enable the vault on Android and open **Manage vault access** from Settings. Choose a time limit and optional task count. Authorization covers private panel work, connected apps and scheduled work. Enter the independently verified fingerprint on first use and whenever the Worker URL or keys change. Android remembers it for this pairing. Firebase device notifications need the configured service account, the matching Android Firebase project, and notification permission. Manage vault access shows the current authorization and why any queued work is waiting.

To remove a synthetic deployment, stop access first and verify the confirmation, then use `npx --no-install wrangler delete --env hosted-test`. Treat the associated SQLite namespace and secrets as sensitive until deleted. A restored copy of both data stores requires fresh delegate keys and enrollment.

## Hosting and coverage

| Activity | What the current implementation authorizes |
| --- | --- |
| Private panel work | Registered private views and locally authorized mutations |
| Connected messages and replies | Telegram updates and Discord history captured into a sealed queue, with durable processing and replies to the configured owner |
| Scheduled actions and reminders | Due local actions and one-time, daily or weekly reminders, with local inbox or an enabled single-owner Telegram or Discord destination |
| Connected account refresh and mail checks | Due OAuth refresh and bounded Gmail checks, including checks that discover no new mail |

Private reads validate the panel session before requesting a lease and again before delivering data. A retry starts a new read. Telegram and Discord commit sealed receipts before advancing their upstream position. Aether then captures the event and, when authorized, writes a delivery intent before replying. Gmail commits each event with its replay cursor. Other catalog entries can expose on-demand commands without receiving events.

Scheduled wake registration exposes a rounded minute bucket. Exact reminder time and text remain sealed in PostgreSQL. A recurring reminder keeps its local wall time across timezone offset changes. A gap in the local clock moves that occurrence forward by the offset change. A late recurring reminder sends once and advances to the next future occurrence. The Worker can trigger a sleeping backend when a registered job is due. Delivery waits for backend startup and a valid authorization. A panel read while unattended uses the same execution service as scheduled work.

Scheduled actions outside the supported unattended actions are recorded as failed. Reminders take the delivery path above and settle only after an inbox entry or provider receipt is recorded.

Each vault can have up to 1,000 active durable jobs. The ingress byte limit still applies. When the queue is full, Aether leaves an incoming update unacknowledged for the source to retry. A provider's replay window still applies. Aether retains queued message content for seven days, then removes it while keeping its receipt and any record of uncertain delivery. Cancelling a waiting message also removes its queued content.

Saving, replacing or removing credentials in the signed-in panel uses a task from the active Cloudflare authorization. Category key rotation and new OAuth sign-ins use separate short authorizations. To finish a new OAuth sign-in, choose **Confirm account sign-in** in **Manage vault access** on Android and reload the provider's return page. Existing connected accounts can refresh under the Cloudflare authorization. Recovery authority changes and owner sign-in use their separate signed controls. The rehearsal migration command requires a separate locked vault, a trusted workstation and a migration-only Cloudflare authorization. It accepts only dedicated rehearsal databases.

Hosted CPU, latency, free-tier headroom, Firebase delivery, sleeping-host behavior and physical phone-off operation need release verification. The local tests publish no workload or secrets. Check the [Worker limits](https://developers.cloudflare.com/workers/platform/limits/), [Durable Object quotas](https://developers.cloudflare.com/durable-objects/platform/pricing/), and [Render idle behavior](https://render.com/docs/free) before relying on a hosted result.
