# Quickstart

Use the setup script from a fresh copy of the repository to install Aether, pair
one Android phone, and open the panel.

## 1. Get the prerequisites

| What | Where you need it |
| --- | --- |
| Git and Python 3.12 or newer | The computer running setup |
| A dedicated, empty Postgres database and its connection string | Both hosting options. Require TLS for a remote database. |
| One Android phone with a device screen lock, hardware-backed Keystore, and a signed Aether APK | Pairing, panel sign-in, and recovery confirmation |
| Node 22 or newer, libsodium with HKDF-SHA256 and AES-256-GCM, and OpenSSL with HPKE | Local Linux hosting |
| A stable, trusted HTTPS address that your phone and browser can reach | Both hosting options. For local Linux, use a reverse proxy to `127.0.0.1:8000`. |
| A Render API key and a GitHub fork containing the version you want to deploy | Render hosting. Connect your GitHub account to Render if required. Render builds the app and native vault libraries from the repository's Dockerfile. |

Obtain a signed Android APK from your release operator before pairing. The
[Android build guide](../mobile/android/README.md) covers building the app from
source. Aether's installer and pairing flow require no Firebase account.

## 2. Clone and run setup

On Linux or macOS, open a terminal.

```bash
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
./scripts/setup.sh
```

On Windows, open PowerShell.

```powershell
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
.\scripts\setup.bat
```

Use the arrow keys and Enter to answer the wizard. It creates a private Python
environment, asks for the database connection string, and saves a stable request
signer for your installation.

- **Local on Linux.** Choose **Run locally on this machine**. Enter the HTTPS
  address of the reverse proxy. Setup builds the panel, installs Aether, and
  starts the service. Leave the terminal open to keep it running. Run the same
  setup command to restart it.
- **Render from Linux, macOS, or Windows.** Choose **Deploy to Render** and
  **My own fork**, then supply the API key, a service name, and the fork URL.
  Setup uses the deployment engine and checks the returned HTTPS address.
  Follow the Render prompts if the account requires dashboard approval.

Keep the same setup state directory when you retry. It stores the infrastructure
settings and signer. Use the [upgrade guide](../DEPLOYMENT.md#upgrade-and-rollback)
for a database that already contains Aether data.

## 3. Pair your phone and sign in

1. In the Android app, open **Settings > Access > Open phone vault**. Enter the
   four values shown in your private setup terminal. Confirm the HTTPS address
   and the request signer fingerprint on your phone. The ticket does not
   expire: it stays valid until it is used. If it was lost, rerun setup in a
   private terminal, enter the new value in the phone's replacement ticket
   field and keep the existing recovery kit.
2. Save the 24 recovery words in order. You can take a screenshot directly on
   the first words screen. Store it separately from the encrypted kit and check
   whether your photos sync to the cloud. Continue to verification and use your
   phone's keyboard to enter the words. You can switch to Photos and return to
   the entry screen while your phone stays awake. Save the encrypted recovery
   kit and receipt, then select **Enable the vault**.
3. Open the HTTPS address shown by setup in your browser. Choose **Sign in with
   your phone**. On the phone, enter the displayed code under **Approve a
   sign-in** in Phone Vault. To connect another browser, start a fresh sign-in
   there, then enter its code in the same field on your phone.
4. Return to the setup terminal and choose **Create a Worker on Workers Free**.
   Approve Cloudflare sign-in if the browser opens. After setup applies the
   Worker settings, verify the printed fingerprint in Android Vault access and
   authorize access. [Cloudflare setup instructions](start/setup-wizard.md#cloudflare-vault-access)

## 4. Set up chat

Setup asks for a Telegram or Discord bot token and your numeric user ID. For
Telegram, create a bot with [BotFather](https://core.telegram.org/bots#how-do-i-create-a-bot)
and start a private chat with it. For Discord, create a bot in the
[Developer Portal](https://discord.com/developers/applications) and make sure
you can open a direct message with it.

In the signed-in panel, open **Settings**. Under **Credentials**, paste the API
key for the provider you want to think with — the row is named for the service
it belongs to. Values are never shown back, and never kept in the browser.

On your phone, open **Phone Vault > Approve a credential save** and confirm your
device credential, then press **Store** in the panel within one minute — that
window belongs to the approval and to nothing else. The key is checked with its
provider before anything is stored, and the rest of setup never expires.

Then, under **Model**, open the model field. It lists the models that key
reaches, grouped by provider; search for one and save it. Aether restarts to
load it. Ollama uses the instance on the Aether server at `127.0.0.1:11434`.

Setup is finished when the model is saved. A direct message to your bot is then
answered with that model, and the text you send to the bot goes to the selected
provider.

## Review a decision trace

Open **Decision Traces** in the Android app or browser and expand a row.
Each model turn appears with its tool calls and their authorization and
execution status. Open **Context supplied to the model** to see the references
the trace recorded. **Chat output** shows messages confirmed as delivered.
Thinking text and summaries depend on the selected model and provider.

## Try the panel with sample data

For development, the fixture server opens the panel with in-memory sample data.
It does not use a phone, Postgres, or a model. See the
[contributor guide](../CONTRIBUTING.md) for developer prerequisites.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
npm --prefix webapp ci
npm --prefix webapp run build
python tests/e2e/dev_server.py
```

Open `http://127.0.0.1:8731` and choose **Sign in with your phone**. The fixture
approves sign-in automatically and clears its sample state on restart.

## Setup help

- [Setup options and retries](start/setup-wizard.md)
- [Manual deployment, upgrades, and rollback](../DEPLOYMENT.md)
- [Phone vault and recovery](concepts/sealed-storage.md)
