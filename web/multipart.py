"""multipart/form-data 的最小解析，只服务于来件 WAV 上传。"""
from __future__ import annotations

from dataclasses import dataclass

MAX_UPLOAD_BYTES = 16 * 1024 * 1024


class MultipartError(ValueError):
    pass


@dataclass(frozen=True)
class UploadPart:
    filename: str
    content_type: str
    data: bytes


def _boundary(header_value: str) -> bytes:
    if not header_value:
        raise MultipartError('请使用 multipart 表单上传 WAV')
    media_type, _, raw_params = header_value.partition(';')
    if media_type.strip().lower() != 'multipart/form-data':
        raise MultipartError('请使用 multipart 表单上传 WAV')
    boundary = ''
    for param in raw_params.split(';'):
        name, sep, value = param.partition('=')
        if name.strip().lower() == 'boundary' and sep:
            boundary = value.strip().strip('"')
    if not boundary or len(boundary) > 70:
        raise MultipartError('multipart 边界缺失或非法')
    return boundary.encode('latin-1')


def _part_name(header_block: bytes) -> tuple[str, str, str]:
    name = ''
    filename = ''
    content_type = 'application/octet-stream'
    for line in header_block.split(b'\r\n'):
        label, sep, value = line.partition(b':')
        if not sep:
            continue
        label = label.strip().lower()
        if label == b'content-disposition':
            for param in value.decode('latin-1').split(';'):
                key, eq, item = param.partition('=')
                if not eq:
                    continue
                item = item.strip().strip('"')
                if key.strip() == 'name':
                    name = item
                elif key.strip() == 'filename':
                    filename = item
        elif label == b'content-type':
            content_type = value.decode('latin-1').strip()
    return name, filename, content_type


def parse_multipart(header_value: str, body: bytes) -> dict[str, UploadPart]:
    boundary = _boundary(header_value)
    delimiter = b'--' + boundary
    if len(body) > MAX_UPLOAD_BYTES:
        raise MultipartError('来件过大')
    if not body.startswith(delimiter):
        raise MultipartError('multipart 数据残缺')
    parts: dict[str, UploadPart] = {}
    segments = body.split(delimiter)
    for segment in segments[1:-1]:
        if not segment.startswith(b'\r\n'):
            raise MultipartError('multipart 数据残缺')
        block = segment[2:]
        header_block, sep, data = block.partition(b'\r\n\r\n')
        if not sep:
            raise MultipartError('multipart 部件残缺')
        name, filename, content_type = _part_name(header_block)
        if not name:
            continue
        if not data.endswith(b'\r\n'):
            raise MultipartError('multipart 部件残缺')
        part = UploadPart(filename, content_type, data[:-2])
        if name in parts:
            raise MultipartError('同一表单字段只应提交一次')
        parts[name] = part
    closing = segments[-1]
    if closing not in (b'--\r\n', b'--'):
        raise MultipartError('multipart 数据残缺')
    return parts
