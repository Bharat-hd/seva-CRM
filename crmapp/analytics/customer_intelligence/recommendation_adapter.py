from decimal import Decimal
from collections import defaultdict

from crmapp.models import (
    customer_details,
    lead_management,
    main_followup,
    finalfollowup,
    TaxInvoice,
    quotation_management,
)

from .recommendations import build_customer_recommendation


def _normalize_phone(value):
    if value is None:
        return ""

    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return digits


def _normalize_email(value):
    return (value or "").strip().lower()


def build_seva_customer_recommendations():
    """
    Adapt Seva CRM records to the reusable recommendation engine.

    No CRM records are modified.
    """

    customers = list(customer_details.objects.all())
    leads = list(lead_management.objects.all())

    phone_index = defaultdict(set)
    email_index = defaultdict(set)

    # Build customer identifier indexes
    for customer in customers:
        for value in (
            customer.primarycontact,
            customer.secondarycontact,
            customer.or_contact,
        ):
            phone = _normalize_phone(value)
            if phone:
                phone_index[phone].add(customer.pk)

        for value in (
            customer.primaryemail,
            customer.secondaryemail,
        ):
            email = _normalize_email(value)
            if email:
                email_index[email].add(customer.pk)

    # Match leads to customers using phone/email identifiers
    customer_leads = defaultdict(list)

    for lead in leads:
        candidates = set()

        for value in (
            lead.primarycontact,
            lead.secondarycontact,
            lead.or_contact,
        ):
            phone = _normalize_phone(value)
            if phone:
                candidates.update(phone_index.get(phone, set()))

        email = _normalize_email(lead.customeremail)
        if email:
            candidates.update(email_index.get(email, set()))

        # Exclude ambiguous matches
        if len(candidates) == 1:
            customer_id = next(iter(candidates))
            customer_leads[customer_id].append(lead)

    # Get the latest main follow-up for each lead
    latest_followups = {}

    followups = main_followup.objects.all().order_by(
        "lead_id", "-created_at", "-pk"
    )

    for followup in followups:
        latest_followups.setdefault(followup.lead_id, followup)

    # Get the latest final follow-up outcome for each lead
    latest_final_outcomes = {}

    final_followups = finalfollowup.objects.all().order_by(
        "lead_id", "-pk"
    )

    for followup in final_followups:
        latest_final_outcomes.setdefault(
            followup.lead_id,
            followup.finalstatus,
        )

    # Count TaxInvoice transactions per customer
    transaction_counts = defaultdict(int)

    for customer_id in TaxInvoice.objects.values_list(
        "customer_id", flat=True
    ):
        transaction_counts[customer_id] += 1


    # Calculate cumulative quotation value per customer
    quotation_values = defaultdict(lambda: Decimal("0.00"))
    quotation_counts = defaultdict(int)
    seen_quotations = set()

    customer_ids = [customer.pk for customer in customers]

    quotations = quotation_management.objects.filter(
        customer_id__in=customer_ids
    ).values(
        "id",
        "customer_id",
        "quotation_no",
        "quotation_date",
        "total_price_with_gst",
    )

    for quotation in quotations:
        customer_id = quotation["customer_id"]
        quotation_no = (quotation["quotation_no"] or "").strip()
        quotation_date = quotation["quotation_date"]
        amount = quotation["total_price_with_gst"]

        if amount is None:
            continue

        amount = Decimal(str(amount))

        if quotation_no:
            record_key = (
                customer_id,
                quotation_no,
                quotation_date,
                amount,
            )
        else:
            record_key = (
                customer_id,
                "NO_QUOTATION_NUMBER",
                quotation["id"],
            )

        if record_key in seen_quotations:
            continue

        seen_quotations.add(record_key)

        quotation_values[customer_id] += amount
        quotation_counts[customer_id] += 1


    # Generate recommendations
    results = []

    for customer in customers:
        customer_id = customer.pk
        recommendation_leads = []

        for lead in customer_leads.get(customer_id, []):
            followup = latest_followups.get(lead.pk)

            lead_type = (
                (lead.typeoflead or "")
                .strip()
                .lower()
                .replace(" ", "")
            )

            outcome = (
                (followup.order_status or "").strip()
                if followup else ""
            )

            final_status = (
                latest_final_outcomes.get(lead.pk, "") or ""
            ).strip()

            is_won = (
                outcome == "Close Win"
                or final_status == "Deal Done"
            )

            is_lost = (
                outcome == "Close Loss"
                or lead_type == "lossoforder"
            )

            is_not_interested = lead_type == "notinterested"

            # Match the active-lead classification used by feature engineering
            if is_won or is_lost or is_not_interested:
                status = "closed"
            else:
                status = "open"

            followup_date = (
                followup.next_followup_date
                if followup else None
            )

            remarks = (
                (
                    followup.followup_remark
                    or followup.followup_comment
                    or ""
                )
                if followup else ""
            )

            recommendation_leads.append({
                "id": lead.pk,
                "status": status,
                "followup_date": followup_date,
                "remarks": remarks,
                "is_won": is_won,
                "is_lost": is_lost,
                "is_not_interested": is_not_interested,
            })

        transaction_count = transaction_counts.get(customer_id, 0)

        recommendation = build_customer_recommendation(
            recommendation_leads,
            transaction_count=transaction_count,
            quotation_count=quotation_counts.get(customer_id, 0),
            quotation_value=float(
                quotation_values.get(customer_id, Decimal("0.00"))
            ),
        )

        results.append({
            "customer_id": customer_id,
            "customer_name": customer.fullname,
            "lead_count": len(recommendation_leads),
            "transaction_count": transaction_count,
            **recommendation,
            "quotation_count": quotation_counts.get(customer_id, 0),
            "quotation_value": round(
                float(quotation_values.get(customer_id, Decimal("0.00"))),
                2,
            ),
        })

    return results
