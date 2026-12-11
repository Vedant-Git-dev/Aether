# Deploying Aether

See [Cloudflare vault access](docs/concepts/cloudflare-vault-access.md) for delegate setup and local verification.

For a fresh installation, start with the [Quickstart](docs/quickstart.md).
The steps here cover manual hosting and operator procedures.

Use a clean release and a dedicated Postgres database. The serving environment holds the database connection and a request signer. The signer authenticates lease requests to the phone. It cannot decrypt stored data or authorize a panel session.

## Fresh installation

1. Build the panel with `npm ci` and `npm run build` in `webapp`, then package the wheel with `python -m build --wheel`. Build from clean source with synthetic or empty credentials. For Render, use the checked-in `render.yaml` or run `scripts/setup.sh` on Unix or `scripts\setup.bat` on Windows.
2. Create a dedicated Postgres database. Use a direct connection restricted to this database and require TLS for a remote connection. Aether holds a session-level advisory lock throughout the server's lifetime. For Neon, turn off connection pooling in the Connect dialog. Install the wheel in a clean serving directory and set `DATABASE_URL` and `AETHER_VAULT_REQUEST_SIGNING_KEY` through your service manager or the Render dashboard. Generate the P-256 request signer once on a trusted workstation with Aether installed. Enter the output directly into the protected runtime setting and keep an operator copy so restarts preserve the pin.

   ```bash
   python -c "from cryptography.hazmat.primitives.asymmetric import ec; from aether.vault.schema import b64u_encode; print(b64u_encode(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, 'big')))"
   ```

   Optional bootstrap credentials are listed in `.env.example`. Give FCM a send-only role and use dedicated bot credentials with explicit owner allowlists. The ingress identity key authenticates stable receipt identities. It cannot open stored messages. Keep infrastructure credentials out of build artifacts, build output and app logs. Keep the Render and uptime-monitor API credentials on the operator workstation.
