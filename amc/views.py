from crmapp.decorators import admin_or_superadmin_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.utils import timezone
from datetime import timedelta
from django.db.models import Q
from crmapp.models import TechnicianProfile
from crmapp.models import TechWorkList
from .models import AMCContract, AMCServiceVisit, AMCServiceSchedule






from .models import (
    AMCContract,
    AMCServiceVisit,
    AMCServiceSchedule
)
from .forms import (
    AMCContractForm,
    AMCServiceVisitForm
)
from crmapp.models import (
    service_management,
    WorkAllocation
)



# -------------------------------------------------------------------
# AJAX — LOAD SERVICES BASED ON CUSTOMER
# -------------------------------------------------------------------
@login_required
def load_services(request):
    customer_id = request.GET.get("customer_id")

    if not customer_id:
        return JsonResponse([], safe=False)

    services = service_management.objects.filter(
        customer_id=customer_id
    ).exclude(
        service_subject__startswith="AMC Visit"
    ).values(
        "id", "service_subject"
    )

    return JsonResponse(list(services), safe=False)




# -------------------------------------------------------------------
# AJAX — LOAD SERVICE DETAILS (TECHNICIANS FROM WORK ALLOCATION)
# -------------------------------------------------------------------
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required

from crmapp.models import service_management, ServiceProductFrequency, WorkAllocation


@login_required
def load_service_details(request):
    service_id = request.GET.get("service_id")

    if not service_id:
        return JsonResponse({"error": "Missing service_id"}, status=400)

    service = get_object_or_404(service_management, id=service_id)

    # 🔹 technicians
    techs = set()
    for w in WorkAllocation.objects.filter(service=service):
        techs.update(w.technician.all())

    # 🔥 PRODUCT FREQUENCY
    product_data = []
    frequencies = ServiceProductFrequency.objects.filter(service=service)

    for f in frequencies:
        product_data.append({
            "product_id": f.product.pk,
            "product_name": f.product.product_name,
            "frequency": f.remarks if f.remarks else str(f.frequency),
        })

    return JsonResponse({
        "branch_id": service.branch.id if service.branch else None,
        "technicians": [{"id": t.id, "name": str(t)} for t in techs],
        "start_candidate": service.service_date.isoformat() if service.service_date else None,
        "products": product_data
    })
# -------------------------------------------------------------------
# CREATE AMC CONTRACT
# -------------------------------------------------------------------
@login_required
def amc_create(request):

    if request.method == "POST":
        form = AMCContractForm(request.POST)

        customer_id = request.POST.get("customer")
        if customer_id:
            form.fields["service"].queryset = service_management.objects.filter(
                customer_id=customer_id
            ).exclude(
                service_subject__startswith="AMC Visit"
            )

        if form.is_valid():
            amc = form.save(commit=False)
            service_obj = form.cleaned_data["service"]

            # FIX 1: Pull frequency from cleaned form data and set explicitly
            amc.frequency = form.cleaned_data.get("frequency") or None

            # FIX 2: Guard against service having no service_date (avoids crash in generate_schedule)
            from datetime import date as _date
            amc.start_date = service_obj.service_date or _date.today()

            amc.branch = service_obj.branch
            amc.created_by = request.user
            amc.save()

            messages.success(request, "AMC created successfully")
            return redirect("amc:list")

        else:
            # Re-render form with validation errors
            return render(request, "amc/form.html", {
                "form": form,
                "title": "Create AMC"
            })

    else:
        form = AMCContractForm()

    return render(request, "amc/form.html", {
        "form": form,
        "title": "Create AMC"
    })

# -------------------------------------------------------------------
# AMC LIST
# -------------------------------------------------------------------
from django.core.paginator import Paginator
from datetime import date
from crmapp.models import ServiceProductFrequency   # ✅ ADD THIS

