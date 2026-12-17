"""Files an owner attaches to a question: checked and saved here, then turned into what Claude can read."""

import base64
import csv
import io
import uuid
from pathlib import Path

from django.conf import settings
from openpyxl import load_workbook
from PIL import Image, ImageOps

from .assistant_excel import _safe

MAX_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 60_000   # a spreadsheet or CSV beyond this is cut, and Claude is told so
MAX_IMAGE_SIDE = 1568     # larger pictures are only shrunk on arrival anyway
IMAGES = {'.jpg', '.jpeg', '.png', '.webp'}
ALLOWED = IMAGES | {'.pdf', '.csv', '.xlsx', '.xlsm'}


def save_upload(upload):
    """Checks the file and saves it under MEDIA_ROOT. Returns the relative path; ValueError says what is wrong."""
    suffix = Path(upload.name).suffix.lower()
    if suffix not in ALLOWED:
        raise ValueError('Attach an Excel (.xlsx), CSV, PDF or photo (jpg, png, webp) file.')
    if upload.size > MAX_BYTES:
        raise ValueError('That file is over 10 MB.')
    data = upload.read()
    try:
        if suffix in IMAGES:   # re-encoded: a smaller, upright JPEG, and proof that it really is a picture
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert('RGB')
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buffer = io.BytesIO()
            image.save(buffer, 'JPEG', quality=85)
            data, suffix = buffer.getvalue(), '.jpg'
        elif suffix == '.pdf' and not data.startswith(b'%PDF'):
            raise ValueError
        elif suffix in ('.xlsx', '.xlsm'):
            _sheet_text(io.BytesIO(data))
    except Exception:
        raise ValueError('That file could not be read. Is it damaged, or password protected?') from None
    name = _safe(Path(upload.name).stem, r'[^\w .()-]', 60, 'file') + suffix
    relative = f'assistant/{uuid.uuid4().hex}/{name}'
    target = Path(settings.MEDIA_ROOT) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return relative


def _sheet_text(source):
    book = load_workbook(source, read_only=True, data_only=True)
    lines, size = [], 0
    try:
        for sheet in book:
            lines.append(f'--- Sheet: {sheet.title} ---')
            for row in sheet.iter_rows(values_only=True):
                if any(value is not None for value in row):
                    lines.append(' | '.join('' if value is None else str(value) for value in row))
                    size += len(lines[-1])
                    if size > MAX_TEXT_CHARS:
                        return '\n'.join(lines)
    finally:
        book.close()
    return '\n'.join(lines)


def attachment_blocks(path):
    """The message content for a saved file, or [] if it is no longer on disk."""
    target = Path(settings.MEDIA_ROOT) / path
    if not target.is_file():
        return []
    suffix, name = target.suffix.lower(), target.name
    if suffix == '.pdf' or suffix == '.jpg':
        source = {'type': 'base64', 'data': base64.standard_b64encode(target.read_bytes()).decode(),
                  'media_type': 'application/pdf' if suffix == '.pdf' else 'image/jpeg'}
        return [{'type': 'text', 'text': f'Attached file: {name}'},
                {'type': 'document' if suffix == '.pdf' else 'image', 'source': source}]
    if suffix == '.csv':
        raw = target.read_bytes()
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('latin-1')   # what older Excel writes
        text = '\n'.join(' | '.join(row) for row in csv.reader(io.StringIO(text, newline='')))
    else:
        text = _sheet_text(target)
    cut = '\n(The file is longer than this; the rest was left out.)' if len(text) > MAX_TEXT_CHARS else ''
    return [{'type': 'text', 'text': f'Attached file: {name}\n{text[:MAX_TEXT_CHARS]}{cut}'}]
