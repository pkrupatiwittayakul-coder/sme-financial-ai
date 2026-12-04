"""Read tabular source data without guessing its business meaning."""
from dataclasses import dataclass
from pathlib import Path

import pandas as pd


@dataclass
class SourceTable:
    sheet_name: str | None
    columns: list[str]
    rows: list[dict]
    row_numbers: list[int]


def _source_table(name, frame):
    if frame.empty:
        return None
    columns = []
    indexes = []
    for index, value in enumerate(frame.iloc[0]):
        header = str(value).strip() if pd.notna(value) else ""
        if not header:
            if any(str(v).strip() for v in frame.iloc[1:, index].dropna()):
                raise ValueError(f"{name or 'CSV'} contains data under an empty column heading.")
            continue
        if header in columns:
            raise ValueError(f"{name or 'CSV'} contains the repeated heading {header!r}. Give each column a distinct name.")
        columns.append(header)
        indexes.append(index)
    rows, numbers = [], []
    for number, values in enumerate(frame.iloc[1:, indexes].itertuples(index=False, name=None)):
        row = {k: (None if pd.isna(v) or v == "" else v) for k, v in zip(columns, values)}
        if any(value is not None for value in row.values()):
            rows.append(row)
            numbers.append(number)
    return SourceTable(name, columns, rows, numbers) if rows else None


def parse_tables(file_path):
    ext = Path(file_path).suffix.lower()
    options = dict(header=None, dtype=str, keep_default_na=False)
    if ext in (".xlsx", ".xls"):
        try:
            frames = pd.read_excel(file_path, sheet_name=None, **options)
        except ImportError as exc:
            raise ValueError("This Excel format requires an additional reader. Save the workbook as .xlsx and upload it again.") from exc
    elif ext == ".csv":
        try:
            frame = pd.read_csv(file_path, encoding="utf-8-sig", skip_blank_lines=False, **options)
        except UnicodeDecodeError:
            frame = pd.read_csv(file_path, encoding="cp874", skip_blank_lines=False, **options)
        frames = {None: frame}
    else:
        raise ValueError(f"Unsupported file type {ext!r}. Upload an Excel workbook or CSV.")
    tables = [_source_table(name, frame) for name, frame in frames.items()]
    return [table for table in tables if table is not None]


def parse_file(file_path):
    """Compatibility interface for callers expecting exactly one table."""
    tables = parse_tables(file_path)
    if not tables:
        return [], [], 0
    if len(tables) != 1:
        raise ValueError("This workbook has multiple data sheets. Use parse_tables to read every sheet.")
    table = tables[0]
    return table.rows, table.columns, len(table.rows)


def get_sample_rows(rows, n=5):
    return rows[:n]
