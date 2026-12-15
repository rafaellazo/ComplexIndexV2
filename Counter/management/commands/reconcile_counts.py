"""Reconciliación aritmética. Conserva todos los detalles y revisiones."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Sum

from Counter.main import sincronizar_palabras_total_count
from Counter.models import TotalCountReport, TotalCount, Workspace


def differences(workspace):
    expected = dict(TotalCountReport.objects.filter(report__workspace=workspace)
                    .values("word").annotate(freq=Sum("quantity")).filter(freq__gt=0)
                    .values_list("word", "freq"))
    stored = dict(TotalCount.objects.filter(workspace=workspace).values_list("word", "quantity"))
    return {k for k in expected.keys() | stored.keys() if expected.get(k) != stored.get(k)}


class Command(BaseCommand):
    help = "Compara el consolidado con sus detalles. Solo escribe con --apply."

    def add_arguments(self, parser):
        parser.add_argument("--workspace-id", required=True, type=int)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        workspace = Workspace.objects.filter(pk=options["workspace_id"], is_archived=False).first()
        if not workspace:
            raise CommandError("Espacio inexistente o archivado.")
        changed = differences(workspace)
        self.stdout.write(f"Diferencias: {len(changed)}.")
        if options["apply"] and changed:
            sincronizar_palabras_total_count(changed, workspace)
            if differences(workspace):
                raise CommandError("El consolidado no coincide. Operación revertida.")
            self.stdout.write("Consolidado verificado.")
