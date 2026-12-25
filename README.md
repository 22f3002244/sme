# SortMyEntries

Flask and SQLAlchemy ticket marketplace. Local development uses SQLite and
private filesystem storage. Production is designed for EC2, RDS PostgreSQL,
private S3 uploads, CloudFront static delivery, SES order updates, Lambda
scheduled jobs, and CloudWatch logs.

## Local setup

1. Use Python 3.10 or later.
2. Create and activate a virtual environment, then install dependencies:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` (`Copy-Item .env.example .env` in
   PowerShell). Replace the placeholder application secrets and set
   `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `ADMIN_EMAILS`. Generate a
   Flask session secret and a Fernet key with:

   ```powershell
   py -c "import secrets; print(secrets.token_hex(32))"
   py -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Put the generated values in `.env` as `FLASK_SECRET_KEY` and
   `DATA_ENCRYPTION_KEY`, respectively. Keep the Fernet key backed up and
   private: losing or changing it makes stored UPI data unreadable. For local
   HTTP, keep `SITE_URL=http://localhost:5000` and
   `COOKIE_SECURE=false`; secure-only cookies prevent the Google OAuth state
   from being sent back to an HTTP localhost callback. In development, OAuth
   uses the host you opened the app with. In Google Cloud Console, configure
   the matching callback as an authorized redirect URI (for example,
   `http://localhost:5000/auth/google/callback` or
   `http://127.0.0.1:5000/auth/google/callback`) for a Web application OAuth
   client. Register both if you use both hosts.
4. To test checkout and seller payouts, set Cashfree sandbox credentials and
   the `CASHFREE_BUSINESS_TYPE` value provided for the Easy Split account. Do
   not use production credentials locally. The app can start and Google sign-in
   can be tested without Cashfree credentials, but payment flows need the
   sandbox account configuration.
5. Run the development app:

   ```powershell
   python -m flask --app app run --debug
   ```

   Open `http://localhost:5000`. Visit `/auth/google` to test sign-in; the
   browser will return to the callback registered above. Stop the server with
   Ctrl+C. The development app initializes its SQLite schema automatically on
   startup.

The database defaults to SQLite at `instance/sortmyentries.db`. Local uploads
are stored under `instance/private`; configure `S3_BUCKET` to use S3 instead.
Production requires a PostgreSQL `DATABASE_URL` with TLS, a private S3 bucket,
an AWS region, a verified SES sender, and an HTTPS CloudFront URL.

For a fresh database, initialize the schema explicitly with
`flask --app app init-db`. Production app startup does not run schema DDL.
When upgrading an existing PostgreSQL database, apply the migrations in order
before restarting. `migrations/004_availability_and_dispute_proofs.sql` adds the
seller-availability order status and private proof ownership/type metadata.
`migrations/005_sport_category.sql` replaces the Cricket category with Sport.
`migrations/006_seller_quote_event_time.sql` adds the seller-supplied event time
to quotes; buyers provide only the event date.
`migrations/007_admin_controls.sql` adds seller approval/suspension controls and
admin/operations audit tables.
For an existing reverse-marketplace SQLite database, run
`python migrations/004_availability_and_dispute_proofs_sqlite.py` with
`DATABASE_URL` pointing to that database. The migration upgrades empty legacy
listing-based order/proof tables; it stops without changes if those legacy tables
contain records that cannot be mapped safely to buyer asks and seller quotes.
Then run `python migrations/005_sport_category_sqlite.py` to migrate the ask
category constraint and any existing cricket asks, followed by
`python migrations/006_seller_quote_event_time_sqlite.py` and
`python migrations/007_admin_controls_sqlite.py`.

## AWS production deployment

- **EC2:** Run the Flask WSGI app behind HTTPS via CloudFront (and preferably
  an Application Load Balancer). Start it with
  `gunicorn --workers 2 --bind 0.0.0.0:8000 --access-logfile - --error-logfile - wsgi:app`.
  The `/healthz` endpoint checks the RDS connection for load-balancer health
  checks. Flask accepts request bodies up to 65 MiB for buyer dispute evidence;
  configure any Nginx or other reverse proxy in front of Gunicorn to accept at
  least 65 MiB as well (for Nginx, `client_max_body_size 65m;`).
- **RDS:** Set `DATABASE_URL` to
  `postgresql+psycopg://USER:PASSWORD@HOST:5432/DB?sslmode=require`. Allow
  PostgreSQL ingress only from the EC2 and Lambda security groups. Run
  `flask --app app init-db` once for a fresh database, and apply the documented
  SQL migrations when upgrading an existing schema. Do not use SQLite in
  production.