@login_required
def amc_detail(request, pk):
    amc = get_object_or_404(AMCContract, pk=pk)

    # ------------------------------------------------
    # HANDLE "ALLOCATE WORK" BUTTON (NO NEW PAGE)
    # ------------------------------------------------
    if request.method == "POST" and request.POST.get("allocate_visit_id"):
        visit_id = request.POST.get("allocate_visit_id")
        visit = get_object_or_404(AMCServiceVisit, id=visit_id, amc=amc)

        if visit.allocation_status == "ALLOCATED":
            messages.warning(request, "Work already allocated.")
            return redirect("amc:detail", amc.id)

        technicians = visit.technicians.all()

        service = service_management.objects.create(
            customer=amc.customer,
            branch=amc.branch,
            service_subject=f"AMC Visit - {visit.service_date}",
            service_date=visit.service_date,
            contract_type="AMC",
            gps_location=amc.default_gps_location,
            is_approved=True
        )

        work = WorkAllocation.objects.create(
            service=service,
            customer_contact=(
                amc.default_customer_contact
                or amc.customer.primarycontact
            ),
            customer_address=(
                amc.default_customer_address
                or amc.customer.shifttopartyaddress
            ),
            payment_amount=(
                amc.default_payment_amount
                or amc.per_visit_amount
                or 0
            ),
            customer_payment_status=(
                amc.default_payment_status
                or "Pending"
            ),
            work_description=(
                amc.default_work_description
                or "AMC Scheduled Service"
            ),
        )

        work.technician.set(technicians)

        for tech in technicians:
            tech_work = TechWorkList.objects.create(
                technician=tech.user,
                service=service,
                status="Pending"
            )
            tech_work.work.add(work)

        visit.crm_service = service
        visit.crm_service_created_at = timezone.now()
        visit.allocation_status = "ALLOCATED"
        visit.save(update_fields=[
            "crm_service",
            "crm_service_created_at",
            "allocation_status"
        ])

        messages.success(request, "Work allocated successfully.")
        return redirect("amc:detail", amc.id)

    # ------------------------------------------------
    # NORMAL PAGE LOAD (GET)
    # ------------------------------------------------
    visits = (
        AMCServiceVisit.objects
        .filter(amc=amc)
        .order_by("service_date")
        .select_related("product", "complaint_service")
        .prefetch_related(
            "technicians",
            "complaint_service__technicians",
            "complaint_service__work_allocations"
        )
    )

    complaint_services = (
        service_management.objects
        .filter(Q(parent_amc=amc) | Q(parent_amc_visit__amc=amc))
        .distinct()
        .select_related("customer", "branch", "parent_amc_visit")
        .prefetch_related(
            "technicians",
            "work_allocations",
            "work_allocations__technician",
            "service_products__product"
        )
        .order_by("-id")
    )

    # 🔥 NEW: PRODUCT FREQUENCY FETCH
    product_freq = ServiceProductFrequency.objects.filter(
        service=amc.service
    )

    allocated_services = set(
        WorkAllocation.objects.values_list("service_id", flat=True)
    )

    return render(request, "amc/detail.html", {
        "amc": amc,
        "visits": visits,
        "complaint_services": complaint_services,
        "allocated_services": allocated_services,
        "product_freq": product_freq
    })

# -------------------------------------------------------------------
# EDIT AMC
# -------------------------------------------------------------------
@login_required
def amc_edit(request, pk):
    amc = get_object_or_404(AMCContract, pk=pk)

    if request.method == "POST":
        form = AMCContractForm(request.POST, instance=amc)

        if form.is_valid():
            form.save()
            messages.success(request, "AMC updated successfully")
            return redirect("amc:detail", pk=amc.pk)

    else:
        form = AMCContractForm(instance=amc)
        form.fields["customer"].disabled = True
        form.fields["service"].disabled = True
        form.fields["start_date"].disabled = True
        form.fields["frequency"].disabled = True

    return render(request, "amc/form.html", {
        "form": form,
        "title": "Edit AMC"
    })

# -------------------------------------------------------------------
# CANCEL AMC
# -------------------------------------------------------------------
@login_required
@admin_or_superadmin_required
def amc_delete(request, pk):
    amc = get_object_or_404(AMCContract, pk=pk)

    if request.method == "POST":
        amc.status = "Cancelled"
        amc.is_active = False
        amc.save()
        messages.success(request, "AMC Cancelled")
        return redirect("amc:list")

    return render(request, "amc/confirm_delete.html", {"amc": amc})





