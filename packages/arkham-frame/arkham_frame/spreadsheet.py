"""CSV writers for exporting case text to spreadsheet applications."""
import csv
import unicodedata


def csv_text(value):
    if isinstance(value, str):
        # Spreadsheet importers can disregard leading whitespace or a byte-order mark.
        normalized = unicodedata.normalize("NFKC", value)
        leading = next((c for c in normalized if not c.isspace() and c != "\ufeff"), "")
        if leading in ("=", "+", "-", "@"):
            return "'" + value
    return value


class SpreadsheetWriter:
    def __init__(self, output):
        self.writer = csv.writer(output)

    def writerow(self, row):
        return self.writer.writerow(csv_text(value) for value in row)

    def writerows(self, rows):
        for row in rows:
            self.writerow(row)


class SpreadsheetDictWriter(csv.DictWriter):
    """Apply text escaping after DictWriter has selected and ordered each row."""
    def __init__(self, output, fieldnames, *, extrasaction="raise"):
        super().__init__(output, fieldnames, extrasaction=extrasaction)
        self.writer = SpreadsheetWriter(output)
