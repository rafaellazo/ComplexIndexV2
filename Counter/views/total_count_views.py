from django.core.paginator import Paginator
from django.db.models import Sum, Count
from django.db.models.functions import Trim, Lower
from ..cleaner import quitar_tildes
from ..report_metrics import eligible, indices
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
import openpyxl

from ..models import Company, ExpertWord, TotalCountReport, Report
from ..workspace_utils import get_active_workspace


def selected_reports(request):
    reports = Report.objects.filter(workspace=get_active_workspace(request))
    for param, field in (("selected_year", "year"), ("company", "company_id")):
        value = request.GET.get(param)
        if value:
            if not value.isdecimal():
                return reports.none()
            reports = reports.filter(**{field: value})
    return reports


def valid_ids(request):
    if not hasattr(request, "_valid_report_ids"):
        request._valid_report_ids = list(eligible(selected_reports(request)).values_list("pk", flat=True))
    return request._valid_report_ids


def get_filtered_total_counts(request):
    rows = TotalCountReport.objects.filter(report_id__in=valid_ids(request), quantity__gt=0)
    name = request.GET.get("selected_list")
    if name:
        lists = ExpertWord.objects.filter(workspace=get_active_workspace(request))
        if name.startswith("id:") and name[3:].isdecimal():
            lists = lists.filter(pk=int(name[3:]))
        else:
            lists = lists.filter(name=name)
        terms = {quitar_tildes(str(w).strip().lower()) for group in lists for w in group.words or [] if w}
        rows = rows.filter(word__in=terms)
    return rows.values("word").annotate(quantity=Sum("quantity")).order_by("-quantity", "word")


def frequency_stats(rows):
    stats = rows.aggregate(total=Sum("quantity"), terms=Count("word"))
    count = stats["terms"] or 0
    return count, (stats["total"] or 0) / count if count else 0


def get_word_average(total_counts, average):
    return {
        item["word"]: round(item["quantity"] / average, 2) if average > 0 else 0
        for item in total_counts
    }


def get_complexity_metrics(request, offset=0, limit=None):
    """
    Obtiene los reportes filtrados con sus métricas de complejidad calculadas.
    Retorna una lista de diccionarios con datos por reporte dentro del espacio de trabajo activo.
    """
    queryset = (Report.objects.filter(pk__in=valid_ids(request)).select_related("company")
                .defer("extracted_text").order_by(Lower("company__name"), Lower("name"), "pk"))
    if limit is not None:
        queryset = queryset[offset:offset + limit]

    reports_data = []
    
    for report in queryset:
        reports_data.append({
            "ruc": report.company.ruc if report.company else "N/A",
            "company_name": report.company.name if report.company else "Sin empresa",
            "year": report.year or "N/A",
            "report_name": report.name,
            "total_words": report.total_words or 0,
            "unique_words": report.unique_words or 0,
            "total_sentences": report.total_sentences,
            "total_syllables": report.total_syllables,
            "avg_word_length": report.avg_word_length or 0,
            "avg_sentence_length": report.avg_sentence_length or 0,
            "technical_words": report.technical_words_count or 0,
            **indices(report),
        })
    
    return reports_data


