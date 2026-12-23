
import json
import math
import os
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.utils import timezone


SNAPSHOT_DIR = Path(settings.BASE_DIR) / "var"

SNAPSHOT_FILE = (
    SNAPSHOT_DIR / "customer_intelligence_snapshot.json"
)


def _make_json_safe(value):
    """Convert dashboard data into JSON-compatible values."""

    if value is None:
        return None

    if isinstance(value, Decimal):
        return float(value)

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, dict):
        return {
            str(key): _make_json_safe(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple, set)):
        return [_make_json_safe(item) for item in value]

    # Handle NumPy arrays and scalar values without requiring
    # NumPy to be imported here.
    if hasattr(value, "tolist"):
        return _make_json_safe(value.tolist())

    if hasattr(value, "item"):
        return _make_json_safe(value.item())

    if isinstance(value, float) and not math.isfinite(value):
        return None

    if isinstance(value, (str, int, float, bool)):
        return value

    raise TypeError(
        f"Unsupported snapshot data type: {type(value).__name__}"
    )


def load_customer_intelligence_snapshot():
    """Load the latest successfully saved dashboard snapshot."""

    if not SNAPSHOT_FILE.exists():
        return None

    try:
        with SNAPSHOT_FILE.open("r", encoding="utf-8") as file:
            return json.load(file)

    except (OSError, ValueError, TypeError):
        return None


def refresh_customer_intelligence_snapshot():
    """Recalculate dashboard data and save it atomically."""

    # Import here to avoid a circular import when the dashboard
    # itself uses this snapshot service.
    from crmapp.views import _build_customer_intelligence_context

    context = _build_customer_intelligence_context()
    safe_context = _make_json_safe(context)

    refreshed_at = timezone.now()

    snapshot = {
        "refreshed_at": refreshed_at.isoformat(),
        "context": safe_context,
    }

    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".tmp",
            prefix="customer_intelligence_",
            dir=SNAPSHOT_DIR,
            delete=False,
        ) as temp_file:

            temp_path = Path(temp_file.name)

            json.dump(
                snapshot,
                temp_file,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )

        # Replace the previous snapshot only after the new
        # snapshot has been written successfully.
        os.replace(temp_path, SNAPSHOT_FILE)

    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()

    return snapshot