# -------------------------------------------------------------------
# AMC RENEWAL — CUSTOMER RESPONSE FROM EMAIL
# -------------------------------------------------------------------
def renew_yes(request, contract_number):
    """
    Customer clicked YES in email.
    Marks AMC as renewal requested.
    """

    amc = get_object_or_404(
        AMCContract,
        contract_number=contract_number
    )

    # ❌ If already expired
    if not amc.is_active:
        return render(request, "amc/renew_response.html", {
            "message": "This AMC is already expired."
        })

    # ❌ Prevent duplicate requests
    if amc.renewal_status in ["REQUESTED", "APPROVED"]:
        return render(request, "amc/renew_response.html", {
            "message": "Renewal request already submitted."
        })

    # ✅ Mark renewal requested
    amc.renewal_status = "REQUESTED"
    amc.renewal_requested_at = timezone.now()
    amc.save(update_fields=["renewal_status", "renewal_requested_at"])

    return render(request, "amc/renew_response.html", {
        "message": (
            "Thank you! Your AMC renewal request has been sent to admin. "
            "Our team will contact you after verification."
        )
    })






def renew_no(request, contract_number):
    """
    Customer clicked NO in email.
    AMC continues till expiry but will NOT be renewed.
    """

    amc = get_object_or_404(
        AMCContract,
        contract_number=contract_number
    )

    # ❌ If AMC already expired
    if not amc.is_active:
        return render(request, "amc/renew_response.html", {
            "message": "This AMC has already expired."
        })

    # ❌ Prevent repeat clicks
    if amc.renewal_status in ["APPROVED", "REJECTED", "NOT_RENEWED"]:
        return render(request, "amc/renew_response.html", {
            "message": "Your response has already been recorded."
        })

    # ✅ Mark as not renewing (DO NOT expire AMC)
    amc.renewal_status = "NOT_RENEWED"
    amc.save(update_fields=["renewal_status"])

    return render(request, "amc/renew_response.html", {
        "message": (
            "Thank you. Your AMC will continue till its expiry date "
            "but will not be renewed."
        )
    })


from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render
from .models import AMCContract

@staff_member_required
def renewal_requests(request):
    amcs = AMCContract.objects.filter(
        renewal_status="REQUESTED"
    ).order_by("end_date")

    return render(
        request,
        "amc/renewal_requests.html",
        {"amcs": amcs}
    )





from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render, get_object_or_404, redirect
from .models import AMCContract, AMCServiceVisit

@staff_member_required
def amc_service_visits(request, amc_id):
    amc = get_object_or_404(AMCContract, id=amc_id)

    visits = AMCServiceVisit.objects.filter(
        amc=amc
    ).order_by("service_date")

    return render(
        request,
        "amc/service_visits.html",
        {
            "amc": amc,
            "visits": visits
        }
    )






# -------------------------------------------------------------------
# AMC DASHBOARD (ACTUAL UI - NOT DJANGO ADMIN)
# -------------------------------------------------------------------
import json
from decimal import Decimal
from django.db.models import Sum, Count
from django.urls import reverse
from crmapp.models import Branch


