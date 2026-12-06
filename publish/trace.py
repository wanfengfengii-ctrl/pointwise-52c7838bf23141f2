"""展位试听裁段的可回查发行与来件认定。

可回查件沿用固定件的 RIFF/WAVE 整数 PCM 规格（单声道、16 位、8000 Hz）。
每件发行在普通试听 PCM 上叠加只属于该领取号的标记：零样本保持为零，
非零样本按领取序号派生的比特流改变 1（越界时钳位，即改变 0），
规格、样本数和全部零样本都与普通试听一致。
"""
from __future__ import annotations

import hashlib
import io
import sqlite3
import wave
from array import array
from dataclasses import asdict, dataclass
from sys import byteorder

from audition.coverage import summarize_coverage
from audition.playback import BEAT_SAMPLES, render_wave
from audition.sequence import build_sequence
from edit.revisions import get_revision
from publish.freeze import EmptyTrack
from publish.manifest import build_manifest
from publish.review import require_review
from publish.store import FrozenSample, save_marked_frozen_sample

TRACE_KIND = 'trace'
WINDOW_NONZERO = 800
_BLOCK_SAMPLES = 400


class TraceFormatError(ValueError):
    """来件不是本工作台规格的完整整数 PCM WAV。"""


class InsufficientTraceEvidence(ValueError):
    """缺少连续 800 个非零样本，证据不足。"""


class TraceNotUnique(ValueError):
    """来件无法唯一认定到某一件可回查发行。"""


@dataclass(frozen=True)
class TraceMatch:
    sample: FrozenSample
    start: int
    end: int

    @property
    def receipt(self) -> str:
        return self.sample.receipt

    @property
    def draft_id(self) -> int:
        return self.sample.draft_id

    @property
    def revision(self) -> int:
        return self.sample.revision


def _to_pcm_array(payload: bytes) -> array:
    samples = array('h')
    samples.frombytes(payload)
    if byteorder != 'little':
        samples.byteswap()
    return samples


def decode_wav_pcm(payload: bytes) -> array:
    """按固定规格解析 WAV，返回有符号 16 位样本数组；规格错误或残缺即拒绝。"""
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise TraceFormatError('请上传 WAV 来件')
    try:
        with wave.open(io.BytesIO(bytes(payload)), 'rb') as stream:
            if stream.getcomptype() != 'NONE':
                raise TraceFormatError('只收未压缩的整数 PCM WAV')
            if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (1, 2, 8000):
                raise TraceFormatError('采样规格须为单声道、16 位、8000 Hz')
            frame_count = stream.getnframes()
            if frame_count <= 0:
                raise TraceFormatError('来件没有任何样本')
            pcm = stream.readframes(frame_count)
    except TraceFormatError:
        raise
    except (wave.Error, EOFError, OSError) as error:
        raise TraceFormatError('WAV 文件残缺或格式错误') from error
    if len(pcm) != frame_count * 2:
        raise TraceFormatError('WAV 样本不完整')
    samples = _to_pcm_array(pcm)
    if len(samples) != frame_count:
        raise TraceFormatError('WAV 样本不完整')
    return samples


def longest_nonzero_run(samples: array) -> int:
    best = run = 0
    for value in samples:
        if value != 0:
            run += 1
            if run > best:
                best = run
        else:
            run = 0
    return best


def _mask_bit(block_index: int, position: int) -> int:
    digest = hashlib.sha256(
        f'guiqiao-trace:block:{block_index}:pos:{position}'.encode('utf-8')
    ).digest()
    return (digest[position % len(digest)] >> (block_index & 7)) & 1


def trace_bit(serial: int, nonzero_ordinal: int) -> int:
    """领取序号在第 ordinal 个非零样本上的标记比特。

    每个 400 非零样本块承载一次领取序号的 400 位编码（与块掩码异或），
    不同序号在任一块内至少有一位不同；掩码随块变化，避免同件内部自撞。
    """
    block_index, position = divmod(nonzero_ordinal, _BLOCK_SAMPLES)
    code_bit = (serial >> position) & 1
    return code_bit ^ _mask_bit(block_index, position)


