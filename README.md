# SafeOrbit CRM

SafeOrbit допомагає салонам краси, барбершопам і студіям приймати онлайн-записи та вести розклад команди. Клієнт обирає послугу, майстра й доступний час за посиланням. Команда бачить візит у спільному календарі, переглядає історію клієнтів і вивантажує звіти про виручку в CSV.

- [Можливості CRM для салонів](https://safeorbit.com.pl/crm-dlia-saloniv?utm_source=referral&utm_medium=github&utm_campaign=readme_intro)
- [Відкрити безкоштовне демо](https://safeorbit.com.pl/login-demo)
- [Спробувати онлайн-запис очима клієнта](https://safeorbit.com.pl/video-onlain-zapys?utm_source=referral&utm_medium=github&utm_campaign=readme_booking)
- [Переглянути тарифи](https://safeorbit.com.pl/taryfy)
- [Завантажити безкоштовний журнал записів в Excel](https://safeorbit.com.pl/shablon-zhurnalu-zapysiv)
- [Створити QR-код для запису й роздрукувати картку](https://safeorbit.com.pl/qr-dlia-onlain-zapysu?utm_source=referral&utm_medium=github&utm_campaign=readme_booking_qr)
- [Розрахувати собівартість послуги й точку окупності](https://safeorbit.com.pl/kalkuliator-sobivartosti-posluhy?utm_source=referral&utm_medium=github&utm_campaign=readme_salon_cost)

## Local development (PowerShell)

Run from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

After updating the Python files, restart the running server. For local editing
only, add `--reload`; do not use reload in production.

## B2B SaaS frontend

The earlier green theme below was superseded by `static/v2/`: a new marketing
homepage, orange/charcoal auth and workspace designs, local Manrope fonts, and
recomposed dashboard. Business/data contracts remain unchanged.

- `/login`, `/register`, and activation-status pages use cached, autoescaped
  Jinja templates. Native forms work without JavaScript.
- Auth pages load only local CSS and 4.4 KB of progressive-enhancement JS.
  They do not load Bootstrap, Chart.js, Google Fonts, or a CDN.
- The workspace uses a light, responsive green/neutral theme, tenant navigation,
  mobile sidebar, keyboard navigation search (`Ctrl/Cmd K`), and live dashboard
  metrics (no fabricated production statistics).
- Existing calendar, creation forms, edit modals, and role navigation remain.
  Dashboard history is bounded; calendar requests support a bounded date range.
- Bootstrap, Chart.js, FullCalendar, SweetAlert2, and Font Awesome are pinned and
  served locally. Licenses/upstream repositories are in `static/vendor/NOTICE.md`.
- Gzip is enabled; static assets have ETag/cache headers. Tenant/auth HTML is
  `private, no-store`. Version strings on assets must change when releasing edits.
- Expensive password hashing runs in a threadpool instead of blocking the event
  loop. Registration uploads have bounded size and validated PDF/PNG/JPEG
  signatures; client filenames are not used as filesystem paths.
- Users can create an account before paying. The selected plan determines
  whether checkout uses the online terms or the signed agreement flow.
- Six additive SQL indexes are applied on startup (`checkfirst=True`). Large
  production PostgreSQL installations should create equivalent indexes
  concurrently during a maintenance window instead of startup.
- Rust was not introduced: measurements identified HTML duplication, blocking
  work, repeated third-party resources, and DB access patterns, not a template
  rendering CPU bottleneck.

### Isolated visual preview

```powershell
$env:PYTHONPATH = "G:\SafeOrbit;G:\SafeOrbit\tests"
.\.venv\Scripts\python.exe -m uvicorn preview_server:app --host 127.0.0.1 --port 8011
```

This is a **synthetic, in-memory preview**, not the real workspace. Routes:
`/login`, `/register`, `/__preview/workspace`,
`/__preview/mobile?view=login`, and `/__preview/mobile?view=workspace`.
Never deploy `tests/preview_server.py` or expose it beyond loopback.

Reproduce frontend measurements:

```powershell
$env:PYTHONPATH = "G:\SafeOrbit;G:\SafeOrbit\tests"
.\.venv\Scripts\python.exe tests\benchmark_frontend.py
```

The benchmark writes `qa/performance.json`. These are warm in-process timings,
not network latency, production capacity, or a substitute for load testing.

The existing `.env` is read from the project directory, not the terminal's
current directory. When `DATABASE_URL` is absent, `local.db` is created in the
project directory. `/` serves the public home page, and `/login` opens the sign-in form.

Do not commit `.env`, database files, uploads, or session secrets.

## Authentication configuration

- Set `SECRET_KEY` to a private, high-entropy value.
- With `ENVIRONMENT=production` (or `prod`), an absent or known-default session
  secret causes startup to fail, and session cookies require HTTPS.
- For local development without `SECRET_KEY`, the application creates a
  persistent, ignored `.session-secret` file. Keep it private.
- No admin account with a built-in password is created automatically.
  To provision a new admin deliberately, set `BOOTSTRAP_ADMIN_PASSWORD` and,
  optionally, `BOOTSTRAP_ADMIN_USERNAME` (default `admin`). This only creates a
  missing account; it does not reset existing credentials. Remove the bootstrap
  password from the deployment environment after provisioning.
- `/login-demo` opens an isolated CRM workspace with sample data. Demo edits expire after one hour of inactivity and are stored only in the serving process. Deploy with a single worker or sticky sessions for consistent demo access.
  Leave this disabled for real customer data.
- Existing accounts and password hashes are preserved. New password hashes
  prehash with SHA-256 before bcrypt, avoiding bcrypt's 72-byte input limit.
- Existing default-password/admin or demo accounts are **not** deleted or reset
  by these fixes. Audit them before exposing an existing installation.

### Google and Apple business sign-in

Social sign-in is optional. Configure each provider in the production secret store.
On SafeOrbit, the callback origin defaults to `https://safeorbit.com.pl`. To test
using another deployment, set `SOCIAL_AUTH_ORIGIN` to that exact origin and
allow it in the provider console. Apple web authentication requires HTTPS.

| Provider | Environment variables | Production callback |
| --- | --- | --- |
| Google | `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | `https://safeorbit.com.pl/login/social/google/callback` |
| Apple | `APPLE_OAUTH_CLIENT_ID` (Services ID), `APPLE_OAUTH_TEAM_ID`, `APPLE_OAUTH_KEY_ID`, `APPLE_OAUTH_PRIVATE_KEY` | `https://safeorbit.com.pl/login/social/apple/callback` |

Create a Google web OAuth client and configure the Google Auth Platform consent
screen for the intended audience. For Apple, associate the Services ID with a
primary App ID that has Sign in with Apple enabled. Register the domain and
return URL. Store the Apple `.p8` private key as a multiline secret (escaped
newlines also work). Keep both providers' credentials out of Git.

Once enabled, the corresponding buttons appear on login and registration at
the configured origin. A new owner still enters the business name and chooses
the industry and plan. Existing spaces use their original login method. A
matching provider email does not link an existing account automatically.
Verify both providers with real owner test accounts after enabling them.

## API changes

- `/api/v1/health` and `/api/v1/webhooks/events` require valid tenant API
  credentials. Health checks also accept an authenticated tenant session.
- Deactivated businesses cannot use saved sessions or API keys.
- Appointment customer/master IDs must belong to the authenticated business.
- `Idempotency-Key` is scoped to the business and appointment-create operation.
  A retry returns the full original response. A changed payload returns `409`.
  Reservations expire after the existing one-hour lifetime. The appointment
  and response reservation commit in the same transaction.

## Verification

### Industry workspaces and marketplace

- Owners enter through `/workspace`. Industry presets determine module
  entitlements. The constructor has 100 built-in modules and supports custom tables.
  Its 74 additional modules include 30 calculators, 30 registers, and 14 data tools.
- Existing businesses can publish a categorized profile and portfolio through
  `/workspace/listing`. The customer directory is `/maistry`. Signed-in
  customers can save listed businesses.
- Customer and business accounts support registration and sign-in with a password.
  Set `AUTH_SMS_TOKEN` and `AUTH_SMS_SENDER` when TurboSMS is ready to add SMS
  verification to signup and phone-based sign-in. The previous
  `MARKETPLACE_SMS_TOKEN` and `MARKETPLACE_SMS_SENDER` names remain supported.
  Unverified directory bookings keep contact numbers separate from existing CRM
  guest identities and automatic reminders.
- The EUR monthly Creem products for the new plans are
  `CREEM_COMMERCE_MONTHLY_PRODUCT_ID` (€14.90),
  `CREEM_WORKSHOP_MONTHLY_PRODUCT_ID` (€12.90), and
  `CREEM_CUSTOM_MONTHLY_PRODUCT_ID` (€19.80). Checkout for a new plan requires
  either approved online terms or a plan-specific signed agreement. For the
  signed-document flow, set the corresponding `CREEM_COMMERCE_TERMS_FILE`,
  `CREEM_PRODUCTION_TERMS_FILE`, or `CREEM_CUSTOM_TERMS_FILE` to the reviewed
  agreement filename in `static/`.
- Configure the production Creem webhook at `/billing/creem/events` with
  `CREEM_WEBHOOK_SECRET`. For Commerce, Workshop and Constructor, set
  `CREEM_ONLINE_TERMS_VERSION` to the exact version approved for publication.
  Version `2026-11-26` in `templates/auth/creem-offer.html` is approved and
  published. Enable each new version after approval.
  The online flow stores consent before checkout and activates the workspace
  upon confirmation of the paid subscription and its billing period.
  Business, Business Pro and the signed-document flow use their existing
  approval step. Synced
  subscriptions control access on pause, on the end of the paid period,
  and after a confirmed renewal. Existing subscriptions without a mapped
  checkout remain in the original manual flow.
- The checkout monitor offers a downloadable Playwright scenario and GitHub
  Actions workflow. Configure selectors for the cart and delivery screens and
  stop before submitting orders. For a continuous local run, add `--watch`
  and set `intervalMinutes`. Each run reports its result and a failure
  screenshot when available. Workspaces with Telegram notifications enabled
  receive a message on failure and recovery.
- The public SafeOrbit production monitor is scheduled in GitHub Actions every
  30 minutes. It checks the mobile home page, marketplace search, registration
  forms, pricing, live subscription terms, and the schedule audit example with
  read-only requests.
- The superadmin campaign report at `/superadmin/campaigns` groups tagged visits
  by source and campaign. It follows each captured visit through registration,
  Creem checkout creation, and the first verified recurring payment. Link
  previews and repeated visits from the same signed browser session on the same
  day are filtered.
- `/superadmin/creem-check` compares Creem's configured products with published
  prices and billing periods using read-only requests.
- Reconciliation shows expected and received totals. Invoice comparison
  normalizes g/kg and ml/l across pack sizes. Feed validation can save a
  corrected XML copy using reference prices and availability. The cutting
  tool accepts rectangular offcuts. Preflight supports revocable links for
  clients to inspect a PDF against a print profile without saving the upload.
- Tender comparison accepts a public Prozorro API reference and compares
  published document revisions between saved checks. Change approvals can
  be grouped by project. Car comparison accepts Excel or direct form entry
  and sorts by price, mileage, or model year.
- Family audio is private by default. Optionally configure
  `WORKSPACE_TRANSCRIPTION_KEY` for Groq transcription, or reuse the service's
  configured `GROQ_API_KEY`. The workspace owner
  explicitly sends a recording for transcription or creates a revocable
  sharing link and QR codes.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe test_syntax.py
.\.venv\Scripts\python.exe -m pip check
```

Tests use a separate in-memory SQLite database, replace background loops and
outgoing webhooks with local mocks, and use dummy credentials. They do not
connect to the database in `.env`, send messages, or call AI services.

See `QA_REPORT.md` for the scope and limitations of the latest verification.
