import csv
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from arkham_shard_export.shard import ExportShard


@pytest.mark.asyncio
async def test_case_text_roundtrips_as_text_in_csv_and_xlsx(tmp_path):
    job = SimpleNamespace(target=SimpleNamespace(value="documents"))
    data = [{"=field": "  =1+1", "quantity": -17, "title": "Alice, Bob"}]
    exporter = ExportShard()
    csv_path = tmp_path / "case.csv"
    await exporter._generate_csv(csv_path, data, job)
    with csv_path.open(encoding="utf-8", newline="") as stream:
        assert list(csv.DictReader(stream)) == [
            {"'=field": "'  =1+1", "quantity": "-17", "title": "Alice, Bob"}
        ]
    book_path = tmp_path / "case.xlsx"
    await exporter._generate_xlsx(book_path, data, job)
    wb = load_workbook(book_path)
    try:
        header, row = list(wb.active)
        assert [(cell.data_type, cell.value) for cell in header] == [
            ("s", "=field"), ("s", "quantity"), ("s", "title")
        ]
        assert [(cell.data_type, cell.value) for cell in row] == [
            ("s", "  =1+1"), ("n", -17), ("s", "Alice, Bob")
        ]
    finally:
        wb.close()


@pytest.mark.asyncio
async def test_pdf_treats_case_markup_as_literal_text(tmp_path):
    from pypdf import PdfReader
    from arkham_shard_export.models import ExportTarget
    job = SimpleNamespace(target=ExportTarget.DOCUMENTS, id="fixture")
    path = tmp_path / "case.pdf"
    exporter = ExportShard()
    await exporter._generate_pdf(str(path), [{"filename": "Team <Delta> & notes"}], job)
    text = "".join(page.extract_text() for page in PdfReader(path).pages)
    assert "Team <Delta> & notes" in text
