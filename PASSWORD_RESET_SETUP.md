# CRM password recovery

The public login page includes a Forgot password? link. The reset email form
is disabled until it is explicitly configured. Reset email never enables
CRM notifications or LeadPilot automation.

## Render free web services

Render blocks the common outbound SMTP ports on free web services. Use a
transactional HTTPS email API (this implementation supports Resend) or existing
SMTP on a service/network that permits it.

On the intended CRM service, configure:

- `CRM_PASSWORD_RESET_ENABLED=true`
- `CRM_PASSWORD_RESET_BASE_URL=https://newneighborscrm-staging.onrender.com`
  for staging, or the exact production HTTPS origin for production. The
  hostname must be explicitly included in that deployment's `ALLOWED_HOSTS`.
- `CRM_PASSWORD_RESET_FROM`: an address verified with your chosen email provider
- `CRM_PASSWORD_RESET_RESEND_API_KEY`: a sending API key if using Resend
  (otherwise leave blank and configure the existing `CRM_EMAIL_HOST` and SMTP
  settings on a compatible network).

Use separate staging/production secrets. Never put API keys into source
control. No provider account or credentials are created by this change.
On Resend's test sender, only permitted recipients can receive messages;
use a verified sending domain for normal users. See
https://resend.com/docs/api-reference/emails/send-email and
https://render.com/docs/outbound-connections.

Deploy with the standard migration step. Test with an account you own
and can receive mail for. Check that the message has the correct HTTPS
host and that the password link works only once and expires after one
hour. Unknown, inactive, and unusable-password accounts do not receive
links. The public response is intentionally generic and requests are
rate-limited in the database. Never use a customer address for testing.

If your initial staging superuser password was never changed, the
`DJANGO_SUPERUSER_PASSWORD` environment setting may still contain it.
Changing that setting alone will **not** reset an existing user's password.
