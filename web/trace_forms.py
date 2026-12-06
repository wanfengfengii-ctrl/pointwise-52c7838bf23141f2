"""展位来件回查与可回查发行的网页处理。"""
from __future__ import annotations

import sqlite3
from html import escape

from publish.freeze import EmptyTrack
from publish.review import UnreviewedRevision
from publish.trace import (
    InsufficientTraceEvidence, TraceFormatError, TraceMatch, TraceNotUnique,
    beats_in_range, decode_wav_pcm, freeze_trace_revision, identify_clip,
)
from web.multipart import MultipartError, UploadPart, parse_multipart
from web.workspace import (
    Response, _redirect, _revision_field, page, render_workspace,
)

BEAT_SAMPLES = 1600


def render_trace_page(message: str = '', *, status: int = 200) -> Response:
    notice = f'<p role="alert" class="error">{escape(message)}</p>' if message else ''
    return page('展位来件回查', f'''{notice}
        <p id="trace-intro">上传从可回查固定件下载后无损裁取的 WAV，凭样本与采样规格唯一查回发行。</p>
        <form id="trace-upload" method="post" action="/trace" enctype="multipart/form-data">
          <label>来件 WAV <input type="file" name="audio" accept="audio/wav,audio/wave,audio/x-wav" required></label>
          <button>提交裁段</button>
        </form>
        <p><a href="/">返回工作台</a></p>''', status)


def _cue_lookup(manifest: dict) -> dict[int, dict]:
    return {cue['target_beat']: cue for cue in manifest['cues']}


def _beat_rows(match: TraceMatch) -> str:
    cues = _cue_lookup(match.sample.manifest)
    rows = []
    for beat in beats_in_range(match.start, match.end):
        cue = cues.get(beat)
        if cue is None:
            rows.append(f'<tr data-beat="{beat}"><th scope="row">{beat}</th><td>无出处</td></tr>')
            continue
        excerpts = '、'.join(cue['excerpts']) if cue['excerpts'] else '无具名录段'
        detail = (f"{cue['recording_id']} 原拍 {cue['source_beat']} · {cue['speaker']} · "
                  f"{cue['archive']} · {cue['reference']} · {excerpts}")
        rows.append(
            f'<tr data-beat="{beat}" data-state="{escape(cue["state"])}">'
            f'<th scope="row">{beat}</th><td>{escape(detail)}</td></tr>'
        )
    return ''.join(rows)


def render_trace_result(match: TraceMatch) -> Response:
    sample = match.sample
    return page('来件回查结果', f'''
        <section id="trace-result">
          <h2>已唯一认定</h2>
          <p id="trace-receipt">领取号 <a href="/receipts/{sample.receipt}">{sample.receipt}</a></p>
          <p id="trace-draft">稿号 {sample.draft_id} · 固定修订 r{sample.revision}</p>
          <p id="trace-interval">完整采样区间（零起，左闭右开）：[{match.start}, {match.end})，
            共 {match.end - match.start} 个样本</p>
          <h3>区间所涉各拍与原录出处</h3>
          <table><thead><tr><th>目标拍</th><th>原录出处</th></tr></thead>
            <tbody>{_beat_rows(match)}</tbody></table>
        </section>
        <p><a href="/trace">再交一件</a> · <a href="/">返回工作台</a></p>''')


def handle_trace_get() -> Response:
    return render_trace_page()


def handle_trace_upload(content_type: str, body: bytes, db: sqlite3.Connection) -> Response:
    try:
        parts = parse_multipart(content_type, body)
        upload: UploadPart | None = parts.get('audio')
        if upload is None:
            raise MultipartError('请选择要上传的 WAV 来件')
        samples = decode_wav_pcm(upload.data)
        match = identify_clip(db, samples)
    except (MultipartError, TraceFormatError) as error:
        return render_trace_page(str(error), status=400)
    except (InsufficientTraceEvidence, TraceNotUnique) as error:
        return render_trace_page(f'未认定：{error}', status=409)
    return render_trace_result(match)

def handle_trace_freeze(db: sqlite3.Connection, draft_id: int, fields: dict[str, str]) -> Response:
    number = _revision_field(fields)
    try:
        sample = freeze_trace_revision(db, draft_id, number)
    except (UnreviewedRevision, EmptyTrack, InsufficientTraceEvidence) as error:
        return render_workspace(db, draft_id, number, status=409, message=str(error))
    return _redirect(f'/receipts/{sample.receipt}')
