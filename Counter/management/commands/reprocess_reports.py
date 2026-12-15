import multiprocessing
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q


def _init_worker():
    import django
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "WordCounter.settings")
    django.setup()


def _compute(item):
    # Los procesos secundarios no importan modelos hasta inicializar Django.
    from Counter.main import analyze
    from Counter.utils import extraer_texto_pdf_inteligente
    path, text = item
    try:
        if path is not None:
            if not path or not Path(path).is_file():
                raise ValueError("Falta el archivo. No se utilizará texto previo.")
            text = extraer_texto_pdf_inteligente(path)
        return analyze(text), None
    except Exception as exc:
        return None, str(exc)


class Command(BaseCommand):
    help = "Simula por defecto. --apply confirma cada documento junto con sus conteos."

    def add_arguments(self, parser):
        parser.add_argument(
            "--workspace-id",
            type=int,
            default=None,
            help="ID del espacio de trabajo a reprocesar (obligatorio para aplicar).",
        )
        parser.add_argument(
            "--from-file",
            action="store_true",
            help="Vuelve a leer el archivo PDF físico en disco en lugar de usar el extracted_text guardado.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Límite máximo de reportes a reprocesar.",
        )
        parser.add_argument(
            "--only-residual",
            action="store_true",
            help="Filtra solo reportes con texto residual (entre 1 y 19 palabras).",
        )
        parser.add_argument(
            "--only-pending",
            action="store_true",
            help="Filtra solo reportes pendientes sin palabras (total_words NULL o cero).",
        )
        parser.add_argument(
            "--report-ids",
            type=str,
            default=None,
            help="Lista de IDs de reportes separados por comas (ej. --report-ids 21,223,770).",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=1,
            help="Número de procesos en paralelo para extracción y OCR (ej. --workers 6).",
        )

        parser.add_argument("--only-invalid", action="store_true",
                            help="Extraer de archivo los excluidos de Conteo, incluidos controles y métricas parciales.")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true")
        mode.add_argument("--apply", action="store_true")

    def handle(self, *args, **opts):
        from Counter.models import Report, ConcealmentReview
        from Counter.main import ENGINE_VERSION, save_analysis
        from django.conf import settings

        apply = opts["apply"]
        workers = opts["workers"]
        ws = opts["workspace_id"]
        if apply and not ws:
            raise CommandError("Indique --workspace-id antes de aplicar.")
        if apply and not any(opts[k] for k in ("only_invalid", "only_pending", "only_residual",
                                                "report_ids", "from_file", "limit")):
            raise CommandError("Seleccione reportes o indique --from-file para todo el espacio.")
        if workers < 1 or (opts["limit"] is not None and opts["limit"] < 1):
            raise CommandError("El límite y los procesos deben ser positivos.")
        if sum(opts[k] for k in ("only_pending", "only_residual", "only_invalid")) > 1:
            raise CommandError("Seleccione solo un filtro de estado.")
        qs = Report.objects.filter(duplicate_of__isnull=True).select_related("workspace", "company").order_by("pk")
        if ws is not None:
            qs = qs.filter(workspace_id=ws)
        if opts["report_ids"] is not None:
            ids = opts["report_ids"].split(",")
            if not all(v.strip().isdecimal() for v in ids):
                raise CommandError("Lista de reportes inválida.")
            qs = qs.filter(pk__in=[int(v) for v in ids])
        if opts["only_pending"]:
            qs = qs.filter(Q(total_words=None) | Q(total_words=0))
        if opts["only_residual"]:
            qs = qs.filter(total_words__gt=0, total_words__lt=20)
        if opts["only_invalid"]:
            from Counter.report_metrics import eligible
            qs = qs.exclude(pk__in=eligible(qs).values("pk"))
        pdf = any(opts[k] for k in ("only_invalid", "from_file", "report_ids", "only_pending", "only_residual"))
        if not pdf:
            qs = qs.exclude(extracted_text__isnull=True).exclude(extracted_text="")
        if opts["limit"]:
            qs = qs[:opts["limit"]]
        self.stdout.write(f"Motor {ENGINE_VERSION} | {'APLICAR' if apply else 'SIMULACIÓN'} | "
                          f"{'archivo' if pdf else 'texto almacenado'} | {qs.count()} seleccionados")
        reviewed = set(ConcealmentReview.objects.values_list("report_id", flat=True))
        root = Path(settings.MEDIA_ROOT).resolve()
        pool = multiprocessing.get_context("spawn").Pool(workers, initializer=_init_worker) if workers > 1 else None
        ok = failed = skipped = 0
        try:
            # Acotar memoria y cerrar el cursor de cada lote antes de escribir.
            ids = list(qs.values_list("pk", flat=True))
            size = max(8, workers * 2)
            for start in range(0, len(ids), size):
                batch = Report.objects.select_related("workspace", "company").filter(
                    pk__in=ids[start:start+size]).order_by("pk")
                if ws is not None:
                    batch = batch.filter(workspace_id=ws)
                pending = []
                for report in batch:
                    if report.pk in reviewed:
                        skipped += 1
                        self.stdout.write(f"{report.pk}: omitido por revisión manual")
                        continue
                    path = None
                    if pdf:
                        path = ""
                        if report.file:
                            candidate = (root / report.file.name).resolve()
                            if candidate.is_relative_to(root):
                                path = str(candidate)
                    pending.append((report, (path, "" if pdf else report.extracted_text)))
                items = [item for _, item in pending]
                results = pool.map(_compute, items) if pool else map(_compute, items)
                for (report, _), (result, error) in zip(pending, results):
                    try:
                        if error:
                            raise ValueError(error)
                        words = result[1]["total_words"]
                        if report.total_words and words < report.total_words / 2:
                            raise ValueError("Reducción superior al 50 %. Requiere revisión.")
                        if apply:
                            save_analysis(report, result)
                        self.stdout.write(f"{report.pk}: {words} palabras")
                        ok += 1
                    except Exception as exc:
                        failed += 1
                        self.stderr.write(f"{report.pk}: {exc}")
        finally:
            if pool:
                pool.close()
                pool.join()
        self.stdout.write(f"Aptos: {ok}. Omitidos: {skipped}. Guardados: {ok if apply else 0}.")
        if failed:
            raise CommandError(f"{failed} documentos sin actualizar. Revise los errores.")
