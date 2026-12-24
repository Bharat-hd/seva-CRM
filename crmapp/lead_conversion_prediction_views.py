"""Lead conversion prediction dashboard for the TEIM CRM.

Uses only existing CRM lead/follow-up models. No database schema changes.
Training labels are derived only from explicit Close Win / Close Loss outcomes
in main_followup and Deal Done in finalfollowup.
"""

import csv
from collections import Counter
from datetime import date
import pandas as pd
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from crmapp.models import (
    UserProfile,
    lead_management,
    main_followup,
    firstfollowup,
    secondfollowup,
    thirdfollowup,
    finalfollowup,
)

try:
    from sklearn.compose import ColumnTransformer
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import OneHotEncoder, StandardScaler
    SKLEARN_AVAILABLE = True
except ImportError:  # Dashboard remains usable with an explanatory message.
    SKLEARN_AVAILABLE = False


POSITIVE = "converted"
NEGATIVE = "not_converted"


def _safe_date(value):
    return value if value else None


def _lead_features(lead, related):
    """Build a consistent feature row from fields that exist in crmapp/models.py."""
    today = timezone.localdate()
    enquiry_date = _safe_date(lead.enquirydate)
    first_date = _safe_date(lead.firstfollowupdate)
    age_days = max((today - enquiry_date).days, 0) if enquiry_date else None
    first_followup_delay = max((first_date - enquiry_date).days, 0) if first_date and enquiry_date else None

    first = related["first"].get(lead.pk)
    second = related["second"].get(lead.pk)
    third = related["third"].get(lead.pk)
    final = related["final"].get(lead.pk)
    main_rows = related["main"].get(lead.pk, [])

    # This CRM model has customersegment/maincategory/subcategory, not an
    # industry field. customersegment is used as the available business segment.
    return {
        "lead_source": lead.sourceoflead or "Unknown",
        "business_segment": lead.customersegment or "Unknown",
        "lead_type": lead.typeoflead or "Unknown",
        "main_category": lead.maincategory or "Unknown",
        "sub_category": lead.subcategory or "Unknown",
        "stage": lead.stage if lead.stage is not None else 0,
        "lead_age_days": age_days,
        "first_followup_delay_days": first_followup_delay,
        "main_followup_count": len(main_rows),
        "has_first_followup": int(first is not None),
        "has_second_followup": int(second is not None),
        "has_third_followup": int(third is not None),
        "quotation_given": (first.quotationgiven if first else "Unknown") or "Unknown",
        "email_sent": (first.mailsent if first else "Unknown") or "Unknown",
        "customer_meeting": (first.customermeeting if first else "Unknown") or "Unknown",
        "negotiation_stage": (second.negotiationstage if second else "Unknown") or "Unknown",
        "second_email_sent": (second.mailsent2 if second else "Unknown") or "Unknown",
    }


def _related_data(leads):
    ids = [lead.pk for lead in leads]
    main_map = {}
    for row in main_followup.objects.filter(lead_id__in=ids).order_by("created_at", "pk"):
        main_map.setdefault(row.lead_id, []).append(row)

    def latest_map(queryset):
        result = {}
        for row in queryset.filter(lead_id__in=ids).order_by("pk"):
            result[row.lead_id] = row
        return result

    return {
        "main": main_map,
        "first": latest_map(firstfollowup.objects.all()),
        "second": latest_map(secondfollowup.objects.all()),
        "third": latest_map(thirdfollowup.objects.all()),
        "final": latest_map(finalfollowup.objects.all()),
    }


def _outcome_labels(leads, related):
    """Return only explicit outcome labels; don't treat Hot/Warm/Cold as outcomes."""
    labels = {}
    for lead in leads:
        outcomes = []
        for row in related["main"].get(lead.pk, []):
            status = (row.order_status or "").strip().lower()
            if status == "close win":
                outcomes.append((row.created_at, POSITIVE))
            elif status == "close loss":
                outcomes.append((row.created_at, NEGATIVE))

        final_row = related["final"].get(lead.pk)
        if final_row and (final_row.finalstatus or "").strip().lower() == "deal done":
            # finalfollowup has no timestamp; use its primary key as an ordering
            # proxy only when there is no explicit main-followup decision.
            outcomes.append((None, POSITIVE))

        if final_row and (final_row.finalstatus or "").strip().lower() == "deal done":
            labels[lead.pk] = POSITIVE
        elif outcomes:
            dated = [item for item in outcomes if item[0] is not None]
            if dated:
                labels[lead.pk] = max(dated, key=lambda item: item[0])[1]
            else:
                labels[lead.pk] = outcomes[-1][1]
    return labels


