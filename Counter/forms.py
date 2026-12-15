from django.utils.translation import gettext_lazy as _
import zipfile
from datetime import date
from django import forms
from .models import Report, Company, ExpertWord


YEAR_CHOICES = [
    ("", _("Detección automática desde el documento")),
] + [(str(y), str(y)) for y in range(date.today().year, 2015, -1)]


class IndividualReportUploadForm(forms.ModelForm):
    company = forms.ModelChoiceField(
        queryset=Company.objects.all().order_by("name"),
        required=False,
        empty_label=_("Detección automática desde el documento"),
        label="Empresa",
        widget=forms.Select(
            attrs={
                "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2.5 text-sm text-gray-800 bg-white shadow-xs focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition", "data-custom-select": "true"
            }
        )
    )

    year = forms.TypedChoiceField(
        choices=YEAR_CHOICES,
        coerce=int,
        empty_value=None,
        required=False,
        label="Año del Reporte",
        widget=forms.Select(
            attrs={
                "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2.5 text-sm text-gray-800 bg-white shadow-xs focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition", "data-custom-select": "true"
            }
        )
    )

    overwrite = forms.BooleanField(
        required=False,
        label="Sobrescribir si ya existe",
        help_text="Reemplaza el reporte y recalcula las palabras si ya existe para la misma empresa y año.",
        widget=forms.CheckboxInput(
            attrs={"class": "rounded text-blue-600 focus:ring-blue-500 h-4 w-4 border-gray-300"}
        )
    )

    class Meta:
        model = Report
        fields = ["company", "year", "name", "file"]
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "placeholder": "Nombre descriptivo del reporte (opcional)",
                    "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2.5 text-sm text-gray-800 bg-white shadow-xs focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition"
                }
            ),
            "file": forms.ClearableFileInput(
                attrs={
                    "accept": ".pdf",
                    "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2 text-sm text-gray-700 bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition"
                }
            ),
        }

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.fields["company"].required = False
        self.fields["year"].required = False
        self.fields["name"].required = False
        self.fields["file"].required = True
        # Denegar por defecto: sin espacio no se ofrece ninguna empresa.
        self.fields["company"].queryset = Company.objects.filter(
            workspace=workspace
        ).order_by("name")

    def clean_file(self):
        file = self.cleaned_data.get("file")
        if not file:
            raise forms.ValidationError("Debes seleccionar un archivo PDF.")

        # 1. Validar extensión
        if not file.name.lower().endswith(".pdf"):
            raise forms.ValidationError("El archivo debe tener formato PDF (.pdf).")

        # 2. Validar tamaño máximo (máx. 100 MB)
        max_size = 100 * 1024 * 1024
        if file.size > max_size:
            size_mb = file.size / (1024 * 1024)
            raise forms.ValidationError(f"El archivo excede el tamaño máximo permitido de 100 MB (tamaño actual: {size_mb:.1f} MB).")

        # 3. Validar cabecera binaria mágica de PDF (%PDF-)
        try:
            header = file.read(5)
            file.seek(0)
            if not header.startswith(b"%PDF-"):
                raise forms.ValidationError("El archivo no es un documento PDF válido o está dañado.")
        except Exception:
            raise forms.ValidationError("No se pudo verificar la integridad del archivo.")

        return file

    def clean(self):
        cleaned_data = super().clean()
        company = cleaned_data.get("company")
        year = cleaned_data.get("year")
        overwrite = cleaned_data.get("overwrite")

        if company and year:
            query = Report.objects.filter(company=company, year=year, duplicate_of__isnull=True)
            if self.workspace:
                query = query.filter(workspace=self.workspace)
            if overwrite and query.count() > 1:
                raise forms.ValidationError("Hay varios reportes para esta empresa y año. Revise antes de sustituir.")
            existing = query.first()
            if existing and not overwrite:
                empresa_nombre = company.name.strip()
                raise forms.ValidationError(
                    f"Ya existe un reporte registrado para '{empresa_nombre}' en el año {year} "
                    f"(ID #{existing.id} - '{existing.name}'). "
                    f"Marca la casilla 'Sobrescribir si ya existe' si deseas reemplazarlo."
                )

        return cleaned_data