@login_required
def total_count_view(request):
    current_ws = get_active_workspace(request)
    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or request.GET.get("ajax") == "1"
    )

    # -------------------------------------------------------------------------
    # 1. Endpoint AJAX de alta velocidad (JSON) para paginar y filtrar sin recargar
    # -------------------------------------------------------------------------
    if is_ajax:
        action = request.GET.get("action", "words")

        if action == "words":
            search_query = request.GET.get("search", "").strip().lower()
            rank_filter = request.GET.get("rank", "all")
            sort_col = request.GET.get("sort", "quantity")
            sort_dir = request.GET.get("dir", "desc")
            try:
                page_num = int(request.GET.get("page", 1) or 1)
            except (ValueError, TypeError):
                page_num = 1
            raw_page_size = request.GET.get("page_size", "25")

            queryset = get_filtered_total_counts(request)

            _, global_avg = frequency_stats(queryset)
            if search_query:
                queryset = queryset.filter(word__icontains=quitar_tildes(search_query))
            if rank_filter == "min5":
                queryset = queryset.filter(quantity__gte=5)
            elif rank_filter in ("top50", "top100"):
                top = list(queryset.values_list("word", flat=True)[:int(rank_filter[3:])])
                queryset = queryset.filter(word__in=top)
            prefix = "-" if sort_dir == "desc" else ""
            ordering = "word" if sort_col == "word" else "quantity"
            words_list = queryset.order_by(prefix + ordering, "word")
            total_items = words_list.count()

            if raw_page_size == "all":
                page_size = min(total_items or 1, 500)
            else:
                try:
                    page_size = int(raw_page_size)
                except (ValueError, TypeError):
                    page_size = 25
            page_size = max(1, page_size)

            paginator = Paginator(words_list, page_size)
            page_obj = paginator.get_page(page_num)

            words_data = [
                {
                    "word": item["word"],
                    "quantity": item["quantity"],
                    "weight": round(item["quantity"] / global_avg, 2) if global_avg > 0 else 0,
                }
                for item in page_obj
            ]

            return JsonResponse({
                "success": True,
                "total": total_items,
                "page": page_obj.number,
                "total_pages": paginator.num_pages,
                "page_size": page_size,
                "average": round(global_avg, 2),
                "words": words_data,
            })

        elif action == "complexity":
            search_query = request.GET.get("search", "").strip().lower()
            sort_col = request.GET.get("sort", "company")
            sort_dir = request.GET.get("dir", "asc")
            try:
                page_num = int(request.GET.get("page", 1) or 1)
            except (ValueError, TypeError):
                page_num = 1
            raw_page_size = request.GET.get("page_size", "25")

            metrics = get_complexity_metrics(request)

            if search_query:
                metrics = [
                    m for m in metrics
                    if search_query in str(m.get("ruc", "")).lower()
                    or search_query in str(m.get("company_name", "")).lower()
                    or search_query in str(m.get("report_name", "")).lower()
                    or search_query in str(m.get("year", "")).lower()
                ]

            reverse_sort = (sort_dir == "desc")
            if sort_col == "ruc":
                metrics.sort(key=lambda x: str(x.get("ruc", "")), reverse=reverse_sort)
            elif sort_col == "company" and reverse_sort:
                metrics.reverse()
            elif sort_col == "year":
                metrics.sort(key=lambda x: str(x.get("year", "")), reverse=reverse_sort)
            elif sort_col == "complexity":
                metrics.sort(key=lambda x: float(x.get("complexity_general", 0)), reverse=reverse_sort)
            elif sort_col == "diversity":
                metrics.sort(key=lambda x: float(x.get("diversity_index", 0)), reverse=reverse_sort)
            elif sort_col == "readability":
                metrics.sort(key=lambda x: float(x.get("readability_index", 0)), reverse=reverse_sort)
            elif sort_col == "density":
                metrics.sort(key=lambda x: float(x.get("technical_density", 0)), reverse=reverse_sort)

            total_items = len(metrics)
            if raw_page_size == "all":
                page_size = min(total_items or 1, 500)
            else:
                try:
                    page_size = int(raw_page_size)
                except (ValueError, TypeError):
                    page_size = 25
            page_size = max(1, page_size)

            paginator = Paginator(metrics, page_size)
            page_obj = paginator.get_page(page_num)

            return JsonResponse({
                "success": True,
                "total": total_items,
                "page": page_obj.number,
                "total_pages": paginator.num_pages,
                "page_size": page_size,
                "reports": list(page_obj),
            })

    # -------------------------------------------------------------------------
    # 2. Renderizado Inicial de Página (HTML ultrarrápido con SSR paginado)
    # -------------------------------------------------------------------------
    total_counts_qs = get_filtered_total_counts(request)

    reports_qs = Report.objects.filter(workspace=current_ws)
    companies_qs = Company.objects.filter(workspace=current_ws)
    expert_lists = ExpertWord.objects.filter(workspace=current_ws).select_related("expert__user")

    years = reports_qs.exclude(year__isnull=True).values_list("year", flat=True).distinct().order_by("-year")
    companies = companies_qs.filter(report__isnull=False).distinct().annotate(clean_name=Trim("name")).order_by("clean_name")

    selected_list_name = request.GET.get("selected_list")
    selected_year = request.GET.get("selected_year")
    selected_company_id = request.GET.get("company")

    total_words_count, average = frequency_stats(total_counts_qs)

    # Paginación de palabras para la primera página
    words_paginator = Paginator(total_counts_qs, 25)
    words_page = words_paginator.get_page(1)
    word_average = get_word_average(words_page, average)

    # Métricas de complejidad optimizadas (primera página rápida)
    total_complexity_count = len(valid_ids(request))
    complexity_page = get_complexity_metrics(request, offset=0, limit=25)

    selected_company = None
    if selected_company_id and selected_company_id.isdecimal():
        selected_company = Company.objects.filter(
            id=selected_company_id, workspace=current_ws
        ).first()

    return render(request, "totalcount.html", {
        "total_counts": words_page,
        "total_words_count": total_words_count,
        "companies": companies,
        "average": round(average, 2),
        "copies": selected_reports(request).filter(duplicate_of__isnull=False).count(),
        "pending_count": selected_reports(request).filter(duplicate_of__isnull=True).count() - total_complexity_count,
        "excluded_count": selected_reports(request).count() - total_complexity_count,
        "word_average": word_average,
        "expert_lists": expert_lists,
        "selected_list_name": selected_list_name,
        "years": years,
        "selected_year": selected_year,
        "selected_company": selected_company,
        "complexity_metrics": complexity_page,
        "total_complexity_count": total_complexity_count,
    })



