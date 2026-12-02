"""Offline OCR using the system Tesseract executable and installed language data."""

import csv
import io
import os
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

MAX_PIXELS = 16_000_000
MAX_TSV_BYTES = 8 * 1024 * 1024
LANGUAGE_CODES = {
    "en": "eng", "fr": "fra", "de": "deu", "es": "spa", "it": "ita",
    "pt": "por", "nl": "nld", "ru": "rus", "ch": "chi_sim", "ja": "jpn",
    "ko": "kor", "ar": "ara",
}


def executable():
    paths = (Path("/usr/bin/tesseract"), Path("/usr/local/bin/tesseract"), Path("/opt/homebrew/bin/tesseract"))
    if os.name == "nt":
        paths = (Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR/tesseract.exe",)
    return next((p for p in paths if p.is_file() and os.access(p, os.X_OK)), None)


def recognize(image_source, language="en", *, detection_only=False):
    from arkham_frame.file_worker import required, process_file
    if required():
        from arkham_frame.file_results import OCRPage
        data = process_file("ocr-page", image_source, language=language, det_only=detection_only)
        return OCRPage.model_validate(data).model_dump()

    binary = executable()
    if binary is None:
        raise RuntimeError("Install Tesseract OCR and the required local language data")
    lang = LANGUAGE_CODES.get(language, language)
    if lang not in ("chi_sim", "chi_tra") and not re.fullmatch(r"[a-z]{3}", lang):
        raise ValueError("Unsupported OCR language code")

    # Re-encode one bounded raster. Tesseract never receives a client-selected path or file format.
    with tempfile.TemporaryFile() as raster, tempfile.TemporaryFile() as tsv:
        with Image.open(image_source, formats=("PNG", "JPEG", "TIFF", "BMP", "WEBP", "GIF", "PPM")) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ValueError("OCR page exceeds the 16-megapixel limit")
            source.convert("L").save(raster, format="PPM")
        raster.seek(0)
        try:
            process = subprocess.run(
                [str(binary), "stdin", "stdout", "-l", lang, "--psm", "6", "tsv"],
                stdin=raster, stdout=tsv, stderr=subprocess.DEVNULL, timeout=30,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"}, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("OCR page exceeded the 30-second processing limit") from exc
        if process.returncode:
            raise ValueError("Tesseract could not process the page with the installed language data")
        tsv.seek(0)
        data = tsv.read(MAX_TSV_BYTES + 1)
    if len(data) > MAX_TSV_BYTES:
        raise ValueError("OCR text exceeds the per-page output limit")

    groups = {}
    for row in csv.DictReader(io.StringIO(data.decode("utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] != "5" or not row["text"]:
            continue
        key = row["block_num"], row["par_num"], row["line_num"]
        groups.setdefault(key, []).append(row)

    lines = []
    for words in groups.values():
        left = min(int(w["left"]) for w in words)
        top = min(int(w["top"]) for w in words)
        right = max(int(w["left"]) + int(w["width"]) for w in words)
        bottom = max(int(w["top"]) + int(w["height"]) for w in words)
        lines.append({
            "text": "" if detection_only else " ".join(w["text"] for w in words),
            "box": [[left, top], [right, top], [right, bottom], [left, bottom]],
            "confidence": round(sum(float(w["conf"]) for w in words) / (100 * len(words)), 3),
        })
    text = "\n".join(line["text"] for line in lines) if not detection_only else ""
    confidence = sum(line["confidence"] for line in lines) / len(lines) if lines else 0
    return {
        "engine": "tesseract", "text": text, "lines": lines, "line_count": len(lines),
        "confidence": round(confidence, 3), "char_count": len(text), "lang": language,
        "det_only": detection_only, "success": True,
    }
