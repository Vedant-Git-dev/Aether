# Android shell and wire vectors

Two Gradle modules:

- `vectors/` is a JVM-only module. It verifies the shared wire encodings
  between the Python backend and the Kotlin client. It is not packaged into the
  Android application, and all of its sources belong to the test source set.
- `app/` is the packaged shell: one WebView over the built panel, the four
  method native bridge, and the phone-side pairing, consent and control calls.

## Toolchain

- Temurin JDK 17
- Gradle 8.9 (or a wrapper that resolves it)
- Kotlin 2.0.21
- Android SDK platform 35 and build-tools 35.0.0
- `ANDROID_HOME` (or `local.properties`) pointing at that SDK

## Libraries

- Nimbus JOSE+JWT 9.40 for detached ES256 and Ed25519 JWS (vectors only)
- Bouncy Castle 1.80 for RFC 9180 HPKE with associated data
- Tink 1.14 for the Ed25519 primitive Nimbus uses (vectors only)
- AndroidX WebKit 1.12 for `WebViewAssetLoader`

Tink's public HPKE primitive hardcodes empty associated data, so it cannot
express the approved AAD-bound grant. Bouncy Castle accepts both `info` and
AAD. Nimbus still uses Tink internally for Ed25519.

## Build

The shell serves the Vite build, so build the panel first:

```bash
cd webapp && npm install && npm run build
cd mobile/android && gradle :app:assembleRelease
```

`syncPanel` copies `src/aether/web` into the APK's assets; the release APK is
unsigned here, and signing belongs to the release operator. The shell refuses
every document except its own packaged assets, serves a strict content policy
before any app script, disables file and content access, cache, debugging and
OS backup, and opens every other https URL in the system browser.

```bash
gradle :app:testDebugUnitTest     # policy, canonical JSON, packaging rules
gradle :vectors:test              # cross-language wire vectors
```

## Enrollment and panel sign-in

1. On the serving host, issue one ticket for the first phone:

   ```bash
   python -m aether.vault.operator_pair --origin https://aether.example
   ```

   Copy the four printed values; they are shown once and expire in minutes.

2. In the app, open the panel, go to Settings, Access, and press "Open phone
   vault". Enter the four values and pair. The vault starts locked.
3. Press "Enable the vault" in the same screen (it asks the server for a
   challenge and posts a signed control).
4. To sign the panel in, press "Sign in with your phone" in Settings. The
   panel shows a 43-character code; type or paste it into the phone's vault
   screen and press "Approve sign-in". Pressing "Approve on this phone" in the
   shell passes the code to the native dialog directly.

The phone requires hardware-backed Android Keystore keys and a device
credential. The independent P-256 signer and AES-256-GCM master are
non-exportable. A separate hardware key encrypts the device bearer, manifest
pin, pending enrollment and on-device access log. Local lock disables
issuance before the app contacts the server. The owner confirms sensitive
actions through Android's credential screen.

The desktop sign-in screen encodes its displayed code as a local QR.
The phone vault shows the paired origin during consent. The setup uses the
operator-supplied enrollment values, and production use requires the separate
recovery confirmation gate.

Provider sign-in opens the system browser. The result page offers a return to
the already open app. The link conveys no result or credentials. The panel
checks its pending flow against the paired HTTPS server before showing a
connection or cancellation. Complete LinkedIn setup in the desktop panel
because its current adapter uses the provider's confidential-client flow.

The fixtures live in `tests/vault/vectors`. `generateVectors` writes the
Kotlin side under `tests/vault/vectors/kotlin`; the Python suite verifies it.

Run the vault custody instrumentation on a disposable physical phone or
Android profile with a device credential set.

```bash
gradle :app:connectedDebugAndroidTest
```

Reboot the phone to verify availability before and after the first unlock.
After the first unlock, lock the screen and run the headless issuance test
with the panel closed. Check the signed release build's logcat, backup and
device-transfer artifacts, screenshots and task-switcher preview using
synthetic enrollment and content only.
