# Android release signing

The CI workflow always builds and tests the debug APK. It produces a **signed release APK** only when all four private GitHub Actions secrets are configured:

- `ASTER_RELEASE_KEYSTORE_BASE64`: Base64-encoded Android release keystore (`.jks`).
- `ASTER_RELEASE_STORE_PASSWORD`: keystore password.
- `ASTER_RELEASE_KEY_ALIAS`: key alias.
- `ASTER_RELEASE_KEY_PASSWORD`: key password.

## Create and protect the signing key

Create the keystore on a trusted computer using Android Studio's **Build → Generate Signed Bundle / APK** flow, or the JDK `keytool` utility. Keep a secure offline backup. The keystore and passwords are long-term release credentials: losing them can prevent updates from being signed with the same app identity. Never commit the keystore, paste it into chat, or put passwords in source code.

Encode the keystore locally (Linux/macOS):

```bash
base64 -w 0 aster-release.jks > aster-release.jks.base64
```

On macOS, if `-w` is unsupported:

```bash
base64 aster-release.jks | tr -d '\\n' > aster-release.jks.base64
```

In GitHub, open **Settings → Secrets and variables → Actions → New repository secret** and add the four secrets above. Paste the base64 file contents only into the GitHub secret field; do not send it in chat. Once all four are set, run **Actions → Build Aster APK → Run workflow** on `v39-production-release`. The workflow will publish `aster-financials-signed-release-apk` as an artifact. Without all four secrets, CI intentionally skips signed release creation and continues to report the debug build separately.

Before distributing a signed APK, verify the application ID, version, signing certificate fingerprint, backend HTTPS endpoint, privacy policy, store listing and legal/regulatory approvals. Do not change or lose the release keystore after distribution.
