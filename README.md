# Aster Financials

Aster Financials Android application and FastAPI backend engineering repository.

## Project layout

- `app/` — Android application (Java Activity hosting the local WebView-based app UI).
- `app/src/main/assets/` — mobile-first Aster interface, styling and product scripts.
- `backend/` — FastAPI service, PostgreSQL schema/migrations, ledger, authentication, wallet, deposit and withdrawal request flows, referral records, and Auto-Invest provider boundaries.
- `website/` — website source snapshot; the public company website is currently hosted separately on Netlify at the Aster domain.
- `.github/workflows/` — automated backend validation and Android APK build workflows.
- `docs/ANDROID_RELEASE_SIGNING.md` — instructions for configuring a privately signed Android release.

## Current deployment status

The public website is hosted on Netlify. The FastAPI backend and PostgreSQL database are **not yet deployed**; backend code currently lives in this repository and is validated in CI using a temporary PostgreSQL service.

The Android app can be configured to connect to a deployed HTTPS API through **You → Connect account**. No production API endpoint is currently embedded in the APK.

## Build and test

GitHub Actions validates Python syntax, backend tests, PostgreSQL migrations, the backend Docker image, frontend JavaScript, and builds a debug APK.

The debug APK is for development/testing. A signed release APK is produced only after the repository's four private Android signing secrets are configured. Never commit a keystore or signing passwords.

## Financial safety and production gates

The backend intentionally fails closed when real providers are not configured:

- Deposits require a verified allocation process; a transaction hash alone cannot establish ownership of a transfer to a shared treasury address.
- Identity/KYC and AML verification are not integrated.
- Withdrawals are BEP20-only and remain dry-run/provider-gated; no private-key signing or live payout broadcast is implemented.
- Auto-Invest execution and valuation providers are disabled. Illustrative UI calculations are not actual returns, promises, or forecasts.
- Production requires an independently reviewed legal/compliance model, approved payment/custody and payout providers, secure production secrets, HTTPS, backups, monitoring, reconciliation and recovery testing.

Do not accept customer funds or enable live investment/payout functionality until these gates are completed and verified.
