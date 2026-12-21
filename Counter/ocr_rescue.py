"""Último intento local para páginas que el extractor normal rechaza."""
import re
import os
import shlex
from collections import Counter
import numpy as np
import fitz
from PIL import Image, ImageOps, ImageFilter
import pytesseract


def language_config(directory):
    if not directory:
        return ""
    if os.name == "nt":
        # pytesseract on Windows keeps quotes literal. Prefer a space-free relative path.
        try:
            directory = os.path.relpath(directory)
        except ValueError:
            return ""
        if any(c.isspace() for c in directory):
            return ""
        return "--tessdata-dir " + directory
    return "--tessdata-dir " + shlex.quote(str(directory))


def read_words(image, directory, mode):
    config = f'{language_config(directory)} --psm {mode}'
    data = pytesseract.image_to_data(image, lang="spa", config=config,
                                    output_type=pytesseract.Output.DICT, timeout=40)
    lines = {}
    confidence = []
    for idx, word in enumerate(data["text"]):
        word = word.strip()
        if not word:
            continue
        key = tuple(data[k][idx] for k in ("block_num", "par_num", "line_num"))
        lines.setdefault(key, []).append(word)
        if re.search(r"[^\W\d_]{3}", word):
            confidence.append(float(data["conf"][idx]))
    text = "\n".join(" ".join(words) for words in lines.values())
    return text, confidence


def reliable(text, confidence):
    words = re.findall(r"\b[^\W\d_]{3,}\b", text.lower())
    if len(words) < 8 or len(confidence) < 8 or len(set(words)) < 6:
        return False
    return (sum(v >= 75 for v in confidence) >= len(confidence)*.75
            and sum(confidence)/len(confidence) >= 78
            and Counter(words).most_common(1)[0][1] <= len(words)*.35)


def isolated_noise(image):
    """Reject any cluster large enough to be a glyph, even on sparse scans."""
    reduced = image.filter(ImageFilter.MedianFilter(3))
    pixels = np.asarray(reduced)
    h, w = pixels.shape
    # Permit a few isolated dirt marks only. Keep faint strokes for review.
    y, x = np.nonzero(pixels < 242)
    if not len(x):
        return True
    if len(x) > min(120, h*w*0.00004):
        return False
    return all(np.max(np.bincount(((y+dy)//24)*((w+48)//24)+(x+dx)//24)) <= 12
               for dy in (0,12) for dx in (0,12))


def local_contrast(image):
    """Suppress uneven illumination on camera scans."""
    small = image.resize((max(1, image.width//28), max(1, image.height//28)), Image.Resampling.BOX)
    light = small.filter(ImageFilter.MaxFilter(3)).resize(image.size, Image.Resampling.BILINEAR)
    diff = np.asarray(light, dtype=np.int16) - np.asarray(image, dtype=np.int16)
    return Image.fromarray(np.clip(255 - 5 * diff, 0, 255).astype(np.uint8))


def recover_page(page, directory):
    # None significa revisión. Solo devolver vacío ante ruido aislado.
    area = page.rect.get_area()
    if not area or area > 4000000:
        return None
    dpi = min(220, int(72*(8000000/area)**.5))
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    del pix
    total = img.width * img.height
    hist = img.histogram()
    if sum(hist[:200]) <= total*.0005 and not page.get_text().strip():
        if isolated_noise(img):
            return ""
    if sum(hist[:128]) > total*.6:
        img = ImageOps.invert(img)
    img = ImageOps.autocontrast(img, cutoff=(0.1, 0.1))
    try:
        osd = pytesseract.image_to_osd(img, output_type=pytesseract.Output.DICT, timeout=15)
        if osd.get("orientation_conf", 0) >= 8 and osd.get("rotate") in (90,180,270):
            img = img.rotate(-osd["rotate"], expand=True, fillcolor=255)
    except (RuntimeError, OSError, ValueError):
        pass
    alternatives = []
    for mode in (3, 6, 11):
        try:
            text, scores = read_words(local_contrast(img) if mode == 11 else img, directory, mode)
        except (RuntimeError, OSError, ValueError):
            continue
        if reliable(text, scores):
            return text
        # Short headings need agreement between two segmentations.
        words = re.findall(r"\b[^\W\d_]{3,}\b", text.casefold())
        if 3 <= len(words) < 8 and len(set(words)) >= 3 and len(scores) >= len(words) and min(scores) >= 85:
            normalized = " ".join(text.casefold().split())
            if normalized in alternatives:
                return text
            alternatives.append(normalized)
    return None
