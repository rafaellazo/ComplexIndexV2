"""Importación local del paquete v1. La huella esperada debe venir de una auditoría independiente."""
import hashlib
import json
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Counter.main import MIN_WORDS, count_words, sincronizar_palabras_total_count
from Counter.models import Report, TotalCountReport, ConcealmentReview, Workspace
from Counter.utils import CONTROL, calcular_metricas_complejidad, contar_palabras_tecnicas
from .reconcile_counts import differences


FIELDS = ("total_syllables", "total_words", "unique_words", "total_sentences",
          "avg_word_length", "avg_sentence_length", "technical_words_count", "inflesz_score")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def norm(value):
    return " ".join(str(value or "").casefold().split())


def fingerprint(text, metrics, words):
    detail = hashlib.sha256()
    for row in words:
        detail.update(json.dumps(row, ensure_ascii=False).encode() + b"\n")
    return digest([text, [metrics[k] for k in FIELDS], detail.hexdigest()])


def check(condition, message):
    if not condition:
        raise CommandError(message)


def inventory():
    root = Path(settings.MEDIA_ROOT).resolve()
    cache = {}
    result = {}
    for pk, name in Report.objects.values_list("pk", "file"):
        if not name:
            continue
        path = (root / name.replace("\\", "/")).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        if path not in cache:
            with path.open("rb") as stream:
                h = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
                cache[path] = h.hexdigest()
        result[pk] = cache[path]
    return result


def validate_source(src, target):
    text, metrics, words = src["extracted_text"], src["metrics"], src["words"]
    check(src["context_key"] and src["context_key"] == target["context_key"]
          and src["pdf_sha256"] == target["pdf_sha256"], "Origen incompatible.")
    check(text.strip() and not CONTROL.search(text) and metrics["total_words"] >= MIN_WORDS
          and set(metrics) == set(FIELDS), "Resultado incompleto.")
    check(words and len(dict(words)) == len(words)
          and all(isinstance(w, str) and w.strip() and len(w) <= 100
                  and type(q) is int and q > 0 for w, q in words), "Detalle inválido.")
    check(fingerprint(text, metrics, words) == src["result_hash"], "Huella de resultado inválida.")
    calculated = calcular_metricas_complejidad(text)
    for key in FIELDS:
        if key != "technical_words_count":
            actual = calculated["inverted_inflesz" if key == "inflesz_score" else key]
            check(actual == metrics[key], f"Métrica incompatible: {key}.")


class Command(BaseCommand):
    help = "Valida un paquete auditado. Sin --apply solo simula."

    def add_arguments(self, parser):
        parser.add_argument("--package", required=True, type=Path)
        parser.add_argument("--sha256", required=True)
        parser.add_argument("--workspace-id", required=True, type=int)
        parser.add_argument("--expected", type=int, default=892)
        parser.add_argument("--recount", action="store_true",
                            help="Sustituir las frecuencias del paquete por el recuento del motor local.")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        raw = Path(opts["package"]).read_bytes()
        check(hashlib.sha256(raw).hexdigest() == opts["sha256"], "El archivo no coincide con la huella auditada.")
        data = json.loads(raw)
        rows = data["rows"]
        check(data["format_version"] == 1 and len(rows) == opts["expected"] > 0, "Paquete inesperado.")
        check(len({(x["source"]["workspace_id"], x["source"]["workspace_key"]) for x in rows}) == 1,
              "Varios espacios de origen.")
        for side in ("source", "target"):
            check(len({x[side]["id"] for x in rows}) == len(rows), "Identificadores repetidos.")
        check(len({x["target"]["pdf_sha256"] for x in rows}) == len(rows), "Documentos repetidos.")
        check(Report.objects.count() == data["target_report_count"], "Cambió la población de destino.")
        changed_reports = changed_terms = 0
        for item in rows:
            src = item["source"]
            validate_source(src, item["target"])
            old = dict(src["words"])
            current = count_words(src["extracted_text"])
            if current != old:
                changed_reports += 1
                changed_terms += sum(old.get(w) != current.get(w) for w in old.keys() | current.keys())
                if opts["recount"]:
                    check(current, "El motor actual dejó un detalle vacío.")
                    src["words"] = sorted(current.items())
        self.stdout.write(f"Diferencias con el motor actual: {changed_reports} reportes, "
                          f"{changed_terms} pares reporte-término.")
        self.stdout.write("Frecuencias del motor actual." if opts["recount"] else "Frecuencias del paquete.")
        with transaction.atomic():
            ws = Workspace.objects.filter(pk=opts["workspace_id"], is_archived=False).first()
            check(ws and Report.objects.count() == data["target_report_count"], "Destino incompatible.")
            hashes = inventory()
            frequencies = Counter(hashes.values())
            ids = [x["target"]["id"] for x in rows]
            check(not ConcealmentReview.objects.filter(report_id__in=ids).exists(), "Existen revisiones manuales.")
            reports = Report.objects.filter(workspace=ws).select_related("company").in_bulk(ids)
            check(len(reports) == len(rows), "Faltan destinos en el espacio elegido.")
            check(not differences(ws), "Consolidado previo inconsistente. Revise reconcile_counts.")
            pending = []
            for item in rows:
                src, target = item["source"], item["target"]
                r = reports[target["id"]]
                sha = target["pdf_sha256"]
                check(hashes.get(r.pk) == sha and frequencies[sha] == 1 and r.company_id
                      and r.company.workspace_id == ws.pk and r.company.ruc and r.year
                      and digest([norm(r.company.ruc), r.year]) == target["context_key"]
                      and digest(norm(ws.name)) == target["workspace_key"], f"Destino ambiguo o modificado: {r.pk}.")
                metrics = dict(src["metrics"])
                metrics["technical_words_count"] = contar_palabras_tecnicas(src["extracted_text"], r.year, ws)
                current = {key: getattr(r, key) for key in FIELDS}
                details = dict(TotalCountReport.objects.filter(report=r).values_list("word", "quantity"))
                if current == metrics and r.extracted_text == src["extracted_text"] and details == dict(src["words"]):
                    continue
                check(not details and not (r.extracted_text or "").strip()
                      and all(v is None for v in current.values())
                      and fingerprint(r.extracted_text or "", current, []) == target["result_hash"],
                      f"Destino con resultados previos: {r.pk}.")
                r.extracted_text = src["extracted_text"]
                for key, value in metrics.items():
                    setattr(r, key, value)
                pending.append((r, src["words"]))
            self.stdout.write(f"Verificados: {len(rows)}. Idénticos: {len(rows)-len(pending)}. "
                              f"Pendientes: {len(pending)}. Detalles: {sum(len(w) for _, w in pending)}.")
            if not opts["apply"] or not pending:
                self.stdout.write("Sin escrituras.")
                return
            Report.objects.bulk_update([r for r, _ in pending], ["extracted_text", *FIELDS], batch_size=40)
            affected = set()
            for r, words in pending:
                TotalCountReport.objects.bulk_create(
                    [TotalCountReport(report=r, word=w, quantity=q) for w, q in words], batch_size=250)
                affected.update(w for w, _ in words)
            sincronizar_palabras_total_count(affected, ws)
            check(not differences(ws), "Consolidado inconsistente. Operación revertida.")
        self.stdout.write(f"Confirmados: {len(pending)}. SHA-256 {opts['sha256']}")
