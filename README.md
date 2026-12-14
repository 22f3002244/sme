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
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and set the application secrets,
   `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `ADMIN_EMAILS`. Generate a
   Fernet key with:

   ```powershell
   py -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Keep this key backed up and private: losing or changing it makes stored UPI
   data unreadable. Configure
   `http://localhost:5000/auth/google/callback` as a Google OAuth redirect URI.
4. Set Cashfree sandbox credentials and the `CASHFREE_BUSINESS_TYPE` value
   provided for the Easy Split account. Do not use production credentials until
   payment and seller settlement flows have been verified.
5. Run the development app:

   ```powershell
   flask --app app run --debug
   ```

The database defaults to SQLite at `instance/sortmyentries.db`. Local uploads
are stored under `instance/private`; configure `S3_BUCKET` to use S3 instead.
Production requires a PostgreSQL `DATABASE_URL` with TLS, a private S3 bucket,
an AWS region, a verified SES sender, and an HTTPS CloudFront URL.

For a fresh database, initialize the schema explicitly with
`flask --app app init-db`. Production app startup does not run schema DDL.
If upgrading a database created by the earlier app version, apply
`migrations/001_platform_fees.sql` once before restarting. Existing orders are
backfilled with zero fees so historical totals and payouts remain unchanged.

## AWS production deployment

- **EC2:** Run the Flask WSGI app behind HTTPS via CloudFront (and preferably
  an Application Load Balancer). Start it with
  `gunicorn --workers 2 --bind 0.0.0.0:8000 --access-logfile - --error-logfile - wsgi:app`.
  The `/healthz` endpoint checks the RDS connection for load-balancer health
  checks.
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
  email-notification preference.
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

The Lambda payment reconciliation job cancels stale unpaid checkouts, refunds
overdue transfers, and retries pending refunds. Seller payouts require Cashfree
Easy Split vendor onboarding and admin settlement release. An admin must verify
the actual settlement in Cashfree before recording its UTR.

`ADMIN_EMAILS` assigns the admin role to matching verified Google accounts at
sign-in. Restrict this setting to trusted addresses. For production, set
`APP_ENV=production`, `SITE_URL` to an HTTPS origin, `COOKIE_SECURE=true`, and
`FLASK_SECRET_KEY` to a random secret of at least 32 characters. Production
startup rejects insecure cookie/public-URL settings or a missing/weak session
secret; HSTS is enabled for production responses.
