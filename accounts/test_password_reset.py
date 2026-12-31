import json
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import PasswordResetBudget


@override_settings(
    CRM_PASSWORD_RESET_ENABLED=True,
    CRM_PASSWORD_RESET_BASE_URL="https://crm.example.test",
    CRM_PASSWORD_RESET_FROM="support@example.test",
    CRM_PASSWORD_RESET_RESEND_API_KEY="",
    EMAIL_HOST="smtp.example.test",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    ALLOWED_HOSTS=["testserver", "crm.example.test"],
)
class PasswordResetTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="test_owner", email="owner@example.test", password="BeforeReset!36"
        )
        self.url = reverse("password_reset")

    def test_login_link_and_disabled_state(self):
        self.assertContains(self.client.get(reverse("login")), self.url)
        self.assertTemplateUsed(self.client.get(self.url), "registration/crm_password_reset_form.html")
        with override_settings(CRM_PASSWORD_RESET_ENABLED=False):
            self.assertContains(self.client.get(self.url), "not configured yet")
            self.assertEqual(self.client.post(self.url, {"email": self.user.email}).status_code, 503)
        self.assertEqual(len(mail.outbox), 0)

    def test_password_changes_only_after_valid_one_time_link(self):
        self.assertRedirects(self.client.post(self.url, {"email": self.user.email}), reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        link = re.search(r"https://crm\.example\.test(/accounts/reset/\S+)", mail.outbox[0].body).group(1)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("BeforeReset!36"))
        confirm = self.client.get(link)
        self.assertEqual(confirm.status_code, 302)
        self.assertEqual(confirm["Referrer-Policy"], "no-referrer")
        self.assertNotIn(link, confirm.url)
        response = self.client.post(confirm.url, {"new_password1": "AfterReset!59", "new_password2": "AfterReset!59"})
        self.assertRedirects(response, reverse("password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("AfterReset!59"))
        invalid = self.client.get(link, follow=True)
        self.assertContains(invalid, "Reset link unavailable")
        self.assertTemplateUsed(invalid, "registration/crm_password_reset_confirm.html")
        self.assertTemplateUsed(self.client.get(reverse("password_reset_done")), "registration/crm_password_reset_done.html")
        self.assertTemplateUsed(self.client.get(reverse("password_reset_complete")), "registration/crm_password_reset_complete.html")
        self.assertTrue(self.client.login(username=self.user.username, password="AfterReset!59"))

    def test_unknown_inactive_unusable_and_throttled_receive_generic_response(self):
        get_user_model().objects.create_user("inactive", email="inactive@example.test", password="Password!5", is_active=False)
        get_user_model().objects.create_user("unusable", email="unusable@example.test", password=None)
        for address in ("unknown@example.test", "inactive@example.test", "unusable@example.test"):
            self.assertRedirects(self.client.post(self.url, {"email": address}), reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)
        for _ in range(4):
            self.assertRedirects(self.client.post(self.url, {"email": self.user.email}), reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 3)
        self.assertFalse(PasswordResetBudget.objects.filter(key__contains=self.user.email).exists())

    def test_host_must_be_explicit_and_https(self):
        for origin in ("http://crm.example.test", "https://other.example.test", "https://crm.example.test/redirect"):
            with override_settings(CRM_PASSWORD_RESET_BASE_URL=origin):
                self.assertEqual(self.client.post(self.url, {"email": self.user.email}).status_code, 503)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(CRM_PASSWORD_RESET_RESEND_API_KEY="test-only-token", EMAIL_HOST="")
    @patch("accounts.password_reset.build_opener")
    def test_https_provider_sends_same_canonical_reset_link(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        self.assertRedirects(self.client.post(self.url, {"email": self.user.email}), reverse("password_reset_done"))
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.resend.com/emails")
        payload = json.loads(request.data)
        self.assertEqual(payload["to"], [self.user.email])
        self.assertIn("https://crm.example.test/accounts/reset/", payload["text"])
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(CRM_PASSWORD_RESET_RESEND_API_KEY="test-only-token")
    @patch("accounts.password_reset.build_opener")
    def test_delivery_error_does_not_leak_account_or_provider_details(self, opener):
        opener.return_value.open.side_effect = OSError("sensitive provider detail")
        with self.assertLogs("accounts.password_reset", level="WARNING") as logs:
            response = self.client.post(self.url, {"email": self.user.email})
        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertNotIn("sensitive provider detail", "\n".join(logs.output))
