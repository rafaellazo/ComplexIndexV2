from pathlib import Path
from unittest.mock import patch

import fitz
from django.test import SimpleTestCase
from PIL import Image, ImageDraw

from .ocr_rescue import isolated_noise, language_config, recover_page
from .utils import extraer_texto_pdf_inteligente


class RescueTests(SimpleTestCase):
    def test_path_and_marks(self):
        import os
        config = language_config(Path.cwd() / "Counter" / "tessdata")
        if os.name == "nt":
            self.assertNotIn('"', config)
            self.assertIn('tessdata', config)
        im = Image.new('L', (1500,1800), 255)
        draw = ImageDraw.Draw(im)
        draw.point((555,555), 0)
        self.assertTrue(isolated_noise(im))
        draw.rectangle((160, 100, 171, 120), fill=130)
        self.assertFalse(isolated_noise(im))

    def test_short_page(self):
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((50,100),"Informe anual financiero")
            with patch('Counter.ocr_rescue.pytesseract.image_to_osd',return_value={}), patch(
                'Counter.ocr_rescue.read_words',return_value=('Informe anual financiero',[92]*3)):
                self.assertEqual(recover_page(page,None),'Informe anual financiero')
            with patch('Counter.ocr_rescue.pytesseract.image_to_osd',return_value={}), patch(
                'Counter.ocr_rescue.read_words',return_value=('Informe anual financiero',[32]*3)):
                self.assertIsNone(recover_page(page,None))

    def test_dark_and_faint_scans(self):
        import io
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_textbox(fitz.Rect(35,80,550,760),
                'La empresa presenta los resultados financieros del ejercicio con ventas y nuevos proyectos. '*6,
                fontsize=15)
            pix=page.get_pixmap(dpi=155,colorspace=fitz.csGRAY)
            for dark in (False,True):
                im=Image.frombytes('L',(pix.width,pix.height),pix.samples).point(
                    lambda a:(255-a)*.4+10 if dark else a*.15+200)
                b=io.BytesIO()
                im.save(b,'PNG')
                page=doc.new_page()
                page.insert_image(page.rect,stream=b.getvalue())
                self.assertIn('empresa', (recover_page(page,str(Path.cwd()/'Counter'/'tessdata')) or '').lower())
