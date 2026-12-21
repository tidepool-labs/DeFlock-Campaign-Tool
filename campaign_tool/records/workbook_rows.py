"""The bounded native XLSX row-block wire format (no parser dependencies)."""
import json
import re

BLOCK = "workbook_row_block"
MAX_ROWS = 100_002
MAX_BLOCK_ROWS = 128
MAX_BLOCK_TEXT = 128 * 1024
MAX_PART = 16 * 1024 * 1024  # above this, only worksheet XML is eligible
MAX_SHEET_PART = 80 * 1024 * 1024
MAX_PACKAGE = 96 * 1024 * 1024
MAX_SHEETS = 1024
MAX_UNITS_BYTES = 64 * 1024**2
MAX_RECEIPT_BYTES = MAX_UNITS_BYTES
LEGACY_RECEIPT_BYTES = 16 * 1024**2
MAX_UNITS = 10_000
PACKAGE_BOUND = "workbook_package_bound"
ROW_BOUND = "workbook_row_bound"
OUTPUT_BOUND = "workbook_output_bound"
ROW_MISMATCH = "workbook_row_block_mismatch"


def part_limit(name, ordinary=MAX_PART):
    return MAX_SHEET_PART if re.fullmatch(r"xl/worksheets/[^/]+\.xml", name) else ordinary


def encode_row(cells):
    # Column, original openpyxl type, original JSON value. The row comes from the range.
    return json.dumps([[c.column, c.data_type, c.value] for c in cells],
                      ensure_ascii=True, default=str, separators=(",", ":"))


def _column(number):
    letters = ""
    while number:
        number, digit = divmod(number - 1, 26)
        letters = chr(65 + digit) + letters
    return letters


def block_lines(locator, text):
    """Yield exact source rows, without treating text inside cells as row separators."""
    if (set(locator) != {"sheet", "row_start", "row_end"} or not isinstance(locator["sheet"], str)
            or not locator["sheet"] or type(text) is not str or len(text) > MAX_BLOCK_TEXT):
        raise ValueError(ROW_MISMATCH)
    start, end = locator["row_start"], locator["row_end"]
    lines = text.split("\n")
    if (type(start) is not int or type(end) is not int or not 1 <= start <= end <= MAX_ROWS
            or not 1 <= end - start + 1 == len(lines) <= MAX_BLOCK_ROWS):
        raise ValueError(ROW_MISMATCH)
    return enumerate(lines, start)


def cells_at(row, line):
    """Decode one row; restore the legacy cell shape for semantic readers."""
    try:
        values = json.loads(line)
    except (ValueError, RecursionError):
        raise ValueError(ROW_MISMATCH) from None
    if type(values) is not list:
        raise ValueError(ROW_MISMATCH)
    cells = []
    previous = 0
    for cell in values:
        if (type(cell) is not list or len(cell) != 3 or type(cell[0]) is not int
                or not previous < cell[0] <= 16384 or type(cell[1]) is not str
                or type(cell[2]) not in (str, int, bool, float)):
            raise ValueError(ROW_MISMATCH)
        previous = cell[0]
        cells.append({"cell": f"{_column(previous)}{row}", "type": cell[1], "value": cell[2]})
    return cells


def row_views(unit):
    """Semantic row views keep the source block's binding and exact row locators."""
    loc = unit["locator"]
    for number, line in block_lines(loc, unit["text"]):
        cells = cells_at(number, line)
        yield dict(unit, kind="workbook_row", locator={"sheet": loc["sheet"], "row": number},
                   data={"cells": cells}, text=json.dumps(cells, ensure_ascii=True, sort_keys=True))
