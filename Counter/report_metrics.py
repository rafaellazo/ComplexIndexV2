"""Criterios compartidos por el panel, el conteo y su exportación."""
from django.db.models import F, Exists, OuterRef, Q
from .models import TotalCountReport
from .main import MIN_WORDS
from .utils import CONTROL, calcular_complejidad_general


def eligible(reports):
    detail = TotalCountReport.objects.filter(report_id=OuterRef("pk"))
    return reports.filter(
        Exists(detail), Q(duplicate_of__isnull=True, needs_review=False), Q(company__isnull=True) | Q(company__workspace_id=F("workspace_id")),
        total_words__gte=MIN_WORDS, unique_words__range=(1, F("total_words")),
        total_sentences__gt=0, total_syllables__gt=0, avg_word_length__gt=0,
        avg_sentence_length__gt=0, inflesz_score__range=(0, 1),
        technical_words_count__isnull=False, extracted_text__isnull=False,
    ).exclude(extracted_text__regex=CONTROL.pattern).exclude(extracted_text__regex=r"^\s*$")


def indices(report):
    diversity = report.unique_words / report.total_words
    readability = 1 - report.inflesz_score
    density = report.technical_words_count / report.total_words
    return {
        "diversity_index": round(diversity, 3),
        "readability_index": round(readability, 3),
        "technical_density": round(density, 3),
        "complexity_general": calcular_complejidad_general(diversity, readability, density),
    }