@login_required
def export_total_count_excel(request):
    total_counts = get_filtered_total_counts(request)  # ya devuelve valores agrupados
    total_quantity = sum(item["quantity"] for item in total_counts)
    count = len(total_counts)
    average = total_quantity / count if count > 0 else 0
    word_average = get_word_average(total_counts, average)

    # Crear Excel
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Conteo Total"
    ws.append(["Palabra", "Cantidad", "Peso"])  # Solo columnas globales

    for item in total_counts:
        ws.append([
            item["word"],
            item["quantity"],
            word_average.get(item["word"], 0),
        ])

    ws.append([])
    ws.append(["", "Promedio total:", round(average, 2)])

    metrics_sheet = wb.create_sheet("Índice de complejidad")
    columns = {
        "ruc": "RUC", "company_name": "Empresa", "year": "Año", "report_name": "Reporte",
        "total_words": "Palabras léxicas", "unique_words": "Palabras únicas",
        "total_sentences": "Oraciones", "total_syllables": "Sílabas estimadas",
        "avg_word_length": "Longitud media de palabra", "avg_sentence_length": "Palabras por oración",
        "technical_words": "Términos técnicos distintos", "complexity_general": "Complejidad",
        "diversity_index": "Diversidad", "readability_index": "Legibilidad (0-1)",
        "technical_density": "Densidad técnica",
    }
    metrics_sheet.append(list(columns.values()))
    for row_number, report in enumerate(get_complexity_metrics(request), start=2):
        metrics_sheet.append([report[k] for k in columns])
        for col_number in range(1, 5):
            cell = metrics_sheet.cell(row_number, col_number)
            if isinstance(cell.value, str):
                cell.data_type = "s"
    for sheet in (ws, metrics_sheet):
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            sheet.column_dimensions[cell.column_letter].width = max(18, len(cell.value) + 4)
    metrics_sheet.column_dimensions["B"].width = 42
    metrics_sheet.column_dimensions["D"].width = 42
    metrics_sheet.auto_filter.ref = metrics_sheet.dimensions
    coverage = wb.create_sheet("Cobertura")
    coverage.append(["Reportes incluidos", len(valid_ids(request))])
    coverage.append(["Reportes excluidos", selected_reports(request).count() - len(valid_ids(request))])
    coverage.append(["Lista de conteo", request.GET.get("selected_list") or "Todas"])
    coverage["B3"].data_type = "s"
    coverage.append(["Escala de legibilidad", "0 a 1. Los valores más altos indican mayor legibilidad."])
    coverage.append(["Frecuencias", "Términos después de aplicar los filtros léxicos."])
    coverage.append(["Complejidad", "Documento completo. No se limita a la lista de conteo."])
    copies = selected_reports(request).filter(duplicate_of__isnull=False).count()
    coverage.append(["Copias archivadas", copies])
    coverage.append(["Pendientes de revisión", selected_reports(request).count() - copies - len(valid_ids(request))])
    coverage.column_dimensions["A"].width = 28
    coverage.column_dimensions["B"].width = 76

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename=conteo_total.xlsx'
    wb.save(response)
    return response