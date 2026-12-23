
from collections import defaultdict
from decimal import Decimal
from django.utils import timezone

from amc.models import AMCContract

from crmapp.models import (
    customer_details,
    lead_management,
    main_followup,
    firstfollowup,
    secondfollowup,
    thirdfollowup,
    finalfollowup,
    TaxInvoice,
    PaymentsRecord,
    TechWorkList,
    WorkAllocation,
    service_management,
)


def _normalize_phone(value):
    """Normalize phone numbers for matching."""
    if value is None:
        return ""

    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return digits if digits else ""


def _normalize_email(value):
    """Normalize email addresses for matching."""
    return (value or "").strip().lower()

def _normalize_name(value):
    if not value:
        return ""

    return " ".join(str(value).strip().lower().split())


def build_customer_features():
    """
    Build customer-level behavioral features using Seva CRM models.

    Leads are linked through normalized customer names.
    Ambiguous customer-name matches are deliberately excluded.
    """

    customers = list(customer_details.objects.all())
    leads = list(lead_management.objects.all())

    # --------------------------------------------------
    # 1. Build customer name lookup
    # --------------------------------------------------

    name_index = defaultdict(set)

    for customer in customers:
        customer_id = customer.pk

        name = _normalize_name(customer.fullname)

        if name:
            name_index[name].add(customer_id)


    # --------------------------------------------------
    # 2. Match leads to customers using name
    # --------------------------------------------------

    customer_leads = defaultdict(list)

    for lead in leads:
        lead_name = _normalize_name(lead.customername)

        if not lead_name:
            continue

        candidates = name_index.get(lead_name, set())

        # Match only when the name identifies exactly one customer
        if len(candidates) == 1:
            matched_customer_id = next(iter(candidates))
            customer_leads[matched_customer_id].append(lead)

    # --------------------------------------------------
    # 3. Collect follow-up counts
    # --------------------------------------------------

    # Count follow-up activities using the same table
    # displayed in Lead Management -> View Follow-up History.

    matched_lead_ids = [
        lead.pk
        for leads_for_customer in customer_leads.values()
        for lead in leads_for_customer
    ]

    followup_counts = defaultdict(int)

    followups = main_followup.objects.filter(
        lead_id__in=matched_lead_ids
    ).values_list("lead_id", flat=True)

    for lead_id in followups:
        followup_counts[lead_id] += 1


    # --------------------------------------------------
    # 4. Collect invoice information
    # --------------------------------------------------

    invoice_counts = defaultdict(int)
    invoice_revenue = defaultdict(Decimal)
    latest_invoice_dates = {}

    invoices = TaxInvoice.objects.all().order_by("pk")

    for invoice in invoices:
        customer_id = invoice.customer_id

        if not customer_id:
            continue

        invoice_counts[customer_id] += 1
        invoice_revenue[customer_id] += (
            invoice.grand_total or Decimal("0.00")
        )

        invoice_date = invoice.dated

        if not invoice_date and invoice.created_at:
            invoice_date = invoice.created_at.date()

        if invoice_date:
            previous_date = latest_invoice_dates.get(customer_id)

            if previous_date is None or invoice_date > previous_date:
                latest_invoice_dates[customer_id] = invoice_date

    # --------------------------------------------------
    # 4B. Collect actual payment information
    # --------------------------------------------------

    payment_counts = defaultdict(int)
    payment_amounts = defaultdict(Decimal)
    latest_payment_dates = {}

    payments = PaymentsRecord.objects.select_related(
        "main_invoice"
    ).filter(
        main_invoice__customer__isnull=False
    )

    for payment in payments:
        customer_id = payment.main_invoice.customer_id
        amount = payment.amount_paid or Decimal("0.00")

        if amount <= 0:
            continue

        payment_counts[customer_id] += 1
        payment_amounts[customer_id] += amount

        payment_date = payment.payment_date

        if payment_date:
            previous_date = latest_payment_dates.get(customer_id)

            if previous_date is None or payment_date > previous_date:
                latest_payment_dates[customer_id] = payment_date

    # --------------------------------------------------
    # 4C. Collect completed service work from both sources
    # --------------------------------------------------

    completed_service_ids = defaultdict(set)
    latest_service_dates = {}
    services_with_completion_date = set()

    # Source 1: Completed technician work
    completed_work = TechWorkList.objects.filter(
        status="Completed",
        service__customer__isnull=False,
    ).select_related("service")

    for work in completed_work:
        customer_id = work.service.customer_id
        service_id = work.service_id

        if not service_id:
            continue

        completed_service_ids[customer_id].add(service_id)

        completion_datetime = work.completion_datetime

        if completion_datetime:
            completion_date = completion_datetime.date()
            services_with_completion_date.add(service_id)

            previous_date = latest_service_dates.get(customer_id)

            if previous_date is None or completion_date > previous_date:
                latest_service_dates[customer_id] = completion_date

    # Source 2: Completed work allocations
    completed_allocations = WorkAllocation.objects.filter(
        status="Completed",
        service__customer__isnull=False,
    ).select_related("service")

    for allocation in completed_allocations:
        customer_id = allocation.service.customer_id
        service_id = allocation.service_id

        if not service_id:
            continue

        completed_service_ids[customer_id].add(service_id)

        if service_id not in services_with_completion_date:
            activity_datetime = (
                allocation.allocated_datetime
                or allocation.created_at
            )

            if activity_datetime:
                activity_date = activity_datetime.date()
                previous_date = latest_service_dates.get(customer_id)

                if previous_date is None or activity_date > previous_date:
                    latest_service_dates[customer_id] = activity_date

    # Count distinct completed services
    completed_service_counts = {
        customer_id: len(service_ids)
        for customer_id, service_ids in completed_service_ids.items()
    }

    # --------------------------------------------------
    # 4D. Calculate completed service value separately
    # --------------------------------------------------

    service_value = defaultdict(Decimal)

    for customer_id, service_ids in completed_service_ids.items():
        services = service_management.objects.filter(
            pk__in=service_ids,
            customer_id=customer_id,
        )

        for service in services:
            amount = (
                service.total_price_with_gst
                or service.total_price
                or service.total_charges
                or Decimal("0.00")
            )

            service_value[customer_id] += amount

    # --------------------------------------------------
    # 4E. Collect active AMC contract information
    # --------------------------------------------------

    amc_contract_counts = defaultdict(int)
    amc_contract_values = defaultdict(Decimal)
    latest_amc_dates = {}

    active_contracts = AMCContract.objects.filter(
        is_active=True,
        status="Active",
    ).order_by("pk")

    for contract in active_contracts:
        customer_id = contract.customer_id

        if not customer_id:
            continue

        amc_contract_counts[customer_id] += 1

        amc_contract_values[customer_id] += (
            contract.total_amount or Decimal("0.00")
        )

        contract_date = (
            contract.start_date
            or (
                contract.created_at.date()
                if contract.created_at else None
            )
        )

        if contract_date:
            previous_date = latest_amc_dates.get(customer_id)

            if previous_date is None or contract_date > previous_date:
                latest_amc_dates[customer_id] = contract_date

    # --------------------------------------------------
    # Get latest follow-up status for each matched lead
    # --------------------------------------------------

    latest_followups = {}

    followup_records = main_followup.objects.filter(
        lead_id__in=matched_lead_ids
    ).order_by("created_at", "pk")

    for followup in followup_records:
        latest_followups[followup.lead_id] = (
            followup.order_status or ""
        ).strip()

    # --------------------------------------------------
    # Get latest final follow-up outcome for each lead
    # --------------------------------------------------

    final_outcomes = {}

    for followup in finalfollowup.objects.filter(
        lead_id__in=matched_lead_ids
    ).order_by("lead_id", "-pk"):

        final_outcomes.setdefault(
            followup.lead_id,
            (followup.finalstatus or "").strip()
        )

    # --------------------------------------------------
    # 5. Build final customer features
    # --------------------------------------------------

    customer_features = []

    for customer in customers:
        customer_id = customer.pk
        matched_leads = customer_leads.get(customer_id, [])

        # Combined recency across recorded business activities
        activity_dates = [
            latest_invoice_dates.get(customer_id),
            latest_payment_dates.get(customer_id),
            latest_service_dates.get(customer_id),
            latest_amc_dates.get(customer_id),
        ]

        activity_dates = [
            activity_date
            for activity_date in activity_dates
            if activity_date is not None
        ]

        if activity_dates:
            last_activity_date = max(activity_dates)
            days_since_last_activity = max(
                0,
                (timezone.localdate() - last_activity_date).days,
            )
        else:
            # No recorded invoice, payment, service or AMC activity
            days_since_last_activity = 3650

        lead_count = len(matched_leads)
        active_leads = 0
        won_leads = 0
        lost_leads = 0
        followup_count = 0

        for lead in matched_leads:
            lead_type = (lead.typeoflead or "").strip().lower()
            latest_status = latest_followups.get(lead.pk, "")
            final_status = final_outcomes.get(lead.pk, "")

            is_won = (
                latest_status == "Close Win"
                or final_status == "Deal Done"
            )

            is_lost = (
                latest_status == "Close Loss"
                or lead_type.replace(" ", "") == "lossoforder"
            )

            is_not_interested = (
                lead_type.replace(" ", "") == "notinterested"
            )

            if is_won:
                won_leads += 1
            elif is_lost:
                lost_leads += 1
            elif not is_not_interested:
                active_leads += 1

            followup_count += followup_counts.get(lead.pk, 0)

        customer_features.append({
            "customer_id": customer_id,
            "customer_name": customer.fullname,
            "lead_count": lead_count,
            "active_leads": active_leads,
            "won_leads": won_leads,
            "lost_leads": lost_leads,
            "followup_count": followup_count,
            "days_since_last_activity": days_since_last_activity,

            # Invoice information
            "transaction_count": invoice_counts.get(customer_id, 0),
            "revenue": float(
                invoice_revenue.get(customer_id, Decimal("0.00"))
            ),
            "latest_invoice": latest_invoice_dates.get(customer_id),

            # Payment information
            "payment_count": payment_counts.get(customer_id, 0),
            "collected_amount": float(
                payment_amounts.get(customer_id, Decimal("0.00"))
            ),
            "latest_payment": latest_payment_dates.get(customer_id),

            # Completed service information
            "completed_service_count": completed_service_counts.get(
                customer_id, 0
            ),
            "latest_service_date": latest_service_dates.get(customer_id),
            "service_value": float(
                service_value.get(customer_id, Decimal("0.00"))
            ),

            # Active AMC contract information
            "amc_contract_count": amc_contract_counts.get(customer_id, 0),
            "amc_contract_value": float(
                amc_contract_values.get(customer_id, Decimal("0.00"))
            ),
            "latest_amc_date": latest_amc_dates.get(customer_id),
        })

    return customer_features