@login_required
def amc_dashboard(request):
    today = timezone.now().date()
    next_15_days = today + timedelta(days=15)

    all_amcs_qs = AMCContract.objects.select_related("customer", "branch", "service")
    total_amcs = all_amcs_qs.count()
    active_amcs = all_amcs_qs.filter(is_active=True).count()
    inactive_amcs = max(0, total_amcs - active_amcs)
    active_rate = round((active_amcs / total_amcs * 100), 1) if total_amcs > 0 else 0

    renewal_requests = all_amcs_qs.filter(
        renewal_status="REQUESTED"
    ).count()

    expiring_soon = all_amcs_qs.filter(
        is_active=True,
        end_date__range=(today, next_15_days)
    ).count()

    expiring_amcs_raw = all_amcs_qs.filter(
        is_active=True,
        end_date__range=(today, next_15_days)
    ).order_by("end_date")

    expiring_amcs = []
    for a in expiring_amcs_raw:
        a.days_left = (a.end_date - today).days if a.end_date else 0
        expiring_amcs.append(a)

    upcoming_services = list(
        AMCServiceVisit.objects.filter(
            service_date__range=(today, next_15_days)
        ).select_related("amc", "amc__customer", "amc__branch", "product").prefetch_related("technicians").order_by("service_date")
    )

    # Explorer contracts list (active + recent contracts)
    all_amc_contracts = []
    for a in all_amcs_qs.order_by("-id")[:100]:
        a.days_left = (a.end_date - today).days if a.end_date else None
        all_amc_contracts.append(a)

    # Renewal requested AMCs
    renewal_amcs = list(all_amcs_qs.filter(renewal_status="REQUESTED").order_by("-id"))

    # Portfolio Financial Metrics
    portfolio_sum = all_amcs_qs.filter(is_active=True).aggregate(Sum("total_amount"))["total_amount__sum"]
    total_portfolio_value = portfolio_sum if portfolio_sum is not None else Decimal("0.00")

    # AMC Type composition for chart
    type_dist = list(all_amcs_qs.values("amc_type").annotate(count=Count("id")).order_by("-count"))
    type_labels = [x["amc_type"] or "Standard" for x in type_dist]
    type_series = [x["count"] for x in type_dist]
    if not type_series or sum(type_series) == 0:
        type_labels = ["Comprehensive", "Non-Comprehensive", "Warranty"]
        type_series = [total_amcs if total_amcs > 0 else 1, 0, 0]

    # Service load timeline (Next 14 days)
    timeline_labels = []
    timeline_series = []
    for i in range(14):
        day_d = today + timedelta(days=i)
        timeline_labels.append(day_d.strftime("%d %b"))
        count_for_day = AMCServiceVisit.objects.filter(service_date=day_d).count()
        timeline_series.append(count_for_day)

    # All branches for filtering
    branches = Branch.objects.all().order_by("branch_name")

    return render(
        request,
        "amc/dashboard.html",
        {
            "total_amcs": total_amcs,
            "active_amcs": active_amcs,
            "inactive_amcs": inactive_amcs,
            "active_rate": active_rate,
            "renewal_requests": renewal_requests,
            "expiring_soon": expiring_soon,
            "expiring_amcs": expiring_amcs,
            "upcoming_services": upcoming_services,
            "all_amc_contracts": all_amc_contracts,
            "renewal_amcs": renewal_amcs,
            "total_portfolio_value": total_portfolio_value,
            "type_labels_json": json.dumps(type_labels),
            "type_series_json": json.dumps(type_series),
            "timeline_labels_json": json.dumps(timeline_labels),
            "timeline_series_json": json.dumps(timeline_series),
            "branches": branches,
            "today": today,
        }
    )


# -------------------------------------------------------------------
# CALENDAR EVENTS
# -------------------------------------------------------------------
@login_required
def amc_calendar_events(request):
    events = []

    # 🔵 ACTUAL SERVICE VISITS
    visits = AMCServiceVisit.objects.select_related(
        "amc", "amc__customer", "amc__branch"
    )

    for visit in visits:
        events.append({
            "title": f"Service Visit | {str(visit.amc.customer)}",
            "start": visit.service_date.isoformat(),
            "backgroundColor": "#2563eb",
            "borderColor": "#1d4ed8",
            "url": reverse("amc:detail", args=[visit.amc.pk]),
            "extendedProps": {
                "type": "Service Visit",
                "category": "visit",
                "contract": visit.amc.contract_number,
                "customer": str(visit.amc.customer),
                "branch": visit.amc.branch.branch_name if visit.amc.branch else "-",
                "date": visit.service_date.strftime("%d %b %Y"),
                "amc_id": visit.amc.pk,
            }
        })

    # 🟡 PLANNED SERVICE SCHEDULES
    schedules = AMCServiceSchedule.objects.select_related(
        "amc", "amc__customer", "amc__branch"
    ).filter(is_completed=False)

    for sch in schedules:
        events.append({
            "title": f"Scheduled Service | {str(sch.amc.customer)}",
            "start": sch.service_date.isoformat(),
            "backgroundColor": "#d97706",
            "borderColor": "#b45309",
            "url": reverse("amc:detail", args=[sch.amc.pk]),
            "extendedProps": {
                "type": "Scheduled Service",
                "category": "schedule",
                "contract": sch.amc.contract_number,
                "customer": str(sch.amc.customer),
                "branch": sch.amc.branch.branch_name if sch.amc.branch else "-",
                "date": sch.service_date.strftime("%d %b %Y"),
                "amc_id": sch.amc.pk,
            }
        })

    # 🔴 AMC EXPIRY
    amcs = AMCContract.objects.filter(is_active=True).select_related("customer", "branch")

    for amc in amcs:
        events.append({
            "title": f"AMC Expiry | {str(amc.customer)}",
            "start": amc.end_date.isoformat(),
            "backgroundColor": "#e11d48",
            "borderColor": "#be123c",
            "url": reverse("amc:detail", args=[amc.pk]),
            "extendedProps": {
                "type": "AMC Expiry",
                "category": "expiry",
                "contract": amc.contract_number,
                "customer": str(amc.customer),
                "branch": amc.branch.branch_name if amc.branch else "-",
                "date": amc.end_date.strftime("%d %b %Y"),
                "amc_id": amc.pk,
            }
        })

    return JsonResponse(events, safe=False)





