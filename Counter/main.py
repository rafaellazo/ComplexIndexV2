import os
import hashlib
import re
import zipfile
from collections import Counter
from tempfile import TemporaryDirectory

from django.db import transaction
from django.db.models import Sum
from django.core.files import File

from .models import ConcealmentReview, TotalCountReport, Report, TotalCount
from .stopwords import STOPWORDS_ES
from .utils import (
    CONTROL, quitar_tildes,
    extraer_texto_pdf_inteligente, 
    encontrar_compañia_año,
    calcular_metricas_complejidad,
    contar_palabras_tecnicas
)

from .cleaner import limpiar_texto_estructural, extraer_palabras_limpias

# --- Constantes ---
STOPWORDS_ES_NORMALIZADAS = set(quitar_tildes(p) for p in STOPWORDS_ES)

# --- Funciones utilitarias ---

def count_words(texto: str) -> Counter:
    """Cuenta las palabras en un texto, aplicando saneamiento estructural, des-duplicación y filtrado fonotáctico."""
    palabras_limpias = extraer_palabras_limpias(texto, STOPWORDS_ES_NORMALIZADAS)
    return Counter(palabras_limpias)


def find_paragraph(report: Report, palabra: str):
    palabra_norm = quitar_tildes(palabra.lower().strip())
    texto = report.extracted_text or ""
    parrafos = re.split(r'\n{2,}|\r\n{2,}', texto)
    resultado = []
    for p in parrafos:
        p_limpio = p.strip()
        if not p_limpio:
            continue
        texto_norm = quitar_tildes(p_limpio.lower())

        ocurrencias = len(re.findall(rf"\b{re.escape(palabra_norm)}\b", texto_norm))

        if ocurrencias > 0:
            resultado.append({
                "paragraph": p_limpio,
                "count": ocurrencias
            })

    return resultado


def sincronizar_palabras_total_count(palabras, workspace=None):
    """
    Sincroniza de forma matemáticamente exacta la tabla TotalCount
    con la suma real de todos los TotalCountReport vigentes para las palabras dadas,
    aislado por espacio de trabajo.
    Evita la acumulación duplicada o palabras fantasma tras eliminaciones.
    """
    if not palabras:
        return

    palabras_lista = list(palabras)
    chunk_size = 500  # Procesa en lotes para respetar límites de parámetros SQL en SQLite
    for i in range(0, len(palabras_lista), chunk_size):
        chunk = palabras_lista[i:i + chunk_size]
        query = TotalCountReport.objects.filter(word__in=chunk)
        if workspace:
            query = query.filter(report__workspace=workspace)

        sumas = (
            query
            .values("word")
            .annotate(total=Sum("quantity"))
        )
        totales_dict = {item["word"]: item["total"] for item in sumas}

        existentes = {tc.word: tc for tc in TotalCount.objects.filter(workspace=workspace, word__in=chunk)}
        to_create = []
        to_update = []
        to_delete = []

        for p in chunk:
            tot = totales_dict.get(p, 0)
            if tot > 0:
                if p in existentes:
                    tc = existentes[p]
                    if tc.quantity != tot:
                        tc.quantity = tot
                        to_update.append(tc)
                else:
                    to_create.append(TotalCount(workspace=workspace, word=p, quantity=tot))
            else:
                if p in existentes:
                    to_delete.append(p)

        if to_create:
            TotalCount.objects.bulk_create(to_create, batch_size=500)
        if to_update:
            TotalCount.objects.bulk_update(to_update, ["quantity"], batch_size=500)
        if to_delete:
            TotalCount.objects.filter(workspace=workspace, word__in=to_delete).delete()


# --- Funciones principales ---

ENGINE_VERSION = "2026.12.1"
MIN_WORDS = 20


def _same_file(upload, existing):
    if not existing or not os.path.isfile(existing.path) or existing.size != upload.size:
        return False

    def checksum(stream):
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
        return h.digest()

    upload.seek(0)
    with open(existing.path, "rb") as stream:
        matches = checksum(upload) == checksum(stream)
    upload.seek(0)
    return matches


def analyze(text):
    if CONTROL.search(text):
        raise ValueError("Texto con caracteres de control. Revisar OCR.")
    text = limpiar_texto_estructural(text)
    text = "\n\n".join(part.replace("\n", " ") for part in re.split(r"\n\s*\n", text))
    metrics = calcular_metricas_complejidad(text)
    if metrics["total_words"] < MIN_WORDS:
        raise ValueError("Menos de 20 palabras útiles. Revisar el archivo y el OCR.")
    counts = count_words(text)
    if not counts:
        raise ValueError("Sin términos válidos para conteo. Revisar el documento.")
    return text, metrics, counts


