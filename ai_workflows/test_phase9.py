import io
import json
import os
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Membership, Workspace
from .models import LeadPilotReview


class Phase9Tests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("operator")
        self.workspace = Workspace.objects.create(name="Sandbox", kind="solo")
        self.member = Membership.objects.create(
            user=self.owner, workspace=self.workspace, role=Membership.OWNER,
        )
        self.client.force_login(self.owner)
        self.url = reverse("leadpilot_phase9")
        self.project = str(uuid4())
        self.run = str(uuid4())
        self.token = uuid4().hex
        workspace = str(self.workspace.pk)
        self.enterContext(self.settings(
            LEADPILOT_PHASE9_TEST_WORKSPACE_ID=workspace,
            LEADPILOT_CRM_WORKSPACE_ID=workspace,
            LEADPILOT_PHASE9_PROJECT_UUID=self.project,
            LEADPILOT_AUTOMATION_ENABLED=False,
        ))
        self.enterContext(patch.dict(os.environ, LEADPILOT_CRM_WORKSPACE_ID=workspace,
                                     LEADPILOT_BRIDGE_URL="https://bridge.invalid",
                                     LEADPILOT_BRIDGE_TOKEN=self.token))
        self.network = self.enterContext(patch("ai_workflows.leadpilot_bridge.urlopen"))

    def respond(self, **fields):
        data = {"run_id": self.run, "status": "approved", **fields}
        self.network.return_value = io.BytesIO(json.dumps(data).encode())

    def start(self):
        ticket = self.client.get(self.url).context["ticket"]
        self.form = {"ticket": ticket, "operation": "start", "lead": "123", "summary": "ignored"}
        self.respond(status="queued")
        self.client.post(self.url, self.form)
        self.review = LeadPilotReview.objects.get()
        self.refresh = reverse("leadpilot_refresh", args=[self.review.pk])

    def test_fixed_authenticated_payload_and_replay(self):
        self.start()
        first = self.network.call_args.args[0]
        self.assertEqual(first.get_header("Authorization"), "Bearer " + self.token)
        self.assertEqual(first.full_url, "https://bridge.invalid/integrations/new-neighbors/reviews")
        self.assertIsNone(self.review.lead_id)
        self.assertIsNone(self.review.transaction_id)
        self.assertRegex(self.review.reference, rf"^phase9:{self.project}:[a-f0-9]{{32}}$")
        self.assertEqual(json.loads(first.data), {
            "kind": "lead", "reference": self.review.reference,
            "title": "Synthetic seller", "summary": "Fictional, no contact or consent",
        })
        self.client.post(self.url, self.form)
        self.network.assert_called_once()
        repeat = {"operation": "repeat", "id": self.review.pk}
        self.respond()
        page = self.client.post(self.url, repeat, follow=True)
        self.assertContains(page, "Idempotency confirmed")
        self.assertNotContains(page, self.token)
        self.assertEqual(self.network.call_args.args[0].data, first.data)
        self.respond(run_id=str(uuid4()))
        self.assertContains(self.client.post(self.url, repeat, follow=True), "Idempotency failed")
        self.assertEqual(LeadPilotReview.objects.get().remote_run_id, self.run)

    def test_poll_after_approval_and_reject_invalid_snapshots(self):
        self.start()
        self.respond(actions=[{"action_id": "a", "status": "pending"}])
        self.client.post(self.refresh)
        request = self.network.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertTrue(request.full_url.endswith("/reviews/" + self.run))
        self.assertEqual(request.get_header("Authorization"), "Bearer " + self.token)
        self.respond(actions=[{"action_id": "b", "status": "rejected"},
                              {"action_id": "a", "status": "executed"}])
        page = self.client.post(self.refresh, follow=True)
        for value in ("approved", "executed", "rejected", self.run, "<code>a</code>"):
            self.assertContains(page, value)
        for invalid in ({"run_id": str(uuid4()), "actions": []}, {"actions": [{}]}, {},
                        {"actions": [{"action_id": "b", "status": "pending"}] * 2}):
            self.respond(status="failed", **invalid)
            self.client.post(self.refresh)
            self.review.refresh_from_db()
            self.assertTrue(self.review.actions_settled)
            self.assertEqual(self.review.status, "approved")
            self.assertEqual(self.review.action_statuses, {"a": "executed", "b": "rejected"})

    def test_owner_only_and_workspace_isolation(self):
        self.start()
        self.network.reset_mock()
        self.member.role = Membership.AGENT
        self.member.save()
        self.assertNotContains(self.client.get(reverse("ai_workbench")), self.run)
        self.assertEqual(self.client.post(self.refresh).status_code, 404)
        self.assertEqual(self.client.post(self.url, self.form).status_code, 404)
        self.member.role = Membership.OWNER
        self.member.save()
        other = Workspace.objects.create(name="Foreign", kind="solo")
        self.review.workspace = other
        self.review.save()
        self.assertEqual(self.client.post(self.url, {"operation": "repeat", "id": self.review.pk}).status_code, 404)
        self.assertEqual(self.client.post(self.refresh).status_code, 404)
        self.network.assert_not_called()

    def test_fail_closed(self):
        self.assertEqual(Client().get(self.url).status_code, 302)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(self.url).status_code, 403)
        for config in ({"LEADPILOT_PHASE9_TEST_WORKSPACE_ID": ""},
                       {"LEADPILOT_CRM_WORKSPACE_ID": "other"},
                       {"LEADPILOT_AUTOMATION_ENABLED": True},
                       {"LEADPILOT_PHASE9_PROJECT_UUID": "bad"}):
            with self.settings(**config):
                self.assertEqual(self.client.get(self.url).status_code, 404)
                self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"operation": "start", "ticket": "fake"}).status_code, 400)
        self.network.assert_not_called()

    def test_hold_is_visible_without_retry_or_secret(self):
        self.network.side_effect = HTTPError("https://bridge.invalid", 423, self.token, {}, None)
        self.start()
        page = self.client.get(self.url)
        self.assertContains(page, "on hold (423)")
        self.assertNotContains(page, self.token)
        self.assertEqual(self.review.status, "unconfirmed")
        self.network.assert_called_once()

    def test_credential_echo_is_discarded(self):
        self.start()
        self.respond(actions=[{"action_id": self.token, "status": "pending"}])
        page = self.client.post(self.refresh, follow=True)
        self.assertNotContains(page, self.token)
        self.assertContains(page, "Unsafe bridge response discarded")
        self.review.refresh_from_db()
        self.assertEqual(self.review.action_statuses, {})