def _build_model(feature_rows, labels):
    if not SKLEARN_AVAILABLE:
        return None, "scikit-learn is not installed", 0, Counter()

    training = [(feature_rows[pk], label) for pk, label in labels.items() if pk in feature_rows]
    class_counts = Counter(label for _, label in training)
    if len(training) < 10 or len(class_counts) < 2 or min(class_counts.values(), default=0) < 2:
        return None, "Not enough labelled examples (need at least 10 records and 2 examples per outcome)", len(training), class_counts

    categorical = ["lead_source", "business_segment", "lead_type", "main_category", "sub_category",
                   "quotation_given", "email_sent", "customer_meeting", "negotiation_stage", "second_email_sent"]
    numeric = ["stage", "lead_age_days", "first_followup_delay_days", "main_followup_count",
               "has_first_followup", "has_second_followup", "has_third_followup"]

    # sklearn compatibility across supported versions.
    try:
        encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    except TypeError:
        encoder = OneHotEncoder(handle_unknown="ignore", sparse=False)

    preprocess = ColumnTransformer([
        ("categorical", Pipeline([("imputer", SimpleImputer(strategy="constant", fill_value="Unknown")),
                                   ("encoder", encoder)]), categorical),
        ("numeric", Pipeline([("imputer", SimpleImputer(strategy="median")),
                              ("scale", StandardScaler())]), numeric),
    ])
    model = Pipeline([
        ("preprocess", preprocess),
        ("classifier", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=42)),
    ])
    X = pd.DataFrame([row for row, _ in training])
    y = [label for _, label in training]
    model.fit(X, y)
    return model, "Logistic Regression", len(training), class_counts