@transaction.atomic
def save_analysis(report, result, *, upload=False):
    """Confirma texto, métricas, detalle y consolidado en la misma transacción."""
    text, metrics, counts = result
    if report.pk:
        if ConcealmentReview.objects.filter(report=report).exists():
            raise ValueError("El reporte tiene revisiones manuales. Se conserva sin cambios.")
        if not Report.objects.filter(pk=report.pk, workspace=report.workspace,
                                     file=report.file.name, extracted_text=report.extracted_text,
                                     total_words=report.total_words, company_id=report.company_id,
                                     year=report.year).exists():
            raise ValueError("El reporte cambió durante el análisis. Repita la operación.")
    if report.company_id and report.company.workspace_id != report.workspace_id:
        raise ValueError("La empresa pertenece a otro espacio.")
    if upload and (not report.company_id or not report.year):
        company, year = encontrar_compañia_año(text, workspace=report.workspace)
        report.company = report.company or company
        report.year = report.year or year
    report.extracted_text = text
    for key in ("total_words", "unique_words", "total_sentences", "total_syllables",
                "avg_word_length", "avg_sentence_length"):
        setattr(report, key, metrics[key])
    report.inflesz_score = metrics["inverted_inflesz"]
    report.technical_words_count = contar_palabras_tecnicas(text, report.year, workspace=report.workspace)
    if upload:
        others = Report.objects.filter(workspace=report.workspace, company=report.company,
                                       year=report.year).exclude(pk=report.pk).only("file")
        if any(_same_file(upload, other.file) for other in others):
            raise ValueError("Este archivo ya existe para la misma empresa y período.")
        if report.pk and report.archived_copies.exists() and not _same_file(upload, report.file):
            raise ValueError("El reporte representa copias archivadas. No se sustituyó el PDF.")
        if not report.pk or not _same_file(upload, report.file):
            report.file = upload
    if report.duplicate_of_id:
        raise ValueError("Copia archivada. Use el reporte principal.")
    report.needs_review = False
    report.save()
    previous = {row.word: row for row in TotalCountReport.objects.filter(report=report)}
    stale = sorted(previous.keys() - counts.keys())
    for start in range(0, len(stale), 500):
        TotalCountReport.objects.filter(report=report, word__in=stale[start:start+500]).delete()
    create, update = [], []
    for word, qty in counts.items():
        old = previous.get(word)
        if old is None:
            create.append(TotalCountReport(report=report, word=word, quantity=qty))
        elif old.quantity != qty:
            old.quantity = qty
            update.append(old)
    TotalCountReport.objects.bulk_create(create, batch_size=250)
    TotalCountReport.objects.bulk_update(update, ["quantity"], batch_size=250)
    sincronizar_palabras_total_count(previous.keys() | counts.keys(), workspace=report.workspace)


def process_report(report_path, report_instance, *, filename=None):
    try:
        result = analyze(extraer_texto_pdf_inteligente(report_path))
        if filename:
            with open(report_path, "rb") as stream:
                save_analysis(report_instance, result, upload=File(stream, name=filename))
        else:
            save_analysis(report_instance, result)
        return {"success": True, "total_words": report_instance.total_words,
                "unique_words": report_instance.unique_words}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def process_upload(upload, report):
    # Cerrar antes de abrir con PyMuPDF, también en Windows.
    with TemporaryDirectory() as directory:
        path = os.path.join(directory, "candidate.pdf")
        with open(path, "wb") as stream:
            for chunk in upload.chunks():
                stream.write(chunk)
        return process_report(path, report, filename=os.path.basename(upload.name))


def process_zip_item(path, company, overwrite, workspace):
    name = os.path.basename(path)
    candidates = Report.objects.filter(workspace=workspace, name=name, duplicate_of__isnull=True)
    if company:
        candidates = candidates.filter(company=company)
    matches = list(candidates[:2])
    if matches and not overwrite:
        return None, {"skipped": True}
    if matches and not company and matches[0].company_id:
        raise ValueError("Seleccione la empresa antes de sobrescribir desde un ZIP.")
    if len(matches) > 1:
        raise ValueError("Hay varios reportes con el mismo nombre. Revise la empresa.")
    with open(path, "rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ValueError("El archivo no tiene cabecera PDF.")
    report = matches[0] if matches else Report(workspace=workspace, company=company, name=name)
    return report, process_report(path, report, filename=name)


def process_zip(zip_path: str, company=None, overwrite=False, workspace=None) -> dict:
    """
    Manejo robusto de archivo ZIP:
    - Filtra carpetas de sistema (ej: __MACOSX) y archivos temporales (._*).
    - Permite omitir o sobrescribir duplicados en el espacio de trabajo.
    - Devuelve resumen estadístico de la importación.
    """
    processed = 0
    skipped = 0
    errors = []

    with zipfile.ZipFile(zip_path, "r") as zip_ref, TemporaryDirectory() as temp_dir:
        zip_ref.extractall(temp_dir)

        for root, dirs, files in os.walk(temp_dir):
            if "__MACOSX" in root:
                continue

            for filename in sorted(files):
                if filename.startswith(".") or filename.startswith("._") or not filename.lower().endswith(".pdf"):
                    continue

                file_path = os.path.join(root, filename)

                try:
                    report, res = process_zip_item(file_path, company, overwrite, workspace)
                    if res.get("skipped"):
                        skipped += 1
                        continue
                    if res.get("success"):
                        processed += 1
                    elif res.get("warning"):
                        errors.append(f"{filename}: {res['warning']}")
                    else:
                        errors.append(f"{filename}: {res.get('error', 'Error en extracción')}")
                except Exception as e:
                    errors.append(f"{filename}: {str(e)}")

    return {
        "processed": processed,
        "skipped": skipped,
        "errors": errors
    }
