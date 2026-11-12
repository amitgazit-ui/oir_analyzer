"""Explicit CSV column mapping and local trace storage, independent of movies."""
from __future__ import annotations
import csv
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
import numpy as np


def spreadsheet_table(content, filename, sheet=None, header_row=1):
    """Extract stored cell values only; never execute workbook formulas/macros."""
    if not filename.lower().endswith('.xlsx'):
        return content, [], None
    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 128 * 1024 * 1024:
                raise ValueError('Workbook is too large. Export the trace sheet as CSV.')
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        raise ValueError('Cannot read this XLSX file. Save it as an unencrypted .xlsx workbook.') from exc
    try:
        sheets = workbook.sheetnames
        selected = sheet or sheets[0]
        if selected not in sheets:
            raise ValueError('Selected worksheet was not found.')
        header_row = int(header_row)
        if header_row < 1:
            raise ValueError('Header row must be at least 1.')
        rows = []
        for index, row in enumerate(workbook[selected].iter_rows(min_row=header_row, values_only=True)):
            if index > 200000 or len(row) > 1000:
                raise ValueError('Worksheet is too large. Export the trace table as CSV.')
            rows.append(list(row))
        while rows and not any(v is not None for v in rows[-1]):
            rows.pop()
        width = max((i+1 for row in rows for i, value in enumerate(row) if value is not None), default=0)
        stream = io.StringIO()
        writer = csv.writer(stream)
        for row in rows:
            writer.writerow(['' if v is None else v for v in row[:width]])
        return stream.getvalue().encode('utf-8'), sheets, selected
    finally:
        workbook.close()