from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.contrib.auth.decorators import login_required

from .models import AMCServiceVisit
from .forms import AMCServiceVisitForm


@login_required
def edit_amc_visit(request, visit_id):

    visit = get_object_or_404(AMCServiceVisit, id=visit_id)

    # ✅ CHECK FROM SCHEDULE MODEL
    schedule = AMCServiceSchedule.objects.filter(
        amc=visit.amc,
        service_date=visit.service_date
    ).first()

    if schedule and schedule.is_completed:
        messages.error(
            request,
            "This visit is already completed and cannot be edited."
        )
        return redirect("amc:detail", visit.amc.id)

    if request.method == "POST":

        form = AMCServiceVisitForm(request.POST, instance=visit)

        if form.is_valid():

            old_service = visit.crm_service
            was_allocated = visit.allocation_status == "ALLOCATED"

            updated_visit = form.save(commit=False)

            # 🔥 CLEAN OLD CRM DATA IF ALREADY ALLOCATED
            if was_allocated and old_service:

                TechWorkList.objects.filter(
                    service=old_service
                ).delete()

                WorkAllocation.objects.filter(
                    service=old_service
                ).delete()

                updated_visit.crm_service = None
                updated_visit.crm_service_created_at = None
                updated_visit.allocation_status = "PENDING"
                updated_visit.allocation_cancelled_reason = "Visit rescheduled"
                updated_visit.rescheduled_from = visit.service_date

            updated_visit.save()

            # ✅ SAVE MANY TO MANY
            form.save_m2m()

            messages.success(
                request,
                "Visit updated successfully."
            )

            return redirect("amc:detail", visit.amc.id)

    else:
        form = AMCServiceVisitForm(instance=visit)

    return render(request, "amc/edit_visit.html", {
        "form": form,
        "visit": visit,
        "amc": visit.amc,
    })




from .forms import AMCDefaultAssignmentForm


from .utils import distance_km

@login_required
def assign_amc_technicians(request, amc_id):

    amc = get_object_or_404(AMCContract, id=amc_id)

    if request.method == "POST":

        form = AMCDefaultAssignmentForm(request.POST, instance=amc)

        if form.is_valid():

            amc = form.save(commit=False)
            amc.save()

            tech_ids = request.POST.getlist("technicians")
            selected_techs = TechnicianProfile.objects.filter(id__in=tech_ids)

            amc.technicians.set(selected_techs)

            service_lat = amc.service.latitude
            service_lon = amc.service.longitude

            for visit in amc.visits.all():

                assigned = False

                # find existing visits with same day + month
                existing_visits = AMCServiceVisit.objects.filter(
                    service_date__day=visit.service_date.day,
                    service_date__month=visit.service_date.month
                ).exclude(amc=amc)

                for old_visit in existing_visits:

                    old_service = old_visit.amc.service

                    if not old_service.latitude or not old_service.longitude:
                        continue

                    dist = distance_km(
                        service_lat,
                        service_lon,
                        old_service.latitude,
                        old_service.longitude
                    )

                    if dist <= 10 and old_visit.technicians.exists():

                        visit.technicians.set(old_visit.technicians.all())
                        assigned = True
                        break

                if not assigned:
                    visit.technicians.set(selected_techs)

            messages.success(request, "Technicians assigned successfully.")
            return redirect("amc:detail", amc.id)

    else:

        form = AMCDefaultAssignmentForm(instance=amc)

    return render(request, "amc/assign_technicians.html", {
        "amc": amc,
        "form": form,
        "technicians": TechnicianProfile.objects.all(),
    })