@login_required
def lead_conversion_prediction_dashboard(request):
    leads = list(lead_management.objects.all().order_by("-enquirydate", "-pk"))
    related = _related_data(leads)
    feature_rows = {lead.pk: _lead_features(lead, related) for lead in leads}
    labels = _outcome_labels(leads, related)
    model, model_status, training_count, class_counts = _build_model(feature_rows, labels)

    probabilities_by_pk = {}
    if model is not None and leads:
        rows = pd.DataFrame([feature_rows[lead.pk] for lead in leads])
        probabilities = model.predict_proba(rows)
        classes = list(model.named_steps["classifier"].classes_)
        positive_index = classes.index(POSITIVE)
        for lead, probability in zip(leads, probabilities):
            probabilities_by_pk[lead.pk] = float(probability[positive_index])

    predictions = []
    for lead in leads:

        # Determine the actual next follow-up date.
        # Main follow-ups are already sorted by created_at and pk
        # inside _related_data(), so the last record is the latest.
        lead_main_followups = related["main"].get(lead.pk, [])
        latest_main_followup = (
            lead_main_followups[-1] if lead_main_followups else None
        )

        next_followup_date = lead.firstfollowupdate
        next_followup_closed = False

        if latest_main_followup:
            latest_status = (
                latest_main_followup.order_status or ""
            ).strip().lower()

            if latest_status in ("close win", "close loss"):
                next_followup_closed = True
                next_followup_date = None

            elif latest_main_followup.next_followup_date:
                next_followup_date = latest_main_followup.next_followup_date
        feat = feature_rows[lead.pk]
        lbl = labels.get(lead.pk)
        outcome_status = (
            "Converted" if lbl == POSITIVE
            else ("Not Converted" if lbl == NEGATIVE else "Open")
        )
        cname = lead.customername or "Unnamed lead"
        initials = "".join(p[0] for p in str(cname).split()[:2]).upper() or "L"

        if lead.pk in probabilities_by_pk:
            score = probabilities_by_pk[lead.pk]
            prob_pct = round(score * 100, 1)
            classification = "Likely to Convert" if score >= 0.5 else "Unlikely to Convert"
        else:
            prob_pct = None
            classification = "Pending ML"


        predictions.append({
            "lead": lead,
            "initials": initials,
            "probability": prob_pct,
            "classification": classification,
            "label": lbl,
            "outcome_status": outcome_status,
            "followup_count": feat["main_followup_count"],
            "age_days": feat["lead_age_days"],
            "quotation_given": feat["quotation_given"],
            "customer_meeting": feat["customer_meeting"],
            "next_followup_date": next_followup_date,
            "next_followup_closed": next_followup_closed,
        })


    # Compute chart aggregates across all leads
    source_counter = Counter((item["lead"].sourceoflead or "Unknown").strip() or "Unknown" for item in predictions)
    segment_counter = Counter((item["lead"].customersegment or "Unknown").strip() or "Unknown" for item in predictions)
    outcome_counter = Counter(item["outcome_status"] for item in predictions)
    stage_counter = Counter(f"Stage {item['lead'].stage if item['lead'].stage is not None else 0}" for item in predictions)

    query = (request.GET.get("q") or "").strip().lower()
    classification_filter = request.GET.get("classification", "").strip()
    source_filter = request.GET.get("source", "").strip()
    segment_filter = request.GET.get("segment", "").strip()
    sort_by = request.GET.get("sort", "recent").strip()

    filtered = predictions
    if query:
        filtered = [
            item for item in filtered
            if query in (item["lead"].customername or "").lower()
            or query in (item["lead"].sourceoflead or "").lower()
            or query in (item["lead"].customersegment or "").lower()
            or query in str(item["lead"].pk)
        ]
    if classification_filter:
        filtered = [item for item in filtered if item["classification"] == classification_filter]
    if source_filter:
        filtered = [item for item in filtered if ((item["lead"].sourceoflead or "Unknown").strip() or "Unknown") == source_filter]
    if segment_filter:
        filtered = [item for item in filtered if ((item["lead"].customersegment or "Unknown").strip() or "Unknown") == segment_filter]


        if sort_by == "stage_desc":
            filtered.sort(
            key=lambda i: (
                -(i["lead"].stage or 0),
                -i["followup_count"]
            )
        )

    elif sort_by == "prob_desc" and model is not None:
        filtered.sort(
            key=lambda i: (
                -(i["probability"] or 0),
                -i["lead"].pk
            )
        )

    elif sort_by == "name_asc":
        filtered.sort(
            key=lambda i: (
                (i["lead"].customername or "").strip().casefold() or "unnamed lead",
                -(i["lead"].enquirydate.toordinal() if i["lead"].enquirydate else 0),
                -i["lead"].pk
            )
        )

    elif sort_by == "date_asc":
        # Oldest enquiry dates first; undated records last.
        filtered.sort(
            key=lambda i: (
                i["lead"].enquirydate is None,
                i["lead"].enquirydate or date.max,
                i["lead"].pk
            )
        )

    elif sort_by == "date_desc":
        # Newest enquiry dates first; undated records last.
        dated = [i for i in filtered if i["lead"].enquirydate is not None]
        undated = [i for i in filtered if i["lead"].enquirydate is None]

        dated.sort(
            key=lambda i: (i["lead"].enquirydate, i["lead"].pk),
            reverse=True
        )

        filtered = dated + undated

    else:
        sort_by = "recent"

    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="seva_lead_conversion.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow([
            "Lead ID", "Lead Name", "Source", "Segment", "Lead Type",
            "Stage", "Enquiry Date", "Follow-ups", "Outcome Status",
            "Conversion Probability (%)", "Classification",
        ])
        for item in filtered:
            lead = item["lead"]
            writer.writerow([
                lead.pk,
                lead.customername or "Unnamed lead",
                lead.sourceoflead or "",
                lead.customersegment or "",
                lead.typeoflead or "",
                lead.stage if lead.stage is not None else "",
                lead.enquirydate.isoformat() if lead.enquirydate else "",
                item["followup_count"],
                item["outcome_status"],
                item["probability"] if item["probability"] is not None else "Pending ML",
                item["classification"],
            ])
        return response

    likely_count = sum(1 for item in predictions if item["classification"] == "Likely to Convert")
    unlikely_count = sum(1 for item in predictions if item["classification"] == "Unlikely to Convert")
    hot_count = sum(1 for item in predictions if (item["lead"].typeoflead or "").strip().lower() == "hot")
    try:
        per_page = int(request.GET.get("per_page", 10))
    except (TypeError, ValueError):
        per_page = 10
    if per_page not in (10, 25, 50, 100):
        per_page = 10
    paginator = Paginator(filtered, per_page)
    page_obj = paginator.get_page(request.GET.get("page"))

    role = ""
    try:
        role = request.user.userprofile.role
    except (UserProfile.DoesNotExist, AttributeError):
        pass

    ordered_sources = sorted(source_counter.keys(), key=lambda k: (-source_counter[k], k))
    ordered_segments = sorted(segment_counter.keys(), key=lambda k: (-segment_counter[k], k))
    ordered_stages = sorted(stage_counter.keys())
    outcome_keys = ["Converted", "Not Converted", "Open"]

    chart_payload = {
        "modelReady": model is not None,
        "sourceLabels": ordered_sources,
        "sourceCounts": [source_counter[k] for k in ordered_sources],
        "segmentLabels": ordered_segments,
        "segmentCounts": [segment_counter[k] for k in ordered_segments],
        "outcomeLabels": outcome_keys,
        "outcomeCounts": [outcome_counter.get(k, 0) for k in outcome_keys],
        "stageLabels": ordered_stages,
        "stageCounts": [stage_counter[k] for k in ordered_stages],
    }

    context = {
        "page_obj": page_obj,
        "per_page": per_page,
        "total_leads": len(leads),
        "filtered_count": len(filtered),
        "labelled_leads": training_count,
        "converted_labels": class_counts.get(POSITIVE, 0),
        "not_converted_labels": class_counts.get(NEGATIVE, 0),
        "open_leads": outcome_counter.get("Open", 0),
        "hot_count": hot_count,
        "likely_count": likely_count,
        "unlikely_count": unlikely_count,
        "model_status": model_status,
        "model_ready": model is not None,
        "query": request.GET.get("q", ""),
        "classification_filter": classification_filter,
        "source_filter": source_filter,
        "segment_filter": segment_filter,
        "sort_by": sort_by,
        "available_sources": ordered_sources,
        "available_segments": ordered_segments,
        "role": role,
        "today": date.today(),
        "chart_payload": chart_payload,
    }
    return render(request, "lead_conversion_prediction.html", context)
