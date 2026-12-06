import io
import struct
import tempfile
import unittest
import wave
from array import array
from contextlib import closing
from pathlib import Path

from tests.support import (
    WorkspaceTestCase, audio, freeze, make_draft, read_form, redirect,
    running_workspace,
)
from web.server import connect_workspace, initialize_workspace
from sources.credits import NamedExcerpt, SourceCredit
from sources.intake import register_recording
from sources.ranges import BeatRange
from edit.drafts import create_draft
from edit.mutes import apply_mute
from edit.revisions import get_revision
from publish.review import confirm_review
from publish.review import UnreviewedRevision
from publish.trace import (
    InsufficientTraceEvidence, TraceNotUnique, beats_in_range, decode_wav_pcm,
    freeze_trace_revision, identify_clip,
)

TRACE_RECORDING = {
    'recording_id': 'O', 'speaker': '林阿婆', 'archive': '桂桥文化站',
    'reference': '访谈卡 GQ-TRACE', 'beats': '同声\n同声',
    'excerpts': '0:1:前半\n1:2:后半',
}


def crop_wav(payload: bytes, start: int, end: int) -> bytes:
    output = io.BytesIO()
    with wave.open(io.BytesIO(payload), 'rb') as source:
        source.setpos(start)
        frames = source.readframes(end - start)
        with wave.open(output, 'wb') as target:
            target.setparams(source.getparams())
            target.writeframes(frames)
    return output.getvalue()


def register_trace_recording(db, recording_id: str = 'T') -> None:
    register_recording(db, recording_id, ('同声', '同声'),
                       SourceCredit('林阿婆', '桂桥文化站', '访谈卡 GQ-TRACE'),
                       (NamedExcerpt('前半', BeatRange(0, 1)),
                        NamedExcerpt('后半', BeatRange(1, 2))))


def make_wav(samples, channels=1, width=2, rate=8000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as stream:
        stream.setparams((channels, width, rate, len(samples), 'NONE', 'not compressed'))
        stream.writeframes(struct.pack('<' + 'h' * len(samples), *samples))
    return buffer.getvalue()


class TraceDomainTests(WorkspaceTestCase):
    def _trace_pair(self):
        with self.db() as db:
            register_trace_recording(db)
            draft = create_draft(db, '展位试听', 'T', BeatRange(0, 2), 0)
            confirm_review(db, draft.draft_id, draft.number)
            first = freeze_trace_revision(db, draft.draft_id, draft.number)
            second = freeze_trace_revision(db, draft.draft_id, draft.number)
        return draft, first, second

    def test_mark_keeps_spec_sample_count_and_zeros(self):
        _, first, second = self._trace_pair()
        with self.db() as db:
            revision = get_revision(db, first.draft_id, first.revision)
            from audition.sequence import build_sequence
            from audition.playback import render_wave
            plain = decode_wav_pcm(render_wave(build_sequence(db, revision)))
        marked = decode_wav_pcm(first.audio)
        self.assertEqual(len(plain), len(marked))
        for original, value in zip(plain, marked):
            if original == 0:
                self.assertEqual(value, 0)
            else:
                self.assertLessEqual(abs(original - value), 1)
        self.assertNotEqual(first.receipt, second.receipt)
        self.assertNotEqual(first.audio, second.audio)
        with wave.open(io.BytesIO(first.audio), 'rb') as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(),
                              stream.getframerate(), stream.getcomptype()),
                             (1, 2, 8000, 'NONE'))

    def test_two_issues_of_same_revision_are_each_unique(self):
        _, first, second = self._trace_pair()
        with self.db() as db:
            cut_first = decode_wav_pcm(crop_wav(first.audio, 37, 837))
            cut_second = decode_wav_pcm(crop_wav(second.audio, 1637, 2437))
            match_first = identify_clip(db, cut_first)
            match_second = identify_clip(db, cut_second)
        self.assertEqual(match_first.receipt, first.receipt)
        self.assertEqual((match_first.start, match_first.end), (37, 837))
        self.assertEqual(match_second.receipt, second.receipt)
        self.assertEqual((match_second.start, match_second.end), (1637, 2437))

    def test_perturbed_nonzero_samples_still_match_but_zeros_anchor(self):
        _, first, _ = self._trace_pair()
        cut = decode_wav_pcm(crop_wav(first.audio, 37, 837))
        shifted = array('h', cut)
        for index in range(0, len(shifted), 7):
            if shifted[index] > 0:
                shifted[index] -= 1
        with self.db() as db:
            match = identify_clip(db, shifted)
        self.assertEqual(match.receipt, first.receipt)
        self.assertEqual((match.start, match.end), (37, 837))
        tampered = array('h', cut)
        tampered[0] = 1
        with self.db() as db:
            with self.assertRaises(TraceNotUnique):
                identify_clip(db, tampered)

    def test_short_or_unrelated_uploads_are_rejected(self):
        self._trace_pair()
        with self.db() as db:
            with self.assertRaises(InsufficientTraceEvidence):
                identify_clip(db, array('h', [9000] * 799))
            with self.assertRaises(TraceNotUnique):
                identify_clip(db, array('h', [123] * 800))

    def test_unreviewed_and_quiet_revision_cannot_trace_freeze(self):
        with self.db() as db:
            register_trace_recording(db)
            draft = create_draft(db, '静音稿', 'T', BeatRange(0, 2), 0)
            with self.assertRaises(UnreviewedRevision):
                freeze_trace_revision(db, draft.draft_id, draft.number)
            confirm_review(db, draft.draft_id, draft.number)
            apply_mute(db, draft.draft_id, draft.number, 0, 2)
            muted = get_revision(db, draft.draft_id)
            confirm_review(db, muted.draft_id, muted.number)
            with self.assertRaises(InsufficientTraceEvidence):
                freeze_trace_revision(db, muted.draft_id, muted.number)


