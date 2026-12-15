from django.contrib.auth.decorators import login_required
from django.shortcuts import render, get_object_or_404
from ..models import TotalCountReport, Report
from ..report_metrics import eligible
from ..workspace_utils import get_active_workspace


@login_required
def total_count_report_view(request, report_id):
    current_ws = get_active_workspace(request)
    # Solo reportes del espacio activo: sin espacio activo no se ve nada.
    report = get_object_or_404(Report, id=report_id, workspace=current_ws)

    ready = eligible(Report.objects.filter(pk=report.pk)).exists()
    results = list(TotalCountReport.objects.filter(report=report, quantity__gt=0)
                   .order_by("-quantity", "word")) if ready else []
    conteos = results[:10]

    mid = len(results) // 2
    left = results[:mid]
    right = results[mid:]

    # Rellenar la lista más corta con None para igualar tamaños
    max_len = max(len(left), len(right))
    left += [None] * (max_len - len(left))
    right += [None] * (max_len - len(right))

    paired_results = list(zip(left, right))

    return render(
        request,
        "totalcountreport.html",
        {
            "paired_results": paired_results,
            "report": report,
            "ready": ready,
            "top10_words": conteos,
        },
    )