3. Run `aether` behind the intended HTTPS origin. Check `/healthz` and that the panel loads. A new installation starts unpaired. From a private terminal on the operator workstation, with access to the target database and the same request signer, issue the one-use enrollment ticket.

   ```bash
   python -m aether.vault.operator_pair --origin https://aether.example
   ```

   Enter the ticket values in the native app from a trusted workstation. Keep them out of shared terminals, recordings and deployment logs. Confirm the origin and signer fingerprint, enroll, and confirm the recovery phrase and encrypted kit before accepting data. Enable the vault on the phone and approve the panel sign-in there. See the [Quickstart](docs/quickstart.md#3-pair-your-phone-and-sign-in) for current model setup availability.
4. Reboot the service and check that health stays available and private reads require the paired phone and scoped authorization. Verify the selected messenger and processor paths with synthetic content before enabling them for the owner.

Use the repository's Dockerfile on Render. It builds the panel and verifies that OpenSSL and libsodium can create a vault key in protected memory before starting Aether. Render makes service environment variables available as Docker build arguments. Use the reviewed source and Dockerfile, which declares no build arguments for service credentials. Check direct settings, linked environment groups, secret files, build cache, attached volumes and inherited runtime variables. Use one serving instance for this deployment, with the public origin pinned on the phone. For a self-managed service, build before injecting runtime credentials. [Render Docker deployments](https://render.com/docs/docker)

### Switch an existing Render service to Docker

1. Push the Docker deployment files to the branch you want to test. In Render, open the **existing** web service so the public address stays the same.
2. Under **Settings → Build → Source**, choose **Edit**. Select that branch and the **Docker** runtime. Use `./Dockerfile` with the repository root as the build context. Leave **Docker Command** empty to use the image's default command.
3. Keep the existing direct `DATABASE_URL`, `AETHER_VAULT_REQUEST_SIGNING_KEY`, and `AETHER_PUBLIC_URL`. The image supplies Python and Node, so the old `PYTHON_VERSION` and `NODE_VERSION` entries are optional. Keep the health check path at `/healthz` and deploy.
4. After the deploy is live, reopen **Phone vault** and wait for it to reconnect. Open **Tasks** in the signed-in browser panel and check that the phone shows a confirmed grant. The same database, signer and public address preserve the existing pairing. [Changing a Render service's runtime](https://render.com/docs/native-runtimes#changing-runtimes-via-dashboard)

## Shared Android wakes

The release maintainer can provide background wakes for independently hosted
Aether servers. Build the public APK with the Firebase Android configuration
and enable FCM HTTP v1 on that Firebase project. On one maintainer-operated
Render service, set `AETHER_VAULT_SERVE_WAKE_RELAY=true` and store the
send-only `AETHER_VAULT_FCM_SERVICE_ACCOUNT` as a runtime secret.
Set `DEFAULT_WAKE_RELAY_ORIGIN` in `src/aether/vault/fcm.py` to the relay's
HTTPS origin before publishing the server release. Every Render deployment of
that release can then request wakes after ordinary phone pairing.

The relay accepts the randomly generated wake topic as a bearer capability
and sends only an opaque wake hint. It limits requests by source, topic, and
total volume. Keep bearer headers out of access logs. Operators running an
independent Firebase project can use the direct service-account setting.
An empty `AETHER_VAULT_WAKE_RELAY_ORIGIN` disables the bundled relay for an
installation.

Firebase Spark includes FCM. Render Free can suspend idle services and Android
can delay background delivery. Aether uses a direct vault connection while the
phone app is open.

## Custody and recovery

The phone keeps an unexportable hardware master and wraps the category and ingress keys. The serving host receives only the scoped keys needed for authorized work, for the duration of its lease. Store an encrypted database backup, the current encrypted recovery kit and its latest independent revision receipt, and the recovery phrase. Keep the phrase separately offline. Refresh the kit and receipt after rotation.

For phone loss, restore on a supported replacement phone using the phrase and matching kit. Check manifest continuity against the independently retained latest receipt before accepting replacement. A successful restore retires the old phone's authority and invalidates its sessions, and the replacement starts locked. Verify historical records before enabling it. If continuity cannot be verified, stop for backup reconciliation. Without both the phrase and matching kit, losing the only usable phone can make the data unrecoverable. Database loss also requires the database backup. A compromised phrase and old kit can still open the corresponding old backup.

Wake notifications carry an opaque route or generic hint. OS throttling, denied notifications, reboot before first unlock, force-stop and loss of connectivity may delay automatic work. While the phone is unreachable, eligible ingress can queue encrypted within its configured capacity and upstream replay window. A locally requested lock stops issuance immediately. During a partition, the server can continue an existing authorized lease until its deadline or acknowledgment of revocation.

Models, messengers, connector endpoints and workbench providers can see the inputs authorized for them. Their retention, logging and replay behavior follow the provider and account settings. Review those settings before enabling a processor. Locking cannot recall previously delivered content or reverse committed actions.

## Upgrade and rollback

### Update a setup-managed installation from 0.2.0 onwards

Use the checkout for the release you want to install. For Render, first make
sure the service's configured repository and branch contain that release.
For Local, stop the previous foreground server before launching the upgrade.

On Linux or macOS, run `bash scripts/setup.sh --upgrade`. On Windows, run
`scripts\setup.bat --upgrade` for Render. Append `--state-dir DIR` if you
used a separate setup directory. The directory must contain the original
answers, database and phone-pairing keys, and, for Render, the saved service ID.

The same command applies to later releases. It reads the saved setup version,
offers new settings in release order, and starts Local or redeploys the saved
Render service. In 0.2.1 you can choose a memory search model and set up
Cloudflare vault access or defer it. Add provider keys in Credentials. See
[Setup wizard](docs/start/setup-wizard.md) for provider and Worker details.
Install the matching signed Android APK over your existing app to retain pairing.

Add `--dry-run` to preview the settings or `--prepare-only` to save them
without deploying. Use `--yes` for unattended runs with saved settings.
Rerun the same upgrade command after an interrupted deployment. The version
in the saved answers records prepared settings, and every upgrade retries
deployment even when the settings are already current.

### Migrate legacy storage

1. Work against an isolated candidate with synthetic data first. Inventory the old release, database, workspace, active and historical content and OAuth-token keys, signed audit checkpoint, writer jobs, cursor state and backups. Record effective private settings and required processor credentials on the trusted workstation. Stop writers and drain deliveries, then take an encrypted backup and verify that it restores. Keep the original isolated and recoverable. Avoid changing its runtime environment during preparation.
2. Create a distinct shadow database with the current schema. Use the operator migration tooling on a separate trusted workstation with a phone-approved maintenance scope. The functions `aether.vault.operator_migrate.migrate` and `migrate_workspace_disk` are operator APIs. The serving command does not run them. Provide legacy keys through protected local prompts, use a stable job ID when resuming, and verify the signed audit checkpoint independently. Keep legacy material on the workstation throughout the conversion. Stop on an unclassified table, missing historical key, failed round trip, or unresolved tombstone or audit mismatch.
3. Compare source and shadow counts, ciphertext and reference checks, provider lookups, queued deliveries, attachments and workspace data. Interrupt and resume the candidate run to verify the journal. Rehearse recovery on a replacement phone and confirm historical read access. Scan the wheel, panel, logs and artifacts for synthetic markers before release.
4. Serve the migrated database from a clean candidate using the bootstrap environment above. Review environment variables and linked groups, secret files, cache, volumes and retained build artifacts. Exclude all legacy keys, shared panel credentials, private config and processor credentials from that host. The deployment scripts refuse an automatic update if the existing service has unreviewed inputs or if its database or signer would change. Recreate any settings and processor credentials that existed only in legacy files or environment variables through the paired panel, then verify representative owner workflows on the candidate. Switch traffic and ingress only after operator approval, while keeping the original writers stopped until the switch is validated.
5. If validation fails before the candidate accepts new writes, stop the candidate and return traffic to the isolated original. Once the candidate accepts writes, freeze both sides and verify and reconcile encrypted deltas, provider cursors, delivery outcomes, and audit continuity before rollback. Keep the authoritative side running only after reconciliation. Revoke old host access and retire legacy credentials and backups after explicit approval and the agreed retention period.


### Rehearse with a disposable installation

1. Use synthetic records and isolated databases named `aether_rehearsal_…`. Stop source writers and drain outstanding work. Take an encrypted source backup and restore a copy in isolation before changing routing. Keep the source keys and the backup decryption identity on the workstation. Record the source row counts and independently signed audit checkpoint. Keep the candidate private and direct no live traffic to it.
2. Pair a release Android installation to the fresh shadow and save its recovery kit, phrase and independent receipt through the native flow. Leave the phone vault locked and stop the candidate service. Use a separate HTTPS origin on the trusted workstation, forwarding only the two migration endpoints to the command’s loopback port. Install a certificate trusted by Android and disable request-body logging and proxy caching.
3. Set `AETHER_REHEARSAL_SOURCE_DSN` and `AETHER_REHEARSAL_SHADOW_DSN` on the workstation. Generate a random base64url-encoded 16-byte job ID and retain it for retries. Supply a per-category write reservation sized for the synthetic dataset, including two writes per disk workspace file. Reservations are charged even when unused. For a nonempty audit chain pass the independently held raw Ed25519 public key and checkpoint signature via `--audit-public` and `--audit-signature`. Use the same job ID when signing the source checkpoint.

   ```bash
   python -m aether.vault.operator_cutover --origin https://operator.example --job REHEARSAL_JOB_ID --active-id k1 --write-limit 1000
   ```

   Use `--previous-id`, `--token-id`, `--previous-token-id` and `--workspace` where the source requires them. Use `--historical-source-complete` only after independently reconciling the retained historical key versions. On the phone, open **Phone vault**, choose **Approve offline migration**, and enter the workstation address, temporary signer fingerprint and job ID. Confirm with the device credential. Enter legacy key material at the protected workstation prompts. If the lease expires, start a new invocation with the same job ID and approve its new signer. A grant already delivered to the offline workstation is bounded by its expiry. Stop the workstation command to end the rehearsal immediately.
4. Compare the report and an independent inventory. The archived audit must verify and include one checkpoint row in addition to the legacy entries. Start the isolated candidate and time recovery from the saved kit, the independent receipt and the confirmed phrase. Verify authorized audit, media and workspace history, the locked state after restore, and rejection of the retired device and its sessions. Record the recovery time, versions, counts, audit heads and route results before switching synthetic traffic.
5. Exercise pre-write rollback by failing a candidate check, stopping it, and checking that the isolated original still serves its data. After a candidate write, freeze both sides and reconcile encrypted deltas, cursors, audit and delivery outcomes before any switch back. Keep both copies and their backups until the owner grants separate retention and cutover approval.

### Search bot conversations by meaning

New installations start with semantic memory off. To opt in during setup,
choose an embedding model when asked about memory search. In
unattended setup, use `SEMANTIC_MEMORY=yes` for the default embedding model,
or set `AETHER_SETUP_EMBEDDING_MODEL=gemini-embedding-2` to select a model.
Use `SEMANTIC_MEMORY=no` to request Off. Omitting both leaves the deployment
default alone. An explicit choice saved in Aether Settings takes precedence
over the setup default.

Add the selected provider key in Settings and authorize **Search chat by meaning**
in Vault access. The selected processor receives eligible Telegram and Discord message
snippets and recall queries. Check indexing status on the Memory page.
Choosing Off in the **Memory search model** picker stops further remote
processing. Recent chat history and keyword recall still work.

For an OpenAI-compatible embedding service, choose **Other provider**. Set
`AETHER_EMBEDDING_CUSTOM_URL` in the server environment to its trusted HTTPS
base URL or to an HTTP loopback URL for a service on the same server. Aether
uses its `/embeddings` endpoint. Set **Other embedding model** and **Other
embedding dimensions** in Settings. If the service requires authentication,
store its separate **Other embedding provider key** in Credentials.

In unattended setup, select `AETHER_SETUP_EMBEDDING_MODEL=custom` and supply
`AETHER_SETUP_EMBEDDING_CUSTOM_MODEL`. Configure the endpoint in the server
environment. Aether checks the configured vector size with synthetic text
before indexing private messages for a new embedding generation.