class TraceHttpFixture(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.directory) / 'trace.sqlite3'
        self.server = self.enterContext(running_workspace(self.path))
        self.browser = self.server

    def _intake_o(self):
        form = read_form(self.browser.request('/'), 'intake')
        self.assertEqual(self.browser.submit(form, **TRACE_RECORDING).status, 200)

    def _trace_pair_http(self):
        self._intake_o()
        create = read_form(self.browser.request('/'), 'create')
        draft_url = redirect(self.browser.submit(
            create, title='展位试听', recording_id='O',
            source_start=0, source_end=2, target_start=0))
        review = redirect(self.browser.submit(read_form(self.browser.request(draft_url), 'review')))
        self.assertIn('已审核', self.browser.request(review).text)
        first = redirect(self.browser.submit(
            read_form(self.browser.request(draft_url), 'tracefreeze')))
        second = redirect(self.browser.submit(
            read_form(self.browser.request(draft_url), 'tracefreeze')))
        return draft_url, first, second


class TraceHttpTests(TraceHttpFixture):
    def test_trace_page_and_http_unique_lookup_with_provenance(self):
        self.assertEqual(self.browser.request('/trace').status, 200)
        _, first, second = self._trace_pair_http()
        page_one = self.browser.upload('/trace', crop_wav(audio(self.browser, first), 37, 837))
        page_two = self.browser.upload('/trace', crop_wav(audio(self.browser, second), 1637, 2437))
        self.assertEqual(page_one.status, 200)
        self.assertIn(first.rsplit('/', 1)[1], page_one.text)
        self.assertIn('trace-interval', page_one.text)
        self.assertIn('[37, 837)', page_one.text)
        self.assertIn('O 原拍 0', page_one.text)
        self.assertIn('前半', page_one.text)
        self.assertEqual(page_two.status, 200)
        self.assertIn(second.rsplit('/', 1)[1], page_two.text)
        self.assertIn('[1637, 2437)', page_two.text)
        self.assertIn('O 原拍 1', page_two.text)
        self.assertIn('后半', page_two.text)

    def test_http_409_for_insufficient_evidence_and_unknown_clip(self):
        _, first, _ = self._trace_pair_http()
        reply = self.browser.upload('/trace', crop_wav(audio(self.browser, first), 0, 700))
        self.assertEqual(reply.status, 409)
        self.assertIn('未认定', reply.text)
        reply = self.browser.upload('/trace', make_wav([777] * 800))
        self.assertEqual(reply.status, 409)
        self.assertIn('未认定', reply.text)

    def test_http_400_for_bad_format(self):
        _, first, _ = self._trace_pair_http()
        self.assertEqual(self.browser.upload('/trace', b'not a wav file at all').status, 400)
        self.assertEqual(self.browser.upload('/trace', make_wav([0] * 800, channels=2)).status, 400)
        self.assertEqual(self.browser.upload('/trace', make_wav([0] * 800, width=1)).status, 400)
        self.assertEqual(self.browser.upload('/trace', make_wav([0] * 800, rate=44100)).status, 400)
        self.assertEqual(self.browser.upload('/trace', make_wav([])).status, 400)
        # 文件名与文件头可更换，只凭样本与规格回查
        reply = self.browser.upload(
            '/trace', crop_wav(audio(self.browser, first), 37, 837),
            filename='renamed.bin', content_type='application/octet-stream')
        self.assertEqual(reply.status, 200)

    def test_missing_file_field_is_400(self):
        self._trace_pair_http()
        boundary = '----guiqiao-trace-boundary-empty'
        body = f'--{boundary}--\r\n'.encode('latin-1')
        reply = self.browser.request  # noqa: keep attribute reference visible
        with closing(__import__('http.client', fromlist=['HTTPConnection']).HTTPConnection(
                '127.0.0.1', self.browser.port, timeout=5)) as client:
            client.request('POST', '/trace', body,
                           {'Content-Type': f'multipart/form-data; boundary={boundary}'})
            response = client.getresponse()
            self.assertEqual(response.status, 400)

    def test_tracefreeze_requires_review(self):
        self._intake_o()
        create = read_form(self.browser.request('/'), 'create')
        draft_url = redirect(self.browser.submit(
            create, title='未审稿', recording_id='O',
            source_start=0, source_end=2, target_start=0))
        denied = self.browser.submit(read_form(self.browser.request(draft_url), 'tracefreeze'))
        self.assertEqual(denied.status, 409)
        self.assertIn('该修订尚未审核', denied.text)

    def test_tracefreeze_missing_draft_revision_and_bad_form(self):
        self._intake_o()
        create = read_form(self.browser.request('/'), 'create')
        draft_url = redirect(self.browser.submit(
            create, title='稿', recording_id='O',
            source_start=0, source_end=2, target_start=0))
        # 缺稿 404、缺修订 404、非法修订号 400
        self.assertEqual(self.browser.request('/drafts/999/tracefreeze').status, 404)
        bad_revision = read_form(self.browser.request(draft_url), 'tracefreeze')
        self.assertEqual(self.browser.submit(bad_revision, revision=99).status, 404)
        self.assertEqual(self.browser.submit(bad_revision, revision='x').status, 400)

    def test_trace_receipt_page_and_ordinary_issue_coexist(self):
        _, first, second = self._trace_pair_http()
        for receipt_url in (first, second):
            page = self.browser.request(receipt_url)
            self.assertEqual(page.status, 200)
            self.assertIn(receipt_url.rsplit('/', 1)[1], page.text)
            self.assertEqual(
                self.browser.request(receipt_url + '/manifest.json').status, 200)
        # 同一修订的普通冻结照常发放，且与可回查件领取号各自独立
        create = read_form(self.browser.request('/'), 'create')
        other = redirect(self.browser.submit(
            create, title='普通稿', recording_id='O',
            source_start=0, source_end=2, target_start=0))
        review = redirect(self.browser.submit(read_form(self.browser.request(other), 'review')))
        ordinary = redirect(self.browser.submit(
            read_form(self.browser.request(review), 'freeze')))
        self.assertEqual(ordinary, '/receipts/F000003')
        self.assertNotIn(ordinary, (first, second))

    def test_gap_and_muted_range_shows_missing_and_retained_provenance(self):
        self._intake_o()
        create = read_form(self.browser.request('/'), 'create')
        draft_url = redirect(self.browser.submit(
            create, title='错位稿', recording_id='O',
            source_start=0, source_end=2, target_start=1))
        muted_url = redirect(self.browser.submit(
            read_form(self.browser.request(draft_url), 'mute'), start=2, end=3))
        review = redirect(self.browser.submit(read_form(self.browser.request(muted_url), 'review')))
        receipt_url = redirect(self.browser.submit(
            read_form(self.browser.request(review), 'tracefreeze')))
        result = self.browser.upload('/trace', crop_wav(audio(self.browser, receipt_url), 1437, 3363))
        self.assertEqual(result.status, 200)
        self.assertIn('[1437, 3363)', result.text)
        self.assertIn('无出处', result.text)
        self.assertIn('O 原拍 0', result.text)
        self.assertIn('O 原拍 1', result.text)
        self.assertIn('data-state="muted"', result.text)
        self.assertEqual(list(beats_in_range(1437, 3363)), [0, 1, 2])
        # 拍内起步的更短裁段也可回查
        short = self.browser.upload('/trace', crop_wav(audio(self.browser, receipt_url), 1700, 2600))
        self.assertEqual(short.status, 200)
        self.assertIn(receipt_url.rsplit('/', 1)[1], short.text)


