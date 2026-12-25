
from django.utils import timezone


def build_customer_recommendation(
    leads,
    transaction_count=0,
    quotation_count=0,
    quotation_value=0,
):
    """
    Generate transparent customer-specific CRM recommendations.
    Recommendations are based only on recorded CRM information.
    """

    today = timezone.localdate()

    active_leads = [
        lead for lead in leads
        if lead.get("status") in ("open", "in_process")
    ]

    overdue_leads = [
        lead for lead in active_leads
        if lead.get("followup_date")
        and lead["followup_date"] < today
    ]

    won_leads = [lead for lead in leads if lead.get("is_won")]
    lost_leads = [lead for lead in leads if lead.get("is_lost")]
    not_interested_leads = [
        lead for lead in leads if lead.get("is_not_interested")
    ]

    quotation_value = float(quotation_value or 0)

    # 1. Overdue follow-ups
    if overdue_leads:
        lead = min(
            overdue_leads,
            key=lambda item: item["followup_date"],
        )

        return {
            "recommended_action": "Verify overdue lead status",
            "recommendation_reason": (
                f"Lead #{lead['id']} has an overdue follow-up date of "
                f"{lead['followup_date']}. Verify its current status "
                "and determine whether customer contact is required."
            ),
            "priority": "High",
        }

    # 2. Active leads
    if active_leads:
        lead = active_leads[0]
        remarks = (lead.get("remarks") or "").lower()

        if any(word in remarks for word in ("quotation", "qtn", "quote")):
            action = "Follow up on quotation"
            reason = (
                f"Lead #{lead['id']} contains a quotation-related "
                "follow-up remark. Review the enquiry and confirm "
                "the next steps."
            )

        elif len(active_leads) > 1:
            action = "Prioritize open customer enquiries"
            reason = (
                f"The customer has {len(active_leads)} open leads. "
                "Review their requirements and coordinate the pending "
                "follow-up activities."
            )

        elif lead.get("followup_date"):
            action = "Confirm scheduled customer follow-up"
            reason = (
                f"Lead #{lead['id']} has a recorded follow-up date of "
                f"{lead['followup_date']}. Confirm the discussion "
                "and update the lead accordingly."
            )

        else:
            action = "Confirm next steps with customer"
            reason = (
                f"Lead #{lead['id']} is still open. Contact the customer "
                "to understand the current requirement and agree on "
                "the next steps."
            )

        return {
            "recommended_action": action,
            "recommendation_reason": reason,
            "priority": "Medium",
        }

    # 3. Customers with quotation history
    if quotation_count > 0 and quotation_value > 0:

        if quotation_count > 1:
            action = "Review quotation history and follow up"
            reason = (
                f"The customer has {quotation_count} recorded quotations "
                f"with a cumulative quotation value of "
                f"₹{quotation_value:,.2f}. Review the quotation history "
                "and identify any relevant follow-up opportunities."
            )

        else:
            action = "Review recorded customer quotation"
            reason = (
                f"The customer has a recorded quotation value of "
                f"₹{quotation_value:,.2f}. Review the quotation details "
                "and assess whether further discussion is required."
            )

        return {
            "recommended_action": action,
            "recommendation_reason": reason,
            "priority": "Medium",
        }

    # 4. Customers with invoice transactions
    if transaction_count > 0:
        return {
            "recommended_action": "Explore future service opportunities",
            "recommendation_reason": (
                f"The customer has {transaction_count} recorded invoice "
                "transactions and no currently open leads. Review previous "
                "business activity and identify relevant future services."
            ),
            "priority": "Medium",
        }

    # 5. Previously converted customers
    if won_leads:
        return {
            "recommended_action": "Explore repeat business opportunities",
            "recommendation_reason": (
                f"The customer has {len(won_leads)} previously converted "
                "lead(s). Review the relationship and identify opportunities "
                "for additional requirements or services."
            ),
            "priority": "Medium",
        }

    # 6. Previously lost opportunities
    if lost_leads:
        return {
            "recommended_action": "Review previously lost opportunities",
            "recommendation_reason": (
                f"The customer has {len(lost_leads)} lead(s) recorded as "
                "lost. Review the previous enquiry history before considering "
                "future engagement."
            ),
            "priority": "Low",
        }

    # 7. Customers marked not interested
    if not_interested_leads:
        return {
            "recommended_action": "Review previous customer interest",
            "recommendation_reason": (
                "Previous lead records indicate that the customer was "
                "marked as not interested. Review the history before "
                "initiating any new engagement."
            ),
            "priority": "Low",
        }

    # 8. Other completed lead history
    if leads:
        return {
            "recommended_action": "Review completed lead history",
            "recommendation_reason": (
                f"The customer has {len(leads)} recorded lead(s), "
                "but no currently open leads, invoice transactions "
                "or recorded quotation value. Review the previous "
                "interactions before deciding on further engagement."
            ),
            "priority": "Low",
        }

    # 9. No recorded business activity
    return {
        "recommended_action": "Assess customer requirements",
        "recommendation_reason": (
            "No matched lead history, invoice transactions or recorded "
            "quotation value were found. Review the customer profile "
            "to determine whether any engagement is appropriate."
        ),
        "priority": "Low",
    }
