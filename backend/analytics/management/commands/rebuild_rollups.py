from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from analytics.services import write_rollups


class Command(BaseCommand):
    help = "Rebuild full UTC hourly buckets within retained raw history."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="start", required=True)
        parser.add_argument("--to", dest="end", required=True)

    def handle(self, *args, **options):
        try:
            start = datetime.fromisoformat(options["start"])
            end = datetime.fromisoformat(options["end"])
        except ValueError as exc:
            raise CommandError("Use ISO 8601 timestamps with a UTC offset.") from exc
        try:
            result = write_rollups(bounds=(start, end))
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        except DatabaseError as exc:
            raise CommandError(
                "Rollup rebuild failed. No aggregate changes were committed."
            ) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Rebuilt [{result.start.isoformat()}, {result.end.isoformat()}) UTC. "
                f"Affected aggregate rows: {result.affected_rows}."
            )
        )