class TraceRestartTests(unittest.TestCase):
    def test_reopen_keeps_trace_issue_and_clip_lookup(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'persistent.sqlite3'
        initialize_workspace(path)
        with closing(connect_workspace(path)) as db:
            register_trace_recording(db, 'O')
            draft = create_draft(db, '展位试听', 'O', BeatRange(0, 2), 0)
            confirm_review(db, draft.draft_id, draft.number)
            first = freeze_trace_revision(db, draft.draft_id, draft.number)
            second = freeze_trace_revision(db, draft.draft_id, draft.number)
        cut = crop_wav(first.audio, 200, 1200)
        with running_workspace(path) as browser:
            self.assertEqual(audio(browser, f'/receipts/{first.receipt}'), first.audio)
            reply = browser.upload('/trace', cut)
            self.assertEqual(reply.status, 200)
            self.assertIn(first.receipt, reply.text)
            self.assertIn('[200, 1200)', reply.text)
        with closing(connect_workspace(path)) as db:
            from edit.actions import EditAction
            from edit.revisions import apply_edit
            apply_edit(db, draft.draft_id, 1, EditAction('move', '1-A', 4))
        with running_workspace(path) as browser:
            self.assertEqual(audio(browser, f'/receipts/{first.receipt}'), first.audio)
            reply = browser.upload('/trace', cut)
            self.assertEqual(reply.status, 200)
            self.assertIn(first.receipt, reply.text)
            reply_two = browser.upload('/trace', crop_wav(second.audio, 1637, 2437))
            self.assertEqual(reply_two.status, 200)
            self.assertIn(second.receipt, reply_two.text)


class OrdinaryIssueRegressionTests(WorkspaceTestCase):
    def test_ordinary_freeze_is_normal_kind_and_excluded_from_trace(self):
        receipt_url = freeze(self.browser, make_draft(self.browser, 0, 2))
        receipt = receipt_url.rsplit('/', 1)[1]
        with self.db() as db:
            from publish.store import load_frozen_sample
            self.assertEqual(load_frozen_sample(db, receipt).kind, 'normal')
        reply = self.browser.upload('/trace', crop_wav(audio(self.browser, receipt_url), 0, 1600))
        self.assertEqual(reply.status, 409)
        self.assertIn('未认定', reply.text)