def read_table(content):
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = content.decode('cp1252')
    try:
        dialect = csv.Sniffer().sniff(text[:16384], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    rows = [r for r in rows if any(v.strip() for v in r)]
    if len(rows) < 3:
        raise ValueError('The selected table needs a header and at least two data rows. For Excel, choose a trace sheet and its header row.')
    headers = [h.strip() or f'Column {i+1}' for i, h in enumerate(rows[0])]
    if len(set(headers)) != len(headers):
        raise ValueError('Column names must be unique. Rename duplicate headers first.')
    for i, row in enumerate(rows[1:], 2):
        if len(row) != len(headers):
            raise ValueError(f'CSV row {i} has {len(row)} cells; expected {len(headers)}.')
    return headers, rows[1:]


def preview(content, filename='', sheet=None, header_row=1):
    content, sheets, selected = spreadsheet_table(content, filename, sheet, header_row)
    try:
        headers, rows = read_table(content)
    except ValueError as exc:
        if not sheets:
            raise
        return {'sheets': sheets, 'sheet': selected, 'table_error': str(exc)}
    normalized = {h: re.sub(r'[^a-z0-9]', '', h.lower().replace('δ', 'd').replace('₀', '0')) for h in headers}
    time = next((h for h, n in normalized.items() if n in {'times', 'time', 'seconds', 'timesec'}), '')
    dff = [h for h, n in normalized.items() if 'dff' in n or 'deltafoverf' in n]
    corrected = [h for h, n in normalized.items() if 'corrected' in n]
    means = [h for h, n in normalized.items() if re.fullmatch(r'mean\d*', n)]
    roi = next((h for h, n in normalized.items() if n in {'roiid', 'roi', 'label'}), '')
    return {'sheets': sheets, 'sheet': selected, 'headers': headers, 'preview': rows[:5], 'row_count': len(rows),
            'suggested': {'time_column': time, 'value_columns': dff or corrected or means,
                          'kind': 'dff' if dff else 'corrected' if corrected else 'raw',
                          'roi_column': roi}}


def build_import(content, filename, options):
    original_content = content
    content, sheets, selected = spreadsheet_table(content, filename, options.get('sheet'), options.get('header_row', 1))
    if sheets:
        options = dict(options, sheet=selected)
    headers, rows = read_table(content)
    columns = list(dict.fromkeys(options.get('value_columns', [])))
    kind = options.get('kind')
    if kind not in {'dff', 'percent', 'corrected', 'raw'}:
        raise ValueError('Choose whether the values are fluorescence or ΔF/F.')
    if not columns or any(c not in headers for c in columns):
        raise ValueError('Select valid signal columns.')
    tc, rc, bc = [options.get(k) or '' for k in ('time_column', 'roi_column', 'background_column')]
    if any(c and c not in headers for c in [tc, rc, bc]):
        raise ValueError('A mapped column is missing from this CSV.')
    if any(c in columns for c in [tc, rc, bc] if c):
        raise ValueError('Time, ROI ID and background columns cannot also be signal columns.')
    if rc and len(columns) != 1:
        raise ValueError('For long-form CSVs, select one signal column and the ROI ID column.')
    if kind == 'raw' and not bc and not options.get('no_background'):
        raise ValueError('Select a background column or explicitly choose no background subtraction.')
    interval = None
    if not tc:
        try:
            interval = float(options.get('interval_s'))
        except (TypeError, ValueError):
            raise ValueError('CSV has no time column: enter the sampling interval in seconds.') from None
        if not np.isfinite(interval) or interval <= 0:
            raise ValueError('Sampling interval must be positive.')
    unit = options.get('time_unit', 'seconds')
    if unit not in {'seconds', 'milliseconds', 'minutes', 'frames'}:
        raise ValueError('Invalid time unit.')
    if tc and unit == 'frames':
        try:
            interval = float(options.get('interval_s'))
        except (TypeError, ValueError):
            raise ValueError('Frame times require a sampling interval in seconds.') from None
        if not np.isfinite(interval) or interval <= 0:
            raise ValueError('Sampling interval must be positive.')
    def number(row, column, line):
        try:
            value = float(row[headers.index(column)].strip())
            if not np.isfinite(value):
                raise ValueError()
            return value
        except ValueError:
            raise ValueError(f'Row {line}, column {column}: expected a finite number. For Excel formulas, recalculate and save the workbook in Excel first. Missing values are not replaced with zero.') from None
    grouped = {}
    for line, row in enumerate(rows, 2):
        label = row[headers.index(rc)].strip() if rc else ''
        if rc and not label:
            raise ValueError(f'Row {line}: missing ROI ID.')
        for column in columns:
            key = label if rc else column
            trace = grouped.setdefault(key, {'label': key, 'time_s': [], 'values': []})
            t = number(row, tc, line) if tc else len(trace['time_s']) * interval
            if tc:
                t *= {'seconds': 1, 'milliseconds': .001, 'minutes': 60, 'frames': interval}[unit]
            value = number(row, column, line)
            if kind == 'raw' and bc:
                value -= number(row, bc, line)
            if kind == 'percent':
                value /= 100
            trace['time_s'].append(t)
            trace['values'].append(value)
    reference = None
    for trace in grouped.values():
        t = np.asarray(trace['time_s'])
        if len(t) < 2 or np.any(np.diff(t) <= 0):
            raise ValueError(f"{trace['label']}: need at least two increasing timestamps. Each row must be a time point, not a different ROI measurement.")
        if reference is not None and not np.array_equal(t, reference):
            raise ValueError('ROIs in one CSV must share the same timestamps.')
        reference = t
    stim = options.get('stimulus_s')
    if stim not in (None, ''):
        stim = float(stim)
        if not np.isfinite(stim):
            raise ValueError('Stimulation time must be finite.')
    else:
        stim = None
    identifier = hashlib.sha256(original_content + json.dumps(options, sort_keys=True).encode()).hexdigest()[:24]
    return {'id': identifier, 'name': options.get('name') or Path(filename).stem,
            'source': Path(filename).name, 'format': 'XLSX' if sheets else 'CSV', 'kind': kind, 'options': options,
            'stimulus_s': stim, 'traces': list(grouped.values())}


def save_import(service, content, filename, options):
    result = build_import(content, filename, options)
    directory = service.config.instance_dir / 'csv_imports'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (result['id'] + '.json')
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, allow_nan=False), encoding='utf-8')
    temporary.replace(path)
    return result


def imported_catalog(service):
    if not hasattr(service, 'config'):
        return []
    result = []
    for path in sorted((service.config.instance_dir / 'csv_imports').glob('*.json')):
        data = json.loads(path.read_text(encoding='utf-8'))
        result.append({'id': 'csv:' + data['id'], 'name': data['name'] + ' [' + data.get('format', 'CSV') + ']', 'source': data['source'],
                       'notes': data.get('import_review', ''),
                       'rois': [{'id': f"csv:{data['id']}:{i}", 'label': t['label'], 'class_name': t.get('class_name', data['kind'])}
                                for i, t in enumerate(data['traces'])]})
    return result


def load_trace(service, rid):
    if not re.fullmatch(r'csv:[a-f0-9]{24}:\d+', rid):
        raise ValueError('Invalid imported trace ID.')
    _, identifier, index = rid.split(':')
    path = service.config.instance_dir / 'csv_imports' / (identifier + '.json')
    if not path.exists():
        raise ValueError('Imported CSV not found. Import the CSV again.')
    data = json.loads(path.read_text(encoding='utf-8'))
    try:
        trace = data['traces'][int(index)]
    except IndexError:
        raise ValueError('Imported ROI not found.') from None
    return data, trace
