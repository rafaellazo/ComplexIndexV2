"""Archiva copias exactas sin alterar archivos ni detalles históricos."""
import hashlib
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Counter.models import Report, ConcealmentReview
from Counter.report_metrics import eligible


def parse_ids(value):
    try:
        return {int(i) for i in value.split(",")} if value else set()
    except ValueError as exc:
        raise CommandError("Se requieren identificadores separados por comas.") from exc


class Command(BaseCommand):
    help = "Agrupa por espacio, empresa, año y SHA-256. Por defecto solo simula."

    def add_arguments(self, parser):
        parser.add_argument("--workspace-id", required=True, type=int)
        parser.add_argument("--preferred", default="")
        parser.add_argument("--review", default="")
        parser.add_argument("--expected", type=int)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **opts):
        preferred = parse_ids(opts["preferred"])
        review = parse_ids(opts["review"])
        reports = Report.objects.filter(workspace_id=opts["workspace_id"], duplicate_of=None)
        valid = set(eligible(reports).values_list("pk", flat=True))
        groups = defaultdict(list)
        missing = set()
        root = Path(settings.MEDIA_ROOT).resolve()
        for pk, company, year, name in reports.order_by("pk").values_list("pk", "company_id", "year", "file"):
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                missing.add(pk)
                continue
            if not company or not year:
                continue
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").digest()
            groups[company, year, digest].append(pk)

        copies = {}
        selected = set()
        for members in groups.values():
            if len(members) < 2:
                continue
            priority = (preferred | review).intersection(members)
            if len(priority) > 1:
                raise CommandError("Más de un representante solicitado en un grupo.")
            keep = min(members, key=lambda pk: (pk not in priority, pk not in valid, pk))
            selected.add(keep)
            copies.update({pk: keep for pk in members if pk != keep})

        if preferred and selected != preferred | review:
            raise CommandError("Los grupos actuales no coinciden con los representantes procesados.")
        if not review.issubset(selected) or not preferred.issubset(valid) or preferred & review:
            raise CommandError("Verifique los identificadores de revisión y los resultados válidos.")
        if opts["expected"] is not None and len(copies) != opts["expected"]:
            raise CommandError("Cambió la cantidad esperada de copias.")
        if ConcealmentReview.objects.filter(report_id__in=list(copies)).exists():
            raise CommandError("Hay copias con revisiones manuales. Se requiere revisión.")
        if reports.filter(pk__in=list(copies), archived_copies__isnull=False).exists():
            raise CommandError("No se puede archivar un reporte que ya representa otras copias.")
        self.stdout.write(f"Grupos: {len(selected)}. Copias: {len(copies)}. Sin archivo: {sorted(missing)}.")
        if not opts["apply"]:
            return
        for pk, keep in copies.items():
            reports.filter(pk=pk).update(duplicate_of_id=keep)
        reports.filter(pk__in=review | missing).update(needs_review=True)
        count = eligible(reports).count()
        self.stdout.write(f"Incluidos: {count}. Pendientes: {reports.count()-count}.")
