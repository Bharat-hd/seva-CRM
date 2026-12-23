
from django.core.management.base import BaseCommand, CommandError

from crmapp.services.customer_intelligence_snapshot import (
    refresh_customer_intelligence_snapshot,
)


class Command(BaseCommand):
    help = "Refresh and save the Customer Intelligence dashboard snapshot."

    def handle(self, *args, **options):
        self.stdout.write("Starting Customer Intelligence refresh...")

        try:
            snapshot = refresh_customer_intelligence_snapshot()

            self.stdout.write(
                self.style.SUCCESS(
                    "Customer Intelligence snapshot refreshed successfully."
                )
            )

            self.stdout.write(
                f"Refreshed at: {snapshot['refreshed_at']}"
            )

        except Exception as exc:
            raise CommandError(
                f"Customer Intelligence refresh failed: {exc}"
            ) from exc
