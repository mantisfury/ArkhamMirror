from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

from arkham_shard_ocr import tesseract
from arkham_shard_ocr.shard import OCRShard


@pytest.mark.skipif(tesseract.executable() is None, reason="System Tesseract is required")
@pytest.mark.asyncio
async def test_offline_default_reads_printed_text(tmp_path, monkeypatch):
    from arkham_shard_ocr import shard as shard_module

    monkeypatch.setattr(shard_module, "find_spec", lambda _: None)
    image = Image.new("L", (680, 90), color=255)
    draw = ImageDraw.Draw(image)
    draw.text((12, 12), "ARKHAM LOCAL CASE", font=ImageFont.load_default(size=48), fill=0)
    path = tmp_path / "local.png"
    image.save(path)
    shard = OCRShard()
    shard._frame = SimpleNamespace(get_service=lambda _: None)
    for selection in (None, "paddle"):
        result = await shard.ocr_page(str(path), engine=selection, use_cache=False)
        assert result["engine"] == "tesseract"
        assert result["text"].strip() == "ARKHAM LOCAL CASE"
        assert len(result["lines"][0]["box"]) == 4
        assert 0 < result["confidence"] <= 1


@pytest.mark.skipif(tesseract.executable() is None, reason="System Tesseract is required")
def test_language_and_pixel_budgets_reject_unsupported_input(tmp_path, monkeypatch):
    image = tmp_path / "fixture.png"
    Image.new("L", (8, 8)).save(image)
    with pytest.raises(ValueError, match="language"):
        tesseract.recognize(image, "unavailable language")
    monkeypatch.setattr(tesseract, "MAX_PIXELS", 63)
    with pytest.raises(ValueError, match="megapixel"):
        tesseract.recognize(image)
