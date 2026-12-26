# Site watch

Automated 24/7 website health monitor running on GitHub Actions every 10 minutes.

Checks 11 websites (front pages, 5 contact form endpoints, 1 car feed, and optionally Vercel runtime error logs). Alerts via Gmail SMTP and a signed webhook when a problem persists for 2 consecutive runs, and sends a recovery notice when fixed.

## Secrets (configured in repository Actions secrets)
- `SMTP_PASSWORD` — Gmail app password for `martin@nettsidebyra.com`
- `GROK_WEBHOOK_SECRET` — HMAC-SHA256 signing secret for webhook notifications
- `VERCEL_TOKEN` *(optional)* — Vercel personal access token for checking production runtime logs