@login_required
def amc_assign_defaults(request, amc_id):
    amc = get_object_or_404(AMCContract, id=amc_id)

    if request.method == "POST":
        form = AMCDefaultAssignmentForm(request.POST, instance=amc)
        if form.is_valid():
            amc = form.save(commit=False)
            amc.save()

            # ✅ MANUALLY HANDLE TECHNICIANS
            tech_ids = request.POST.getlist("technicians")
            amc.technicians.set(tech_ids)

            # 🔁 Sync technicians to ALL future visits (not allocated)
            for visit in amc.visits.filter(crm_service__isnull=True):
                visit.technicians.set(amc.technicians.all())

            messages.success(
                request,
                "Default technicians & work details updated successfully."
            )
            return redirect("amc:detail", amc.id)

    else:
        form = AMCDefaultAssignmentForm(instance=amc)

    return render(request, "amc/assign_defaults.html", {
        "amc": amc,
        "form": form
    })





from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from crmapp.models import customer_details
from amc.models import AMCContract

from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from crmapp.models import customer_details
from .models import AMCContract


@login_required
def find_customer_by_phone(request):
    phone = request.GET.get("phone")

    if not phone:
        return JsonResponse({"error": "Phone required"}, status=400)

    customer = customer_details.objects.filter(
        primarycontact=phone
    ).first()

    if not customer:
        return JsonResponse({"found": False})

    # 🔹 AMC contracts
    amcs = AMCContract.objects.filter(
        customer=customer
    ).select_related("service").order_by("-start_date")

    amc_list = []

    for amc in amcs:
        # ✅ SAFE SERVICE ACCESS
        service_name = ""

        try:
            if amc.service:
                service_name = amc.service.service_subject or f"Service #{amc.service.id}"
        except Exception:
            service_name = "Service Deleted"

        amc_list.append({
            "contract_number": amc.contract_number,
            "service": service_name,
            "start_date": amc.start_date.strftime("%d-%m-%Y") if amc.start_date else "",
            "end_date": amc.end_date.strftime("%d-%m-%Y") if amc.end_date else "",
            "amc_type": amc.amc_type,
            "status": amc.status
        })

    return JsonResponse({
        "found": True,
        "customer_id": customer.id,
        "customer_name": customer.fullname,
        "amcs": amc_list
    })





from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from amc.models import AMCContract


@login_required
def get_amc_details(request):

    contract = request.GET.get("contract")

    try:
        amc = AMCContract.objects.select_related(
            "customer",
            "service",
            "branch"
        ).get(contract_number=contract)

        data = {
            "contract": amc.contract_number,
            "customer": amc.customer.fullname,
            "service": amc.service.service_subject,
            "branch": str(amc.branch) if amc.branch else "",
            "start_date": amc.start_date.strftime("%d-%m-%Y"),
            "end_date": amc.end_date.strftime("%d-%m-%Y"),
            "frequency": amc.display_frequency,
            "display_frequency": amc.display_frequency,
            "total_amount": float(amc.total_amount),
            "per_visit_amount": float(amc.per_visit_amount),
            "amc_type": amc.amc_type,
            "status": amc.status,
        }

        products = []

        if hasattr(amc.service, "service_products"):
            for p in amc.service.service_products.all():
                products.append({
                    "name": p.product.product_name,
                    "price": float(p.price),
                    "qty": p.quantity,
                    "total": float(p.price * p.quantity)
                })

        data["products"] = products

        return JsonResponse(data)

    except AMCContract.DoesNotExist:
        return JsonResponse({"error": "AMC not found"}, status=404)

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    
    


from django.core.paginator import Paginator
from datetime import date

@login_required
def amc_list(request):
    amc_qs = AMCContract.objects.all().order_by("-created_at")

    paginator = Paginator(amc_qs, 10)
    page_number = request.GET.get("page")
    contracts = paginator.get_page(page_number)

    return render(request, "amc/list.html", {
        "contracts": contracts,
        "today": date.today(),
    })


