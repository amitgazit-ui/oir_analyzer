"""Stage bounded ZIP/folder uploads for explicit, per-table import review."""
import io
import json
import re
import shutil
import uuid
import zipfile
from pathlib import PurePosixPath

MAX_BYTES = 256 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_FILES = 500


def safe_name(name):
    name = name.replace('\\', '/')
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or '\x00' in name or re.match(r'^[A-Za-z]:', name):
        raise ValueError('Upload contains an unsafe file path.')
    return path


def stage_bundle(service, uploads):
    token = uuid.uuid4().hex
    directory = service.config.instance_dir / 'upload_queue' / token
    directory.mkdir(parents=True)
    entries, skipped = [], []
    total = count = 0

    def add(name, content):
        nonlocal total, count
        path = safe_name(name)
        count += 1
        if count > MAX_FILES:
            raise ValueError('Choose at most 500 files per upload.')
        if any(part.startswith('.') or part == '__MACOSX' for part in path.parts):
            return
        if path.suffix.lower() not in {'.csv', '.tsv', '.xlsx'}:
            skipped.append(str(path))
            return
        if len(content) > MAX_FILE_BYTES:
            raise ValueError(f'{path.name}: each table must be under 32 MB.')
        total += len(content)
        if total > MAX_BYTES:
            raise ValueError('Expanded tables exceed the 256 MB upload limit.')
        key = str(len(entries))
        (directory / key).write_bytes(content)
        entries.append({'id': key, 'name': str(path)})

    try:
        for upload in uploads:
            path = safe_name(upload.filename or '')
            if path.suffix.lower() not in {'.zip', '.csv', '.tsv', '.xlsx'}:
                add(str(path), b'')
                continue
            content = upload.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError('Upload exceeds 256 MB.')
            if path.suffix.lower() == '.zip':
                try:
                    with zipfile.ZipFile(io.BytesIO(content)) as archive:
                        members = archive.infolist()
                        if len(members) > MAX_FILES or sum(m.file_size for m in members) > MAX_BYTES:
                            raise ValueError('ZIP exceeds 500 entries or 256 MB expanded size.')
                        for member in members:
                            safe_name(member.filename)
                            if member.is_dir():
                                continue
                            member_path = safe_name(member.filename)
                            if member_path.suffix.lower() not in {'.csv', '.tsv', '.xlsx'} or any(part.startswith('.') or part == '__MACOSX' for part in member_path.parts):
                                add(str(path.with_suffix('')) + '/' + member.filename, b'')
                                continue
                            if member.file_size > MAX_FILE_BYTES:
                                raise ValueError(f'{member.filename}: each archived file must be under 32 MB.')
                            add(str(path.with_suffix('')) + '/' + member.filename, archive.read(member))
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
                    raise ValueError('Cannot read ZIP. Use an unencrypted ZIP archive.') from exc
            else:
                add(str(path), content)
        if not entries:
            raise ValueError('No CSV, TSV or XLSX tables found. Choose exported trace tables or a ZIP containing them. Raw movies belong in the analysis page.')
        (directory / 'manifest.json').write_text(json.dumps(entries), encoding='utf-8')
        return {'token': token, 'entries': entries, 'skipped_count': len(skipped)}
    except Exception:
        shutil.rmtree(directory)
        raise


def staged_table(service, token, entry):
    if not re.fullmatch(r'[a-f0-9]{32}', token or '') or not re.fullmatch(r'\d{1,3}', entry or ''):
        raise ValueError('Invalid upload queue item. Upload the ZIP or folder again.')
    directory = service.config.instance_dir / 'upload_queue' / token
    if not (directory / 'manifest.json').exists():
        raise ValueError('Upload queue not found. Upload the ZIP or folder again.')
    entries = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    item = next((item for item in entries if item['id'] == entry), None)
    if item is None:
        raise ValueError('Table not found in upload queue.')
    return (directory / entry).read_bytes(), item['name']
