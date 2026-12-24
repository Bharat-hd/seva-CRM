import csv
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.core.paginator import Paginator
from django.utils import timezone

from .models import customer_details, service_management, TaxInvoice, PaymentsRecord, invoice
from amc.models import AMCContract, AMCServiceVisit


# Customer Lifetime Value baseline settings. The CRM does not hold item-level
# cost, so gross margin is an explicit assumption rather than a measured value.
CLV_GROSS_MARGIN = Decimal("0.30")


def _clv_date(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    return value


def _clv_decimal(value):
    try:
        return Decimal(str(value or 0))
    except Exception:
        return Decimal("0")


def _build_clv_summary(today):
    """Calculate baseline CLV from live Seva invoices/services/AMC records."""
    customers = list(customer_details.objects.all().order_by("fullname"))
    ids = [customer.pk for customer in customers]
    if not ids:
        return {
            "rows": [], "total": Decimal("0"), "eligible": 0,
            "high": 0, "medium": 0, "low": 0, "insufficient": 0,
            "margin_pct": 30,
        }

    tax_map = defaultdict(list)
    for item in TaxInvoice.objects.filter(customer_id__in=ids).only(
        "id", "customer_id", "grand_total", "dated", "created_at"
    ):
        amount = _clv_decimal(item.grand_total)
        dt = _clv_date(item.dated) or _clv_date(item.created_at)
        if amount > 0 and (dt is None or dt <= today):
            tax_map[item.customer_id].append((amount, dt, "Tax invoice"))

    legacy_map = defaultdict(list)
    for item in invoice.objects.filter(customer_id__in=ids).only(
        "id", "customer_id", "total_amount_with_gst", "total_amount", "date"
    ):
        amount = _clv_decimal(item.total_amount_with_gst or item.total_amount)
        dt = _clv_date(item.date)
        if amount > 0 and (dt is None or dt <= today):
            legacy_map[item.customer_id].append((amount, dt, "Invoice"))

    service_map = defaultdict(list)
    service_missing = defaultdict(list)

    for item in service_management.objects.filter(
        customer_id__in=ids, is_complaint=False
    ).only(
        "id", "customer_id", "service_date", "lead_date",
        "total_price_with_gst", "total_price", "total_charges"
    ):
        amount = _clv_decimal(
            item.total_price_with_gst
            or item.total_price
            or item.total_charges
        )

        dt = _clv_date(item.service_date) or _clv_date(item.lead_date)

        if amount > 0 and (dt is None or dt <= today):
            service_map[item.customer_id].append((amount, dt, "Service"))

        elif amount <= 0 and (dt is None or dt <= today):
            service_missing[item.customer_id].append(
                f"Service record #{item.id}: "
                "no usable amount in total_price_with_gst, "
                "total_price or total_charges"
            )

    amc_starts = defaultdict(list)
    for contract in AMCContract.objects.filter(customer_id__in=ids).only(
        "id", "customer_id", "start_date"
    ):
        if contract.start_date and contract.start_date <= today:
            amc_starts[contract.customer_id].append(contract.start_date)

    rows = []
    for customer in customers:
        # Prefer tax invoices; use legacy invoices or service charges only as
        # fallbacks so the same commercial activity is not counted twice.
        transactions = tax_map[customer.pk] or legacy_map[customer.pk] or service_map[customer.pk]
        missing_clv_inputs = []
        if not tax_map[customer.pk] and not legacy_map[customer.pk]:
            missing_clv_inputs.extend(service_missing[customer.pk])
        revenue = sum((entry[0] for entry in transactions), Decimal("0"))
        dates = [entry[1] for entry in transactions if entry[1]]
        dates.extend(amc_starts[customer.pk])
        first_date = min(dates) if dates else None
        count = len(transactions)

        if count and revenue > 0:
            observed_days = max(1, (today - first_date).days) if first_date else 365
            duration_years = max(Decimal("1.0"), Decimal(observed_days) / Decimal("365.25"))
            average_value = revenue / Decimal(count)
            frequency = Decimal(count) / duration_years
            clv = average_value * frequency * duration_years * CLV_GROSS_MARGIN
            has_data = True
        else:
            average_value = frequency = duration_years = clv = Decimal("0")
            has_data = False

        rows.append({
            "customer": customer,
            "transaction_count": count,
            "average_value": average_value,
            "frequency": frequency,
            "duration": duration_years,
            "clv": clv,
            "has_data": has_data,
            "missing_clv_inputs": missing_clv_inputs,
        })

    values = sorted(row["clv"] for row in rows if row["has_data"])
    if values:
        low_cut = values[int((len(values) - 1) * 0.33)]
        high_cut = values[int((len(values) - 1) * 0.67)]
    else:
        low_cut = high_cut = Decimal("0")

    for row in rows:
        if not row["has_data"]:
            row["band"] = "Insufficient data"
            row["band_key"] = "insufficient"
        elif row["clv"] >= high_cut:
            row["band"] = "High"
            row["band_key"] = "high"
        elif row["clv"] >= low_cut:
            row["band"] = "Medium"
            row["band_key"] = "medium"
        else:
            row["band"] = "Low"
            row["band_key"] = "low"
        row["clv_display"] = row["clv"].quantize(Decimal("0.01"))
        row["average_display"] = row["average_value"].quantize(Decimal("0.01"))
        row["frequency_display"] = row["frequency"].quantize(Decimal("0.01"))
        row["duration_display"] = row["duration"].quantize(Decimal("0.1"))

    ordered = sorted(rows, key=lambda row: row["clv"] if row["has_data"] else Decimal("-1"), reverse=True)
    return {
        "rows": ordered,
        "total": sum((row["clv"] for row in rows if row["has_data"]), Decimal("0")),
        "eligible": len(values),
        "high": sum(row["band_key"] == "high" for row in rows),
        "medium": sum(row["band_key"] == "medium" for row in rows),
        "low": sum(row["band_key"] == "low" for row in rows),
        "insufficient": sum(row["band_key"] == "insufficient" for row in rows),
        "margin_pct": int(CLV_GROSS_MARGIN * 100),
    }


def _days_since(value, today):
    if not value:
        return None
    if hasattr(value, "date"):
        value = value.date()
    return max(0, (today - value).days)


def _build_customer_rows():
    """Build customer-level retention signals from live Seva CRM records."""
    today = timezone.localdate()
    customers = list(customer_details.objects.all().order_by("fullname"))
    ids = [c.pk for c in customers]
    if not ids:
        return [], today

    service_map = defaultdict(list)

    for row in service_management.objects.filter(
        customer_id__in=ids, is_complaint=False
    ).only("id", "customer_id", "service_date", "lead_date", "total_price_with_gst",
           "total_price", "total_charges", "contract_type"):
        service_map[row.customer_id].append(row)

    invoice_map = defaultdict(list)
    for row in TaxInvoice.objects.filter(customer_id__in=ids).only(
        "id", "customer_id", "dated", "created_at", "grand_total"
    ):
        invoice_map[row.customer_id].append(row)

    contract_map = defaultdict(list)
    for row in AMCContract.objects.filter(customer_id__in=ids).only(
        "id", "customer_id", "start_date", "end_date", "status",
        "is_active", "renewal_status", "renewal_requested_at", "total_amount"
    ):
        contract_map[row.customer_id].append(row)

    complaint_counts = defaultdict(int)
    for customer_id in service_management.objects.filter(
        customer_id__in=ids, is_complaint=True
    ).values_list("customer_id", flat=True):
        complaint_counts[customer_id] += 1

    due_map = defaultdict(Decimal)
    for customer_id, due in PaymentsRecord.objects.filter(
        main_invoice__customer_id__in=ids
    ).values_list("main_invoice__customer_id", "amount_remaining"):
        if due and due > 0:
            due_map[customer_id] += due

    visit_map = defaultdict(list)
    for visit in AMCServiceVisit.objects.filter(
        amc__customer_id__in=ids
    ).select_related("product", "amc", "crm_service"):
        # Keep actual visit metadata so the dashboard can explain the event.
        visit_dt = (
            visit.crm_service_created_at.date()
            if visit.crm_service_created_at else visit.service_date
        )
        if visit_dt:
            product_name = getattr(visit.product, "product_name", None) if visit.product_id else None
            contract_no = getattr(visit.amc, "contract_number", None) if visit.amc_id else None
            visit_status = getattr(visit, "allocation_status", None)
            detail_parts = ["AMC visit"]
            if product_name:
                detail_parts.append(str(product_name))
            if contract_no:
                detail_parts.append(f"Contract {contract_no}")
            if visit_status:
                detail_parts.append(f"Status: {str(visit_status).replace('_', ' ').title()}")
            if getattr(visit, "remarks", None):
                detail_parts.append(str(visit.remarks).strip())
            visit_map[visit.amc.customer_id].append((visit_dt, "AMC Service Visit", " Â· ".join(detail_parts)))

    rows = []
    for customer in customers:
        services = service_map[customer.pk]
        invoices = invoice_map[customer.pk]
        contracts = sorted(contract_map[customer.pk], key=lambda x: x.end_date or date.min)
        activity_events = []

        for service in services:
            d = service.service_date or service.lead_date
            if d and d <= today:
                service_name = (
                    getattr(service, "service_subject", None)
                    or getattr(service, "service_description", None)
                    or getattr(service, "contract_type", None)
                    or "Service record"
                )
                service_status = None
                # WorkAllocation is exposed through the service reverse relation.
                try:
                    allocations = list(service.work_allocations.all())
                    if allocations:
                        latest_allocation = max(
                            allocations,
                            key=lambda item: getattr(item, "allocated_datetime", None) or getattr(item, "created_at", None) or datetime.min,
                        )
                        service_status = getattr(latest_allocation, "status", None)
                        work_description = getattr(latest_allocation, "work_description", None)
                        if work_description:
                            service_name = str(work_description).strip()
                except Exception:
                    pass
                status_text = f" Â· Status: {service_status}" if service_status else ""
                detail = f"{str(service_name).strip()}{status_text}"
                activity_type = "Service" if service.service_date else "Service Record"
                activity_events.append((d, activity_type, detail))
        for invoice in invoices:
            d = invoice.dated or (invoice.created_at.date() if invoice.created_at else None)
            if d and d <= today:
                invoice_no = (
                    getattr(invoice, "invoice_number", None)
                    or getattr(invoice, "invoice_no", None)
                    or getattr(invoice, "tax_invoice_number", None)
                )
                amount = getattr(invoice, "grand_total", None)
                detail_parts = [f"Invoice {invoice_no}" if invoice_no else "Tax invoice"]
                if amount is not None:
                    detail_parts.append(f"Amount: â‚¹{amount}")
                activity_events.append((d, "Invoice", " Â· ".join(detail_parts)))
        for visit_dt, activity_type, detail in visit_map[customer.pk]:
            if visit_dt and visit_dt <= today:
                activity_events.append((visit_dt, activity_type, detail))
        for contract in contracts:
            renewal_dt = contract.renewal_requested_at.date() if contract.renewal_requested_at else None
            if renewal_dt and renewal_dt <= today:
                renewal_status = getattr(contract, "renewal_status", None) or "Status not recorded"
                activity_events.append((renewal_dt, "AMC Renewal Request", f"Contract {contract.contract_number} Â· Status: {renewal_status}"))

        latest_activity = max(activity_events, key=lambda event: event[0]) if activity_events else None
        last_activity = latest_activity[0] if latest_activity else None
        last_activity_type = latest_activity[1] if latest_activity else None
        last_activity_detail = latest_activity[2] if latest_activity else None
        recency = _days_since(last_activity, today)
        latest_contract = contracts[-1] if contracts else None
        contract_end_age = (
            _days_since(latest_contract.end_date, today)
            if latest_contract and latest_contract.end_date else None
        )
        total_revenue = sum((inv.grand_total or Decimal("0")) for inv in invoices)
        has_history = bool(
            services or invoices or contracts or complaint_counts[customer.pk]
            or due_map[customer.pk] > 0
        )

        label = None
        if latest_contract:
            if latest_contract.is_active and latest_contract.end_date and latest_contract.end_date >= today:
                label = 0
            elif (
                latest_contract.renewal_status in ("NOT_RENEWED", "REJECTED")
                or str(latest_contract.status or "").strip().lower()
                in ("inactive", "completed", "closed", "expired")
            ) and latest_contract.end_date and latest_contract.end_date < today:
                label = 1

        active_contract = bool(
            latest_contract and latest_contract.is_active
            and latest_contract.end_date and latest_contract.end_date >= today
        )
        days_to_contract_end = (
            (latest_contract.end_date - today).days
            if latest_contract and latest_contract.end_date and latest_contract.end_date >= today
            else None
        )

        features = [
            min(recency, 3650) if recency is not None else 0,
            1 if recency is not None else 0,
            len(services), len(invoices), float(total_revenue),
            complaint_counts[customer.pk], float(due_map[customer.pk]),
            min(contract_end_age, 3650) if contract_end_age is not None else 0,
            1 if latest_contract else 0,
        ]
        insufficient_reasons = []
        if not services:
            insufficient_reasons.append("No non-complaint service records")
        if not invoices:
            insufficient_reasons.append("No tax invoice records")
        if not contracts:
            insufficient_reasons.append("No AMC contract records")
        if complaint_counts[customer.pk] == 0:
            insufficient_reasons.append("No complaint records")
        if due_map[customer.pk] <= 0:
            insufficient_reasons.append("No positive outstanding payment balance recorded")

        rows.append({
            "customer": customer, "features": features, "label": label,
            "has_history": has_history, "recency_days": recency,
            "last_activity": last_activity, "last_activity_type": last_activity_type,
            "last_activity_detail": last_activity_detail,
            "insufficient_reasons": insufficient_reasons,
            "service_count": len(services),
            "invoice_count": len(invoices), "revenue": total_revenue,
            "complaint_count": complaint_counts[customer.pk],
            "payment_due": due_map[customer.pk], "latest_contract": latest_contract,
            "active_contract": active_contract, "days_since_amc_end": contract_end_age,
            "days_to_contract_end": days_to_contract_end,
        })
    return rows, today


def _behaviour_score(row):
    """Transparent 0-100 retention-priority score, not a calibrated churn probability."""
    score = 0.0
    drivers = []
    recency = row["recency_days"]

    if recency is not None:
        if recency > 540:
            score += 0.42
            drivers.append("No activity for over 18 months")
        elif recency > 365:
            score += 0.36
            drivers.append("No activity for over 12 months")
        elif recency > 180:
            score += 0.29
            drivers.append("No activity for over 6 months")
        elif recency > 90:
            score += 0.18
            drivers.append("No activity for over 3 months")
        elif recency > 30:
            score += 0.08
            drivers.append("Recent activity is slowing")

    if row["service_count"] == 0:
        score += 0.08
        drivers.append("No recorded service")
    if row["invoice_count"] == 0:
        score += 0.08
        drivers.append("No recorded invoice")
    if row["payment_due"] > 0:
        score += 0.18
        drivers.append("Outstanding payment")

    if row["days_since_amc_end"] is not None:
        age = row["days_since_amc_end"]
        if age > 180:
            score += 0.16
            drivers.append("AMC expired over 6 months ago")
        elif age > 60:
            score += 0.12
            drivers.append("AMC expired over 2 months ago")
        elif age > 0:
            score += 0.08
            drivers.append("AMC recently expired")
    elif row["days_to_contract_end"] is not None and row["days_to_contract_end"] <= 60:
        score += 0.08
        drivers.append("AMC renewal approaching")

    complaint_points = min(row["complaint_count"] * 0.06, 0.18)
    if complaint_points:
        score += complaint_points
        drivers.append(f"{row['complaint_count']} recorded complaint(s)")

    if row["service_count"] + row["invoice_count"] == 1:
        score += 0.04
        drivers.append("Limited transaction history")

    # A current AMC reduces risk, but does not erase unresolved dues or complaints.
    if row["active_contract"] and row["payment_due"] <= 0 and row["complaint_count"] == 0:
        score = max(0.0, score - 0.10)

    row["risk_drivers"] = drivers[:3]
    return max(0.0, min(score, 0.99))


def _score_customers(rows):
    """Use supervised learning only when CRM contains enough explicit renewal outcomes."""
    eligible = [r for r in rows if r["has_history"]]
    model_name = "Behaviour-based retention score"
    validation = None
    training_rows = [r for r in eligible if r["label"] is not None]
    training_count = len(training_rows)
    churned_count = sum(r["label"] == 1 for r in training_rows)
    retained_count = sum(r["label"] == 0 for r in training_rows)

    try:
        if training_count >= 30 and churned_count >= 5 and retained_count >= 5:
            import numpy as np
            from sklearn.linear_model import LogisticRegression
            from sklearn.model_selection import train_test_split
            from sklearn.pipeline import make_pipeline
            from sklearn.preprocessing import StandardScaler
            from sklearn.metrics import accuracy_score, balanced_accuracy_score

            X = np.asarray([r["features"] for r in training_rows], dtype=float)
            y = np.asarray([r["label"] for r in training_rows], dtype=int)
            X_train, X_test, y_train, y_test = train_test_split(
                X, y, test_size=0.25, random_state=42, stratify=y
            )
            model = make_pipeline(StandardScaler(), LogisticRegression(
                max_iter=1000, class_weight="balanced"
            ))
            model.fit(X_train, y_train)
            predictions = model.predict(X_test)
            validation = {
                "accuracy": round(accuracy_score(y_test, predictions) * 100, 1),
                "balanced_accuracy": round(balanced_accuracy_score(y_test, predictions) * 100, 1),
                "test_count": len(y_test),
            }
            model.fit(X, y)
            for row in eligible:
                row["risk"] = float(model.predict_proba([row["features"]])[0][1])
                row["risk_drivers"] = ["Based on historical renewal patterns"]
            model_name = "Logistic Regression (historical renewal outcomes)"
            return model_name, validation, training_count, churned_count, retained_count
    except Exception:
        # Keep the dashboard available if optional ML dependencies are unavailable.
        pass

    for row in eligible:
        row["risk"] = _behaviour_score(row)
    for row in rows:
        if not row["has_history"]:
            row["risk"] = None
            row["risk_drivers"] = []

    return model_name, validation, training_count, churned_count, retained_count


@login_required
def churn_analysis_dashboard(request):
    rows, today = _build_customer_rows()
    clv = _build_clv_summary(today)
    model_name, validation, training_count, churned_count, retained_count = _score_customers(rows)

    # Bands are priority thresholds on a 0-100 score, not probability claims.
    for row in rows:
        if not row["has_history"]:
            row["risk_pct"] = None
            row["risk_level"] = "Insufficient data"
            row["action"] = "Review customer record"
            continue

        risk = row["risk"]
        row["risk_pct"] = round(risk * 100, 1)
        if risk >= 0.60:
            row["risk_level"] = "High"
            if row["payment_due"] > 0:
                row["action"] = "Contact customer about outstanding payment"
            elif row["days_since_amc_end"] is not None and row["days_since_amc_end"] > 0:
                row["action"] = "Contact customer about AMC renewal"
            elif row["complaint_count"]:
                row["action"] = "Resolve complaint and arrange retention call"
            else:
                row["action"] = "Prioritise a customer retention call"
        elif risk >= 0.35:
            row["risk_level"] = "Medium"
            row["action"] = "Schedule a retention follow-up"
        else:
            row["risk_level"] = "Low"
            row["action"] = "Maintain engagement"


    # Preserve risk-based ordering for the customer risk chart.
    risk_sorted_rows = sorted(
        rows,
        key=lambda r: (
            r["risk"] is not None,
            r["risk"] if r["risk"] is not None else -1,
            r["recency_days"] if r["recency_days"] is not None else -1
        ),
        reverse=True
    )


       # Retention table sorting
    ret_sort = request.GET.get("ret_sort", "name_asc").strip()

    if ret_sort == "name_desc":
        rows.sort(
            key=lambda r: (
                (r["customer"].fullname or "Unnamed customer").strip().casefold(),
                r["last_activity"] or date.min
            ),
            reverse=True
        )

    elif ret_sort == "last_activity_desc":
        # Customers with the most recent recorded activity appear first.
        rows.sort(
            key=lambda r: (
                r["last_activity"] is not None,
                r["last_activity"] or date.min,
                (r["customer"].fullname or "").strip().casefold()
            ),
            reverse=True
        )

    elif ret_sort == "last_activity_asc":
        # Customers with the oldest recorded activity appear first;
        # customers without an activity date remain at the bottom.
        rows.sort(
            key=lambda r: (
                r["last_activity"] is None,
                r["last_activity"] or date.max,
                (r["customer"].fullname or "").strip().casefold()
            )
        )

    elif ret_sort == "risk_asc":
        scored = sorted(
            [r for r in rows if r["risk"] is not None],
            key=lambda r: (
                r["risk"],
                (r["customer"].fullname or "").strip().casefold()
            )
        )
        unscored = [r for r in rows if r["risk"] is None]
        rows = scored + unscored

    elif ret_sort == "risk_desc":
        scored = sorted(
            [r for r in rows if r["risk"] is not None],
            key=lambda r: (
                r["risk"],
                (r["customer"].fullname or "").strip().casefold()
            ),
            reverse=True
        )
        unscored = [r for r in rows if r["risk"] is None]
        rows = scored + unscored

    else:
        ret_sort = "name_asc"
        rows.sort(
            key=lambda r: (
                (r["customer"].fullname or "Unnamed customer").strip().casefold(),
                r["last_activity"] is None,
                -r["last_activity"].toordinal() if r["last_activity"] else 0
            )
        )

    # CLV table sorting
    clv_sort = request.GET.get("clv_sort", "name_asc").strip()

    # Reuse the actual latest activity date from the retention activity builder
    # so the CLV table can be sorted on the same customer activity timeline.
    last_activity_by_customer = {
        row["customer"].pk: row.get("last_activity") for row in rows
    }
    for clv_row in clv["rows"]:
        clv_row["last_activity"] = last_activity_by_customer.get(
            clv_row["customer"].pk
        )

    band_order_asc = {
        "low": 0,
        "medium": 1,
        "high": 2,
        "insufficient": 3
    }

    band_order_desc = {
        "high": 0,
        "medium": 1,
        "low": 2,
        "insufficient": 3
    }

    if clv_sort == "name_desc":
        clv["rows"].sort(
            key=lambda r: (
                (r["customer"].fullname or "Unnamed customer").strip().casefold()
            ),
            reverse=True
        )

    elif clv_sort == "last_activity_desc":
        clv["rows"].sort(
            key=lambda r: (
                r["last_activity"] is not None,
                r["last_activity"] or date.min,
                (r["customer"].fullname or "").strip().casefold()
            ),
            reverse=True
        )

    elif clv_sort == "last_activity_asc":
        clv["rows"].sort(
            key=lambda r: (
                r["last_activity"] is None,
                r["last_activity"] or date.max,
                (r["customer"].fullname or "").strip().casefold()
            )
        )

    elif clv_sort == "clv_asc":
        clv["rows"].sort(
            key=lambda r: (
                band_order_asc.get(r["band_key"], 3),
                r["clv"]
            )
        )

    elif clv_sort == "clv_desc":
        clv["rows"].sort(
            key=lambda r: (
                band_order_desc.get(r["band_key"], 3),
                -r["clv"]
            )
        )

    else:
        clv_sort = "name_asc"
        clv["rows"].sort(
            key=lambda r: (
                (r["customer"].fullname or "Unnamed customer").strip().casefold()
            )
        )

    clv["sort_by"] = clv_sort

        # Generate customer initials for retention rows
    for row in rows:
        cname = row["customer"].fullname or "Unnamed customer"
        row["initials"] = "".join(
            p[0] for p in str(cname).split()[:2]
        ).upper() or "C"

    # Generate customer initials for CLV rows
    for row in clv["rows"]:
        cname = row["customer"].fullname or "Unnamed customer"
        row["initials"] = "".join(
            p[0] for p in str(cname).split()[:2]
        ).upper() or "C"

    # Retention summary statistics
    high = sum(r["risk_level"] == "High" for r in rows)
    medium = sum(r["risk_level"] == "Medium" for r in rows)
    low = sum(r["risk_level"] == "Low" for r in rows)
    insufficient = sum(
        r["risk_level"] == "Insufficient data" for r in rows
    )
    inactive_180 = sum(
        r["recency_days"] is not None and r["recency_days"] > 180
        for r in rows
    )
    active_contracts = sum(r["active_contract"] for r in rows)
    churned_labels = sum(r["label"] == 1 for r in rows)

    scored_pcts = [
        r["risk_pct"] for r in rows if r["risk_pct"] is not None
    ]
    avg_risk_count = len(scored_pcts)
    avg_risk_pct = (
        round(sum(scored_pcts) / avg_risk_count, 1)
        if avg_risk_count else None
    )
    total_due = sum(
        (r["payment_due"] for r in rows), Decimal("0")
    )

    # Retention search and filter
    query = (request.GET.get("q") or "").strip().lower()
    risk_filter = request.GET.get("risk", "").strip().lower()

    filtered = rows

    if query:
        filtered = [
            r for r in filtered
            if query in (r["customer"].fullname or "").lower()
            or query in str(r["customer"].customerid or "").lower()
            or query in str(r["customer"].primarycontact or "")
        ]

    if risk_filter in ("high", "medium", "low", "insufficient"):
        target = (
            "Insufficient data"
            if risk_filter == "insufficient"
            else risk_filter.title()
        )
        filtered = [
            r for r in filtered if r["risk_level"] == target
        ]

    # CLV search and filter
    clv_query = (request.GET.get("clv_q") or "").strip().lower()
    clv_band_filter = (
        request.GET.get("clv_band") or ""
    ).strip().lower()

    clv_all_rows = clv["rows"]
    clv_rows = clv_all_rows

    if clv_query:
        clv_rows = [
            r for r in clv_rows
            if clv_query in (r["customer"].fullname or "").lower()
            or clv_query in str(r["customer"].customerid or "").lower()
            or clv_query in str(r["customer"].primarycontact or "")
        ]

    if clv_band_filter in ("high", "medium", "low", "insufficient"):
        clv_rows = [
            r for r in clv_rows
            if r["band_key"] == clv_band_filter
        ]

    # CSV export
    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response.write("\ufeff")
        writer = csv.writer(response)

        if request.GET.get("section") == "clv":
            response["Content-Disposition"] = (
                'attachment; filename="seva_customer_clv.csv"'
            )
            writer.writerow([
                "Customer", "Customer ID", "Transactions",
                "Avg Value", "Purchases/Yr", "Duration (Yrs)",
                "Estimated CLV", "Value Band",
                "Missing CLV Inputs",
            ])

            for r in clv_rows:
                writer.writerow([
                    r["customer"].fullname or "Unnamed customer",
                    r["customer"].customerid or "",
                    r["transaction_count"],
                    r["average_display"],
                    r["frequency_display"],
                    r["duration_display"],
                    r["clv_display"],
                    r["band"],
                    "; ".join(r.get("missing_clv_inputs", [])),
                ])
        else:
            response["Content-Disposition"] = (
                'attachment; filename="seva_customer_retention.csv"'
            )
            writer.writerow([
                "Customer", "Customer ID", "Last Activity Type",
                "Last Activity Details", "Last Activity Date",
                "Days Since Activity", "Risk Score (%)", "Category",
                "Insufficient Data Reasons", "Services", "Invoices",
                "Payment Due", "Complaints", "Next Action",
            ])

            for r in filtered:
                writer.writerow([
                    r["customer"].fullname or "Unnamed customer",
                    r["customer"].customerid or "",
                    r["last_activity_type"] or "No dated activity recorded",
                    r.get("last_activity_detail") or "",
                    r["last_activity"].isoformat() if r["last_activity"] else "",
                    r["recency_days"] if r["recency_days"] is not None else "",
                    r["risk_pct"] if r["risk_pct"] is not None else "",
                    r["risk_level"],
                    "; ".join(r.get("insufficient_reasons", []))
                    if r["risk_level"] == "Insufficient data" else "",
                    r["service_count"],
                    r["invoice_count"],
                    r["payment_due"],
                    r["complaint_count"],
                    r["action"],
                ])

        return response

    # Retention pagination
    try:
        ret_per_page = int(request.GET.get("ret_per_page", 10))
    except (TypeError, ValueError):
        ret_per_page = 10

    if ret_per_page not in (10, 25, 50, 100):
        ret_per_page = 10

    ret_paginator = Paginator(filtered, ret_per_page)
    ret_page_obj = ret_paginator.get_page(request.GET.get("ret_page"))

    # CLV pagination
    try:
        clv_per_page = int(request.GET.get("clv_per_page", 10))
    except (TypeError, ValueError):
        clv_per_page = 10

    if clv_per_page not in (10, 25, 50, 100):
        clv_per_page = 10

    clv_paginator = Paginator(clv_rows, clv_per_page)
    clv_page_obj = clv_paginator.get_page(request.GET.get("clv_page"))

    clv["rows"] = clv_page_obj.object_list
    clv["filtered_count"] = len(clv_rows)
    clv["page_obj"] = clv_page_obj
    clv["per_page"] = clv_per_page
    clv["search_query"] = clv_query
    clv["band_filter"] = clv_band_filter

    active_section = "clv-section" if (
        request.GET.get("section") == "clv"
        or clv_query
        or clv_band_filter
        or request.GET.get("clv_page")
        or request.GET.get("clv_per_page")
    ) else "retention-section"

    # Chart data
    scored_for_chart = [
        r for r in risk_sorted_rows if r["risk_pct"] is not None
    ][:10]

    clv_for_chart = [
        r for r in clv_all_rows if r["has_data"]
    ][:10]

    chart_payload = {
        "riskLabels": [
            "High Risk", "Medium Risk", "Low Risk", "Insufficient Data"
        ],
        "riskCounts": [high, medium, low, insufficient],
        "customerRiskLabels": [
            r["customer"].fullname or "Unnamed"
            for r in scored_for_chart
        ],
        "customerRiskScores": [
            r["risk_pct"] for r in scored_for_chart
        ],
        "customerRiskLevels": [
            r["risk_level"] for r in scored_for_chart
        ],
        "customerServices": [
            r["service_count"] for r in scored_for_chart
        ],
        "customerInvoices": [
            r["invoice_count"] for r in scored_for_chart
        ],
        "clvBandLabels": [
            "High Value", "Medium Value", "Low Value", "Insufficient Data"
        ],
        "clvBandCounts": [
            clv["high"], clv["medium"], clv["low"], clv["insufficient"]
        ],
        "clvCustomerLabels": [
            r["customer"].fullname or "Unnamed"
            for r in clv_for_chart
        ],
        "clvCustomerValues": [
            float(r["clv_display"]) for r in clv_for_chart
        ],
    }

    context = {
        "active_section": active_section,
        "today": today,
        "model_name": model_name,
        "validation": validation,
        "training_count": training_count,
        "churned_count": churned_count,
        "retained_count": retained_count,
        "total_customers": len(rows),
        "high_count": high,
        "medium_count": medium,
        "low_count": low,
        "insufficient_count": insufficient,
        "inactive_180": inactive_180,
        "active_contracts": active_contracts,
        "churned_labels": churned_labels,
        "avg_risk_pct": avg_risk_pct,
        "avg_risk_count": avg_risk_count,
        "total_due": total_due,
        "customers": ret_page_obj.object_list,
        "ret_page_obj": ret_page_obj,
        "ret_per_page": ret_per_page,
        "filtered_count": len(filtered),
        "search_query": query,
        "risk_filter": risk_filter,
        "is_truncated": False,
        "clv": clv,
        "chart_payload": chart_payload,
        "ret_sort": ret_sort,
    }

    return render(request, "churn_analysis.html", context)
