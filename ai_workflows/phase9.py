"""Manual acceptance only. No customer subjects, approval or dispatch endpoints."""
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from accounts.access import single_workspace_for
from accounts.models import Membership
from .leadpilot_bridge import LeadPilotBridgeError, synthetic_seller
from .models import LeadPilotReview


def project_prefix(user, workspace):
    if (settings.LEADPILOT_AUTOMATION_ENABLED
            or str(workspace.pk) != settings.LEADPILOT_PHASE9_TEST_WORKSPACE_ID
            or str(workspace.pk) != settings.LEADPILOT_CRM_WORKSPACE_ID
            or not workspace.memberships.filter(user=user, is_active=True, role=Membership.OWNER).exists()):
        return None
    try:
        return f"phase9:{UUID(settings.LEADPILOT_PHASE9_PROJECT_UUID)}:"
    except ValueError:
        return None


@login_required
@require_http_methods(["GET", "POST"])
def verification(request):
    workspace = single_workspace_for(request.user)
    prefix = project_prefix(request.user, workspace)
    if not prefix:
        raise Http404
    reviews = LeadPilotReview.objects.filter(
        workspace=workspace, reference__startswith=prefix, lead=None, transaction=None,
    )
    signer = signing.TimestampSigner(salt=f"phase9:{workspace.pk}:{request.user.pk}")
    if request.method == "GET":
        return render(request, "ai_workflows/phase9.html", {
            "ticket": signer.sign(prefix + uuid4().hex),
            "reviews": reviews.order_by("-created_at"),
        })

    operation = request.POST.get("operation")
    if operation == "start":
        try:
            reference = signer.unsign(request.POST.get("ticket", ""), max_age=1800)
        except signing.BadSignature:
            return HttpResponseBadRequest("Reload the verification form.")
        if not reference.startswith(prefix):
            raise Http404
        review, created = reviews.get_or_create(
            reference=reference, defaults={"workspace": workspace, "requested_by": request.user,
                                           "status": "submitting"},
        )
        if not created:
            messages.warning(request, "Already submitted. Inspect the existing run.")
            return redirect("leadpilot_phase9")
    elif operation == "repeat":
        if not request.POST.get("id", "").isdecimal() or len(request.POST["id"]) > 18:
            raise Http404
        review = get_object_or_404(reviews.exclude(remote_run_id=""), pk=request.POST.get("id", ""))
    else:
        return HttpResponseBadRequest("Unknown operation.")

    try:
        response = synthetic_seller(review)
        run_id = str(UUID(response["run_id"]))
        if operation == "repeat":
            if run_id != review.remote_run_id:
                raise LeadPilotBridgeError("Idempotency failed. Run ID changed. Stop and inspect LeadPilot.")
            messages.success(request, "Idempotency confirmed. Same run ID.")
        else:
            review.remote_run_id = run_id
            review.status = str(response.get("status") or "queued")[:30]
            review.save(update_fields=["remote_run_id", "status", "updated_at"])
            messages.success(request, "Synthetic run received. Refresh to inspect actions.")
    except (LeadPilotBridgeError, ValueError) as exc:
        if operation == "start":
            review.status = "unconfirmed"
            review.save(update_fields=["status", "updated_at"])
        messages.error(request, str(exc) if isinstance(exc, LeadPilotBridgeError) else "Invalid run ID.")
    return redirect("leadpilot_phase9")