class ZipUploadForm(forms.Form):
    zip_file = forms.FileField(
        label="Archivo ZIP",
        widget=forms.ClearableFileInput(
            attrs={
                "accept": ".zip",
                "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2 text-sm text-gray-700 bg-white focus:outline-none focus:ring-2 focus:ring-green-500 focus:border-green-500 transition"
            }
        ),
    )
    company = forms.ModelChoiceField(
        queryset=Company.objects.all().order_by("name"),
        required=False,
        label="Asignar una sola empresa a todo el lote (Opcional)",
        empty_label=_("Detección automática desde el documento"),
        widget=forms.Select(
            attrs={
                "class": "w-full border border-gray-300 rounded-xl px-3.5 py-2.5 text-sm text-gray-800 bg-white shadow-xs focus:ring-2 focus:ring-green-500 focus:border-green-500 transition", "data-custom-select": "true"
            }
        ),
    )
    overwrite = forms.BooleanField(
        required=False,
        label="Sobrescribir reportes existentes",
        help_text="Reemplaza los reportes que coincidan en nombre o empresa/año.",
        widget=forms.CheckboxInput(
            attrs={"class": "rounded text-green-600 focus:ring-green-500 h-4 w-4 border-gray-300"}
        )
    )

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        # Denegar por defecto: sin espacio no se ofrece ninguna empresa.
        self.fields["company"].queryset = Company.objects.filter(
            workspace=workspace
        ).order_by("name")

    def clean_zip_file(self):
        zip_file = self.cleaned_data.get("zip_file")
        if not zip_file:
            raise forms.ValidationError("Debes seleccionar un archivo ZIP.")

        if not zip_file.name.lower().endswith(".zip"):
            raise forms.ValidationError("El archivo debe tener extensión .zip.")

        # Límite máx. 300 MB
        max_size = 300 * 1024 * 1024
        if zip_file.size > max_size:
            size_mb = zip_file.size / (1024 * 1024)
            raise forms.ValidationError(f"El archivo ZIP excede los 300 MB permitidos (tamaño actual: {size_mb:.1f} MB).")

        # Validar si es un zip íntegro
        if not zipfile.is_zipfile(zip_file):
            raise forms.ValidationError("El archivo subido no es un comprimido ZIP válido o está corrupto.")

        return zip_file


class CompanyForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ["ruc", "name", "province"]
        widgets = {
            "ruc": forms.TextInput(attrs={"class": "border rounded px-2 py-1"}),
            "name": forms.TextInput(attrs={"class": "border rounded px-2 py-1"}),
            "province": forms.Select(attrs={"class": "border rounded px-2 py-1", "data-custom-select": "true"}),
        }


class ReportModelChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        company_name = obj.company.name.strip() if obj.company and obj.company.name else ""
        if company_name:
            if obj.name and obj.name != str(obj.year) and obj.name.lower() != "reporte":
                return f"{company_name} - {obj.name}"
            return company_name
        return obj.name or f"Reporte {obj.id}"


class ComparativeAnalysisForm(forms.Form):
    SELECT_CLASSES = "eli-input"

    year = forms.ChoiceField(
        label="Año",
        required=False,
        choices=[],
        widget=forms.Select(
            attrs={
                "class": "eli-input",
                "data-custom-select": "true"
            }
        )
    )

    report = ReportModelChoiceField(
        queryset=Report.objects.none(),
        label="Reporte",
        empty_label=_("Seleccione un reporte"),
        widget=forms.Select(
            attrs={
                "class": "eli-input",
                "data-custom-select": "true"
            }
        )
    )

    expert_list = forms.ModelChoiceField(
        queryset=ExpertWord.objects.all(),
        label="Lista de experto",
        empty_label=_("Seleccione una lista"),
        widget=forms.Select(
            attrs={
                "class": "eli-input",
                "data-custom-select": "true"
            }
        )
    )

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        from django.db.models import Q

        # Denegar por defecto: sin espacio activo, año/lista/reportes vacíos.
        reports_qs = Report.objects.filter(workspace=workspace, duplicate_of__isnull=True)
        self.fields["expert_list"].queryset = ExpertWord.objects.filter(
            workspace=workspace
        )

        years = (
            reports_qs
            .values_list("year", flat=True)
            .distinct()
            .order_by("-year")
        )

        self.fields["year"].choices = [
            ("", _("Seleccione un año"))
        ] + [
            (year, year)
            for year in years
            if year
        ]

        if self.data.get("year"):
            self.fields["report"].queryset = reports_qs.filter(
                year=self.data.get("year")
            ).select_related("company").order_by("company__name", "name")