def apply_trace_mark(pcm: array, serial: int) -> bytes:
    marked = array('h', pcm)
    ordinal = 0
    for index, value in enumerate(marked):
        if value == 0:
            continue
        delta = 1 if trace_bit(serial, ordinal) else -1
        ordinal += 1
        shifted = value + delta
        if shifted > 32767:
            shifted = 32767
        elif shifted < -32768:
            shifted = -32768
        marked[index] = shifted
    if byteorder != 'little':
        marked.byteswap()
    return marked.tobytes()


def _rebuild_wav(template: bytes, pcm_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(template), 'rb') as source:
        params = source.getparams()
    output = io.BytesIO()
    with wave.open(output, 'wb') as target:
        target.setparams(params)
        target.writeframes(pcm_bytes)
    return output.getvalue()


def freeze_trace_revision(db: sqlite3.Connection, draft_id: int, number: int) -> FrozenSample:
    revision = get_revision(db, draft_id, number)
    review = require_review(db, draft_id, number)
    sequence = build_sequence(db, revision)
    coverage = summarize_coverage(sequence)
    if coverage.occupied == 0:
        raise EmptyTrack('空轨不可冻结')
    base_wav = render_wave(sequence)
    base_pcm = decode_wav_pcm(base_wav)
    if longest_nonzero_run(base_pcm) < WINDOW_NONZERO:
        raise InsufficientTraceEvidence('该版本没有连续 800 个非零样本，不能可回查发行')
    manifest = build_manifest(db, sequence, coverage)

    def mark_audio(serial: int) -> bytes:
        return _rebuild_wav(base_wav, apply_trace_mark(base_pcm, serial))

    return save_marked_frozen_sample(db, review, asdict(manifest), mark_audio)


def _exact_matches(reference: array, upload: array) -> tuple[int, ...]:
    ref_bytes = reference.tobytes()
    up_bytes = upload.tobytes()
    matches = []
    cursor = 0
    while True:
        found = ref_bytes.find(up_bytes, cursor)
        if found < 0:
            return tuple(matches)
        if found % 2:
            cursor = found + 1
            continue
        matches.append(found // 2)
        cursor = found + 1


def _zero_pattern(samples: array) -> bytes:
    return b''.join(b'\x01' if value else b'\x00' for value in samples)


def _tolerant_matches(reference: array, upload: array) -> tuple[int, ...]:
    """零样本必须完全一致，每个非零样本最多相差 1。

    先用零/非零模式做字节级预筛，只在模式相同的偏移上逐样本核对幅度，
    避免对全部偏移做平方级比较。
    """
    width = len(upload)
    if width == 0 or width > len(reference):
        return ()
    ref_pattern = _zero_pattern(reference)
    up_pattern = _zero_pattern(upload)
    matches = []
    cursor = 0
    while True:
        found = ref_pattern.find(up_pattern, cursor)
        if found < 0:
            return tuple(matches)
        cursor = found + 1
        for index, uploaded in enumerate(upload):
            original = reference[found + index]
            if uploaded == 0:
                if original != 0:
                    break
            elif original == 0 or abs(original - uploaded) > 1:
                break
        else:
            matches.append(found)


def identify_clip(db: sqlite3.Connection, upload: array) -> TraceMatch:
    if len(upload) == 0:
        raise TraceFormatError('来件没有任何样本')
    if longest_nonzero_run(upload) < WINDOW_NONZERO:
        raise InsufficientTraceEvidence('来件没有连续 800 个非零样本，未认定')
    candidates: list[tuple[FrozenSample, int]] = []
    for sample in list_trace_samples(db):
        reference = decode_wav_pcm(sample.audio)
        offsets = _exact_matches(reference, upload)
        if not offsets:
            offsets = _tolerant_matches(reference, upload)
        candidates.extend((sample, offset) for offset in offsets)
    if len(candidates) != 1:
        raise TraceNotUnique('来件无法唯一认定，未认定')
    sample, offset = candidates[0]
    return TraceMatch(sample, offset, offset + len(upload))


def list_trace_samples(db: sqlite3.Connection) -> tuple[FrozenSample, ...]:
    from publish.store import list_frozen_samples

    return list_frozen_samples(db, TRACE_KIND)


def beats_in_range(start: int, end: int) -> range:
    """采样区间 [start, end) 涉及的拍（每拍 1600 样本），跨静音或缺拍整段保留。"""
    first_beat = start // BEAT_SAMPLES
    last_beat = (end - 1) // BEAT_SAMPLES
    return range(first_beat, last_beat + 1)