- **S3:** Set `S3_BUCKET` and keep Block Public Access enabled. The app stores
  booking proofs and buyer/seller transfer evidence under private prefixes.
  EC2 needs `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`,
  `s3:DeleteObjectVersion`, and `s3:ListBucketVersions` for `private/*`; Lambda
  has version-list/delete permissions limited to `private/proofs/*`.
  Attach IAM roles to EC2 and Lambda; do not put AWS access keys in `.env`.
  Optionally set `S3_SSE_KMS_KEY_ID` when the bucket uses a customer-managed KMS
  key; then grant the EC2 role the corresponding KMS encrypt/decrypt/data-key
  permissions. To move existing local uploads, make those files available to
  the app host and run `flask --app app migrate-private-uploads-to-s3` against
  the production database before switching traffic. The migration keeps local
  source files in place for verification.
- **CloudFront:** Set `CLOUDFRONT_URL` to the distribution URL. Route dynamic
  requests to the Flask origin with cookies and POST methods forwarded, and
  disable caching for dynamic routes. Cache only `/static/*` (GET/HEAD). Forward
  the `v` query parameter to the cache key when using `STATIC_ASSET_VERSION`.
  Never expose the private S3 upload prefixes through CloudFront.
- **SES:** Verify `SES_FROM_EMAIL` in the same AWS region and request production
  access if the account is still in the SES sandbox. The EC2 role needs
  `ses:SendEmail` for that identity. Order status emails respect each user's
  email-notification preference. Account notification preferences are limited
  to email and WhatsApp; WhatsApp delivery requires a provider integration and
  is not currently enabled.
- **Lambda:** `template.yaml` defines EventBridge schedules: payment/refund
  reconciliation every five minutes and proof cleanup daily at 03:00 India
  time. Build and deploy with AWS SAM:

  ```powershell
  sam build --template-file template.yaml
  sam deploy --guided
  ```

  Keep secret parameter values out of committed `samconfig.toml` files. Lambda
  runs in subnets that can reach RDS and S3; the payment task also needs
  outbound HTTPS access to Cashfree (for example through a NAT gateway).
  Configure RDS ingress from the Lambda security group and an S3 VPC endpoint
  or NAT route for S3 access.
- **CloudWatch:** Lambda logs are sent to CloudWatch automatically. Install the
  CloudWatch Agent on EC2 and collect the Gunicorn/systemd application and
  access logs. Monitor `/healthz`, application errors, Lambda failures, and RDS
  connections.

Production startup requires `APP_ENV=production`, HTTPS `SITE_URL` and
`CLOUDFRONT_URL`, `COOKIE_SECURE=true`, stable `FLASK_SECRET_KEY` and valid
`DATA_ENCRYPTION_KEY`, `AWS_REGION`, `S3_BUCKET`, `SES_FROM_EMAIL`, Google OAuth
credentials, Cashfree credentials/business type, `ADMIN_EMAILS`, and an RDS
PostgreSQL URL with TLS. Use AWS Secrets Manager or secure deployment-time
environment injection for secrets. Do not commit them.

## Seller screen recording

On the Sell page, the seller must click **Record screen** and choose the screen
or window containing the booking. The recording is video-only, limited to three
minutes, and stops when the seller uses the browser's native **Stop sharing**
control; it then attaches to the form with a preview. The seller can remove it
and record again. The video uploads privately with the listing when **Submit
for review** is clicked. The recording file and its database record are
automatically deleted 15 days after the event by the daily Lambda job.
Recordings stay available while an open dispute is unresolved. Screen capture
requires HTTPS or localhost and a supporting browser; manual video upload
remains available.

## Cashfree and operations

For each order, the buyer pays a 5% platform fee on top of the ticket subtotal;
the seller pays a 3% commission deducted from their payout. Both fees are
rounded to the nearest paise and are stored with the order. The Cashfree vendor
split sends the seller's net amount, while refunds return the buyer's full
checkout amount.

Configure Cashfree to send `PAYMENT_SUCCESS_WEBHOOK` and refund status events to
`https://your-domain.example/webhooks/cashfree`. The webhook signature is
verified against the raw request body. Set `SITE_URL` to your public HTTPS
origin and register `https://your-domain.example/auth/google/callback` as the
Google callback when deployed.

The Lambda payment reconciliation job releases deals after 30 minutes without
seller availability confirmation or buyer payment, refunds overdue transfers,
and retries pending refunds. Buyer dispute evidence is limited to a 50 MiB
video and a 10 MiB image, validated by file signatures and stored privately.
Seller payouts require Cashfree
Easy Split vendor onboarding and admin settlement release. An admin must verify
the actual settlement in Cashfree before recording its UTR.

`ADMIN_EMAILS` assigns the admin role to matching verified Google accounts at
sign-in. Restrict this setting to trusted addresses. For production, set
`APP_ENV=production`, `SITE_URL` to an HTTPS origin, `COOKIE_SECURE=true`, and
`FLASK_SECRET_KEY` to a random secret of at least 32 characters. Production
startup rejects insecure cookie/public-URL settings or a missing/weak session
secret; HSTS is enabled for production responses.
