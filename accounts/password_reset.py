"""Explicitly enabled, rate-limited account recovery with a trusted link origin."""
import json
import logging
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.contrib.auth import views as auth_views
from django.contrib.auth.forms import PasswordResetForm
from django.core.mail import EmailMultiAlternatives
from django.db.models import F
from django.http import HttpResponseRedirect
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import PasswordResetBudget

logger = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reset_origin():
    """Require an explicit HTTPS origin belonging to this deployment."""
    if not settings.CRM_PASSWORD_RESET_ENABLED or not settings.CRM_PASSWORD_RESET_FROM:
        return None
    if not (settings.CRM_PASSWORD_RESET_RESEND_API_KEY or settings.EMAIL_HOST):
        return None
    try:
        origin = urlsplit(settings.CRM_PASSWORD_RESET_BASE_URL)
        host = origin.hostname
        port = origin.port
    except ValueError:
        return None
    if (
        origin.scheme != "https" or not host or origin.username or origin.password
        or port not in (None, 443) or origin.path not in ("", "/")
        or origin.query or origin.fragment or host not in settings.ALLOWED_HOSTS
    ):
        return None
    return host


def consume_budget(email, remote_addr):
    hour = int(timezone.now().timestamp()) // 3600
    # Count all attempts, including unknown email addresses. Do not trust arbitrary
    # forwarded IP headers; REMOTE_ADDR can be shared by a trusted reverse proxy.
    limits = (
        ("global", "all", 100),
        ("peer", remote_addr or "unknown", 30),
        ("address", email.strip().casefold(), 3),
    )
    PasswordResetBudget.objects.filter(hour__lt=hour - 1).delete()
    for namespace, value, limit in limits:
        key = salted_hmac("crm.password-reset-budget", f"{hour}:{namespace}:{value}", algorithm="sha256").hexdigest()
        PasswordResetBudget.objects.get_or_create(key=key, defaults={"hour": hour})
        if not PasswordResetBudget.objects.filter(key=key, count__lt=limit).update(count=F("count") + 1):
            return False
    return True


class CRMPasswordResetForm(PasswordResetForm):
    def send_mail(self, subject_template_name, email_template_name, context, from_email, to_email, html_email_template_name=None):
        subject = "".join(render_to_string(subject_template_name, context).splitlines())
        body = render_to_string(email_template_name, context)
        try:
            if settings.CRM_PASSWORD_RESET_RESEND_API_KEY:
                request = Request(
                    "https://api.resend.com/emails",
                    data=json.dumps({"from": from_email, "to": [to_email], "subject": subject, "text": body}).encode("utf-8"),
                    headers={
                        "Authorization": "Bearer " + settings.CRM_PASSWORD_RESET_RESEND_API_KEY,
                        "Content-Type": "application/json",
                        "User-Agent": "NewNeighborsCRM/PasswordRecovery",
                    },
                    method="POST",
                )
                with build_opener(NoRedirect()).open(request, timeout=10) as response:
                    if not 200 <= response.status < 300:
                        raise RuntimeError("Email provider rejected delivery.")
            else:
                EmailMultiAlternatives(subject, body, from_email, [to_email]).send()
        except Exception:
            # Never expose delivery problems to the requester or log the reset
            # link, recipient address, credential, or provider error body.
            logger.warning("Password reset email delivery failed.")


class PasswordResetRequestView(auth_views.PasswordResetView):
    form_class = CRMPasswordResetForm
    template_name = "registration/crm_password_reset_form.html"
    email_template_name = "registration/password_reset_email.txt"
    subject_template_name = "registration/password_reset_subject.txt"

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response["Referrer-Policy"] = "same-origin"
        return response

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "reset_available": bool(reset_origin())}

    def form_valid(self, form):
        origin = reset_origin()
        if not origin:
            return self.render_to_response(self.get_context_data(form=form), status=503)
        if consume_budget(form.cleaned_data["email"], self.request.META.get("REMOTE_ADDR")):
            form.save(
                domain_override=origin,
                use_https=True,
                request=self.request,
                from_email=settings.CRM_PASSWORD_RESET_FROM,
                email_template_name=self.email_template_name,
                subject_template_name=self.subject_template_name,
                extra_email_context={"site_name": "New Neighbors CRM"},
            )
        # Identical response for unknown addresses, throttled requests, and delivery failures.
        return HttpResponseRedirect(self.get_success_url())


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    template_name = "registration/crm_password_reset_confirm.html"
    post_reset_login = False

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        # The initial URL contains a secret token; Django redirects to a
        # token-free set-password URL before displaying the form. The form
        # must allow same-origin referrers for HTTPS CSRF validation.
        response["Referrer-Policy"] = (
            "same-origin" if kwargs.get("token") == self.reset_url_token else "no-referrer"
        )
        return response
