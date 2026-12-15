import io
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz
import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from .main import analyze, save_analysis
from .models import Company, Report, TotalCount, TotalCountReport, Workspace, ConcealmentReview
from .utils import calcular_metricas_complejidad

TEXT = "La empresa presenta resultados financieros del ejercicio anual con ingresos y gastos. " * 5


def pdf(scan=False):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(40, 60, 550, 750), TEXT, fontsize=15)
        if scan:
            pix = page.get_pixmap(dpi=180)
            rect = page.rect
            doc.new_page().insert_image(rect, pixmap=pix)
            doc.delete_page(0)
        return doc.tobytes()


class ProcessingTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=folder))
        self.client.force_login(User.objects.create_user("tester", is_staff=True))
        self.ws = Workspace.objects.create(name="Prueba")
        self.company = Company.objects.create(workspace=self.ws, name="EMPRESA", ruc="1234567890123")

    def upload(self, data, year=2025):
        return self.client.post(reverse("upload"), {
            "upload_individual": "1", "company": self.company.pk, "year": year,
            "overwrite": "on", "file": SimpleUploadedFile("informe.pdf", data),
        })

    def test_upload_and_failed_overwrite(self):
        self.assertEqual(self.upload(pdf()).status_code, 302)
        report = Report.objects.get()
        self.assertGreater(report.total_words, 20)
        before = (report.file.name, report.extracted_text, report.total_words)
        self.upload(b"%PDF-broken")
        report.refresh_from_db()
        self.assertEqual(before, (report.file.name, report.extracted_text, report.total_words))
        self.assertTrue(Path(report.file.path).is_file())
        with patch("Counter.main.sincronizar_palabras_total_count", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                save_analysis(report, analyze(TEXT * 2))
        report.refresh_from_db()
        self.assertEqual(report.total_words, before[2])

    def test_spanish_scan(self):
        self.upload(pdf(scan=True))
        self.assertIn("financieros", Report.objects.get().extracted_text.lower())

    def test_zip(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("carpeta/prueba.pdf", pdf())
        batch = self.client.post(reverse("prepare_zip_batch"), {
            "zip_file": SimpleUploadedFile("datos.zip", stream.getvalue()), "company": self.company.pk
        }).json()
        data = {"batch_id": batch["batch_id"], "file_path": batch["files"][0]}
        for expected in (False, True):
            result = self.client.post(reverse("process_zip_item"), data, content_type="application/json").json()
            self.assertEqual(result["skipped"], expected)
        self.assertEqual(Report.objects.count(), 1)

    def test_metrics_views_and_excel(self):
        self.upload(pdf())
        r = Report.objects.get()
        bad = Report.objects.create(workspace=self.ws)
        TotalCountReport.objects.create(report=bad, word="falso", quantity=900)
        details = dict(TotalCountReport.objects.filter(report=r).values_list("word", "quantity"))
        average = sum(details.values()) / len(details)
        url = reverse("totalcount")
        page = self.client.get(url)
        self.assertEqual(page.context["excluded_count"], 1)
        self.assertEqual(page.context["average"], round(average, 2))
        words = self.client.get(url, {"ajax": 1, "global_avg": 99999}).json()["words"]
        self.assertEqual({i["word"]: i["quantity"] for i in words}, details)
        self.assertEqual(words[0]["weight"], round(words[0]["quantity"] / average, 2))
        metrics = self.client.get(url, {"ajax": 1, "action": "complexity"}).json()["reports"]
        self.assertEqual(metrics, page.context["complexity_metrics"])
        self.assertEqual(metrics[0]["readability_index"], round(1-r.inflesz_score, 3))
        self.assertEqual(self.client.get(reverse("panel")).context["avg_inflesz_display"], f"{1-r.inflesz_score:.3f}")
        sheet = openpyxl.load_workbook(io.BytesIO(self.client.get(reverse("export_excel")).content)).active
        self.assertEqual(sheet["C2"].value, words[0]["weight"])
        self.assertEqual(sheet.parent["Índice de complejidad"]["N2"].value, metrics[0]["readability_index"])
        self.assertEqual(sheet.parent["Cobertura"]["B2"].value, 1)
        self.assertEqual(calcular_metricas_complejidad("123 ...")["total_words"], 0)

    def test_pending_spawn_and_reviews(self):
        self.upload(pdf())
        r = Report.objects.get()
        original = dict(TotalCount.objects.values_list("word", "quantity"))
        Report.objects.update(total_words=0)
        opts = {"workspace_id": self.ws.pk, "only_pending": True}
        call_command("reprocess_reports", **opts, dry_run=True)
        self.assertEqual(Report.objects.get().total_words, 0)
        call_command("reprocess_reports", **opts, apply=True, workers=2)
        self.assertEqual(Report.objects.get().total_words, r.total_words)
        self.assertEqual(dict(TotalCount.objects.values_list("word", "quantity")), original)
        ConcealmentReview.objects.create(report=r, word="ingresos", total_found=1, total_valid=1, total_discarded=0)
        with self.assertRaises(ValueError):
            save_analysis(r, analyze(TEXT))

    def test_missing_file(self):
        r = Report.objects.create(workspace=self.ws, extracted_text=TEXT)
        with self.assertRaises(CommandError):
            call_command("reprocess_reports", workspace_id=self.ws.pk, only_pending=True, apply=True)
        r.refresh_from_db()
        self.assertIsNone(r.total_words)

    def test_reconcile(self):
        self.upload(pdf())
        TotalCount.objects.update(quantity=9999)
        call_command("reconcile_counts", workspace_id=self.ws.pk)
        self.assertTrue(TotalCount.objects.filter(quantity=9999).exists())
        call_command("reconcile_counts", workspace_id=self.ws.pk, apply=True)
        self.assertEqual(dict(TotalCount.objects.values_list("word", "quantity")),
                         dict(TotalCountReport.objects.values_list("word", "quantity")))

    def test_package_rollback_and_retry(self):
        import hashlib
        import json
        from Counter.management.commands.integrate_report_results import FIELDS, digest, fingerprint, norm
        report = Report.objects.create(workspace=self.ws, company=self.company, year=2025,
                                       file=SimpleUploadedFile("pending.pdf", pdf()))
        text, metrics, counts = analyze(TEXT)
        values = {k: metrics.get(k, 0) for k in FIELDS}
        values["inflesz_score"] = metrics["inverted_inflesz"]
        values["technical_words_count"] = 99
        words = sorted(counts.items())
        target = dict(id=report.pk, context_key=digest([norm(self.company.ruc), report.year]),
                      workspace_key=digest(norm(self.ws.name)),
                      pdf_sha256=hashlib.sha256(Path(report.file.path).read_bytes()).hexdigest(),
                      result_hash=fingerprint("", dict.fromkeys(FIELDS), []))
        source = dict(target, id=101, workspace_id=100, metrics=values, words=words, extracted_text=text,
                      result_hash=fingerprint(text, values, words))
        package = dict(format_version=1, target_report_count=1, rows=[dict(source=source, target=target)])
        path = Path(report.file.path).with_suffix(".json")
        path.write_text(json.dumps(package), encoding="utf8")
        opts = dict(package=path, workspace_id=self.ws.pk, expected=1,
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        cmd = "integrate_report_results"
        call_command(cmd, **opts)
        self.assertFalse(TotalCountReport.objects.exists())
        with patch("Counter.management.commands.integrate_report_results.sincronizar_palabras_total_count",
                   side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                call_command(cmd, **opts, apply=True)
        self.assertFalse(TotalCountReport.objects.exists())
        self.assertIsNone(Report.objects.get().total_words)
        call_command(cmd, **opts, apply=True)
        call_command(cmd, **opts, apply=True)
        self.assertEqual(Report.objects.get().technical_words_count, 0)
        self.assertEqual(dict(TotalCount.objects.values_list("word", "quantity")), counts)

    def test_expert_filter_and_technical_terms(self):
        from .models import ExpertWord
        from User.models import Expert
        user = User.objects.create_user("analyst")
        expert = Expert.objects.create(user=user)
        terms = ExpertWord.objects.create(workspace=self.ws, expert=expert, name="Lista",
                                          words=[" INGRESOS ", "ingrésos"])
        self.upload(pdf())
        self.assertEqual(Report.objects.get().technical_words_count, 1)
        query = {"selected_list": f"id:{terms.pk}"}
        page = self.client.get(reverse("totalcount"), query)
        self.assertEqual(page.context["total_words_count"], 1)
        data = self.client.get(reverse("totalcount"), dict(query, ajax=1)).json()
        self.assertEqual(data["words"], [{"word": "ingresos", "quantity": 5, "weight": 1.0}])

    def test_invalid_selection_and_same_pdf(self):
        data = pdf()
        self.upload(data)
        self.upload(data)
        self.assertEqual(Report.objects.count(), 1)
        self.assertEqual(TotalCount.objects.get(word="ingresos").quantity, 5)
        Report.objects.update(extracted_text="residuo" + chr(1))
        call_command("reprocess_reports", only_invalid=True, apply=True, workspace_id=self.ws.pk)
        self.assertNotIn(chr(1), Report.objects.get().extracted_text)

    def test_archive_same_content_and_period(self):
        from .report_metrics import eligible
        data = pdf()
        self.upload(data)
        first = Report.objects.get()
        second = Report.objects.create(workspace=self.ws, company=self.company, year=2025,
                                       file=SimpleUploadedFile("otra.pdf", data))
        save_analysis(second, analyze(TEXT))
        self.upload(data, year=2024)
        reports = Report.objects.all()
        opts = dict(workspace_id=self.ws.pk, preferred=str(first.pk), expected=1)
        call_command("archive_copies", **opts)
        self.assertEqual(eligible(reports).count(), 3)
        call_command("archive_copies", apply=True, **opts)
        second.refresh_from_db()
        self.assertEqual(second.duplicate_of_id, first.pk)
        self.assertTrue(Path(second.file.path).exists())
        self.assertEqual(eligible(reports).count(), 2)
        self.assertEqual(self.client.get(reverse("totalcount")).context["copies"], 1)
        wb = openpyxl.load_workbook(io.BytesIO(self.client.get(reverse("export_excel")).content))
        self.assertEqual(wb["Cobertura"]["B1"].value, 2)
        self.assertEqual(wb["Cobertura"]["B7"].value, 1)
        self.assertEqual(wb["Índice de complejidad"].max_row, 3)
        from .main import process_upload
        new = Report(workspace=self.ws, company=self.company, year=2025)
        self.assertFalse(process_upload(SimpleUploadedFile("nombre.pdf", data), new)["success"])
        self.assertEqual(reports.count(), 3)

    def test_archive_failed_ocr(self):
        from .report_metrics import eligible
        data = pdf()
        self.upload(data)
        first = Report.objects.get()
        Report.objects.create(workspace=self.ws, company=self.company, year=2025,
                              file=SimpleUploadedFile("otra.pdf", data))
        call_command("archive_copies", workspace_id=self.ws.pk, review=str(first.pk), apply=True)
        self.assertFalse(eligible(Report.objects.all()).exists())
        self.assertTrue(Report.objects.get(pk=first.pk).needs_review)
