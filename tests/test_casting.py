import base64
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app_config
import casting_store
import config_store
import notes_store
import server


WAV = b'RIFF' + bytes(120)
WAV_OTHER = b'RIFF' + bytes(200)
VOICE_ID = 'v' * 32
DESCRIPTION = 'A deep baritone Russian voice for testing.'
TEXT = 'Ну что, начнём. Я давно ждал этого разговора.'


def candidate_payload(name, emotion, seed, audio, similarity=1.0):
    return {
        'name': name, 'emotion': emotion, 'seed': seed,
        'instruct': DESCRIPTION + ' Speak calmly and naturally.',
        'seconds': 3.2, 'similarity': similarity,
        'audio': base64.b64encode(audio).decode('ascii'),
    }


class CastingStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = casting_store.CastingStore(self.root / '.casting.sqlite3', self.root)

    def test_sessions_candidates_and_files(self):
        session = self.store.create_session('Описание', 'Текст', [
            {'name': 'neutral_s42', 'emotion': 'neutral', 'seed': 42, 'instruct': 'i1',
             'seconds': 2.5, 'similarity': 1.0, 'audio': b'RIFF1'},
            {'name': 'joy_s42', 'emotion': 'joy', 'seed': 42, 'instruct': 'i2',
             'seconds': 3.0, 'similarity': None, 'audio': b'RIFF2'},
        ])
        self.assertEqual(set(session), {'id', 'description', 'text', 'created', 'candidates'})
        self.assertRegex(session['id'], r'^[0-9a-f]{32}$')
        self.assertEqual([item['name'] for item in session['candidates']], ['neutral_s42', 'joy_s42'])
        candidate = session['candidates'][0]
        self.assertEqual(set(candidate), {
            'id', 'name', 'emotion', 'seed', 'instruct', 'seconds', 'similarity', 'saved_voice_id', 'audio_url'})
        self.assertIsNone(candidate['saved_voice_id'])
        self.assertEqual(
            candidate['audio_url'], f"/api/casting/audio?session={session['id']}&id={candidate['id']}")
        self.assertIsNone(session['candidates'][1]['similarity'])
        self.assertEqual(self.store.read_audio(session['id'], candidate['id']), b'RIFF1')
        path = self.root / 'artifacts' / 'casting' / session['id'] / (candidate['id'] + '.wav')
        self.assertEqual(path.read_bytes(), b'RIFF1')
        self.assertEqual(self.store.get_session(session['id']), session)
        self.assertIsNone(self.store.get_session('0' * 32))

        second = self.store.create_session('Описание 2', 'Текст 2', [])
        self.assertEqual([item['id'] for item in self.store.list_sessions()], [second['id'], session['id']])

        self.assertTrue(self.store.mark_saved(session['id'], candidate['id'], VOICE_ID))
        self.assertEqual(self.store.get_session(session['id'])['candidates'][0]['saved_voice_id'], VOICE_ID)

        self.assertTrue(self.store.delete_candidate(session['id'], candidate['id']))
        self.assertFalse(path.exists())
        self.assertFalse(self.store.delete_candidate(session['id'], candidate['id']))
        self.assertEqual(
            [item['name'] for item in self.store.get_session(session['id'])['candidates']], ['joy_s42'])

        self.assertTrue(self.store.delete_session(session['id']))
        self.assertFalse((self.root / 'artifacts' / 'casting' / session['id']).exists())
        self.assertIsNone(self.store.get_session(session['id']))
        self.assertFalse(self.store.delete_session(session['id']))


class CastingRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(Path(server.__file__).parent / 'web', self.root / 'web')
        values = app_config.default_values() | {
            'books_root': str(self.root / 'books'),
            'games_root': str(self.root / 'games'),
            'speech_service_url': 'http://127.0.0.1:1',
        }
        (self.root / 'config.local.json').write_text(json.dumps(values), encoding='utf-8')
        self.settings = app_config.validate_settings(values)
        self.casting = casting_store.CastingStore(self.root / '.casting.sqlite3', self.root)
        patches = [
            patch.object(server, 'BASE', self.root),
            patch.object(server, 'SETTINGS', self.settings),
            patch.object(server, 'NOTES', notes_store.NotesStore(self.root / 'notes.sqlite3')),
            patch.object(server, 'CONFIG', config_store.ConfigStore(self.root)),
            patch.object(server, 'CASTING', self.casting),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        try:
            self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        except PermissionError:
            self.skipTest('Sandbox does not allow local sockets')
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = f'http://127.0.0.1:{self.http.server_port}'

    def request(self, method, path, data=None, raw=None, origin=None, content_type='application/json'):
        headers = {}
        body = None
        if raw is not None:
            body = raw
            headers['Content-Type'] = content_type
        elif data is not None:
            body = json.dumps(data, ensure_ascii=False).encode()
            headers['Content-Type'] = content_type
        if origin is not None:
            headers['Origin'] = origin
        request = Request(self.url + path, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, response.headers.get('Content-Type'), response.read()
        except HTTPError as error:
            return error.code, error.headers.get('Content-Type'), error.read()

    def seed_session(self, entries=(('neutral_s42', 'neutral', 42), ('anger_s7', 'anger', 7))):
        candidates = [
            {'name': name, 'emotion': emotion, 'seed': seed, 'instruct': 'instruct',
             'seconds': 3.2, 'similarity': 1.0 if index == 0 else None,
             'audio': WAV + bytes([index])}
            for index, (name, emotion, seed) in enumerate(entries)
        ]
        return self.casting.create_session('Описание голоса для теста.', 'Ну что, начнём.', candidates)

    def test_generate_saves_session_candidates_and_audio(self):
        speech = {
            'description': DESCRIPTION, 'text': TEXT,
            'candidates': [
                candidate_payload('anger_s42', 'anger', 42, WAV, 1.0),
                candidate_payload('joy_s7', 'joy', 7, WAV_OTHER, 0.97),
            ],
        }
        calls = []

        def fake_speech(method, path, body=None, content_type=None, timeout=900):
            calls.append((method, path, json.loads(body) if body else None, content_type))
            return 200, 'application/json; charset=utf-8', json.dumps(speech, ensure_ascii=False).encode()

        with patch.object(server, 'call_speech_service', side_effect=fake_speech):
            code, content_type, body = self.request('POST', '/api/casting/generate', {
                'description': '  ' + DESCRIPTION + '  ', 'text': ' ' + TEXT + ' ',
                'emotions': ['anger', 'joy'], 'seeds': [42, 7], 'similarity': True})
        self.assertEqual((code, content_type), (200, 'application/json; charset=utf-8'))
        session = json.loads(body)
        self.assertEqual(calls, [('POST', '/api/voice-casting', {
            'description': DESCRIPTION, 'text': TEXT, 'emotions': ['anger', 'joy'],
            'seeds': [42, 7], 'similarity': True}, 'application/json')])
        self.assertEqual(session['description'], DESCRIPTION)
        self.assertEqual(session['text'], TEXT)
        self.assertEqual([item['name'] for item in session['candidates']], ['anger_s42', 'joy_s7'])
        self.assertEqual(session['candidates'][0]['similarity'], 1.0)
        self.assertEqual(session['candidates'][1]['similarity'], 0.97)

        code, _, body = self.request('GET', '/api/casting/sessions')
        self.assertEqual(code, 200)
        self.assertEqual([item['id'] for item in json.loads(body)['sessions']], [session['id']])
        code, _, body = self.request('GET', '/api/casting/session?id=' + session['id'])
        self.assertEqual((code, json.loads(body)), (200, session))
        candidate = session['candidates'][0]
        code, content_type, audio = self.request('GET', candidate['audio_url'])
        self.assertEqual((code, content_type, audio), (200, 'audio/wav', WAV))
        saved_path = self.root / 'artifacts' / 'casting' / session['id'] / (candidate['id'] + '.wav')
        self.assertEqual(saved_path.read_bytes(), WAV)

    def test_generate_defaults_and_boundary_values(self):
        speech = {'description': DESCRIPTION, 'text': TEXT, 'candidates': [
            candidate_payload('neutral_s42', 'neutral', 42, WAV)]}
        captured = {}

        def fake_speech(method, path, body=None, content_type=None, timeout=900):
            captured['body'] = json.loads(body)
            return 200, 'application/json; charset=utf-8', json.dumps(speech).encode()

        with patch.object(server, 'call_speech_service', side_effect=fake_speech):
            code, _, _ = self.request('POST', '/api/casting/generate', {
                'description': 'x' * 10, 'text': 'y' * 300})
            self.assertEqual(code, 200)
            self.assertEqual(captured['body'], {
                'description': 'x' * 10, 'text': 'y' * 300,
                'emotions': ['neutral'], 'seeds': [42], 'similarity': False})
            code, _, _ = self.request('POST', '/api/casting/generate', {
                'description': DESCRIPTION, 'text': TEXT,
                'emotions': ['neutral', 'joy', 'anxiety', 'anger'], 'seeds': [0, 2147483647, 7]})
            self.assertEqual(code, 200)
            self.assertEqual(len(captured['body']['emotions']) * len(captured['body']['seeds']), 12)

    def test_generate_validation_and_body_limit(self):
        base = {'description': DESCRIPTION, 'text': TEXT}
        invalid = [
            {'description': 'x' * 9},
            {'description': 'x' * 1001},
            {'description': 123},
            {'text': ''},
            {'text': 'x' * 301},
            {'text': None},
            {'emotions': []},
            {'emotions': ['neutral', 'neutral']},
            {'emotions': ['sad']},
            {'emotions': ['neutral'] * 5 + ['joy']},
            {'emotions': 'neutral'},
            {'seeds': []},
            {'seeds': [True]},
            {'seeds': [-1]},
            {'seeds': [2147483648]},
            {'seeds': [42, 42]},
            {'seeds': [1, 2, 3, 4, 5]},
            {'seeds': [True, 7]},
            {'seeds': ['42']},
            {'similarity': 1},
            {'similarity': 'true'},
            {'emotions': ['neutral', 'joy', 'anxiety', 'anger'], 'seeds': [1, 2, 3, 4]},
        ]
        with patch.object(server, 'call_speech_service') as speech_call:
            for patch_data in invalid:
                with self.subTest(patch_data=patch_data):
                    code, _, body = self.request('POST', '/api/casting/generate', dict(base, **patch_data))
                    self.assertEqual(code, 400)
                    self.assertIn('error', json.loads(body))
            for raw in (b'{', b'[]', b'{"description": "' + b'x' * 10000 + b'", "text": "t"}'):
                code, _, body = self.request('POST', '/api/casting/generate', raw=raw)
                self.assertEqual(code, 400, raw[:20])
                self.assertIn('error', json.loads(body))
            speech_call.assert_not_called()

    def test_generate_unavailable_error_passthrough_and_bad_reply(self):
        payload = {'description': DESCRIPTION, 'text': TEXT}
        with patch.object(server, 'call_speech_service', side_effect=server.SpeechServiceUnavailable('down')):
            code, content_type, body = self.request('POST', '/api/casting/generate', payload)
        self.assertEqual((code, content_type), (503, 'application/json; charset=utf-8'))
        self.assertEqual(json.loads(body), server.SPEECH_UNAVAILABLE)

        error_body = '{"error":"Некорректное описание"}'.encode()
        with patch.object(server, 'call_speech_service', return_value=(400, 'application/json; charset=utf-8', error_body)):
            code, content_type, body = self.request('POST', '/api/casting/generate', payload)
        self.assertEqual((code, content_type, body), (400, 'application/json; charset=utf-8', error_body))

        for reply in (b'{"candidates":"bad"}', b'{"candidates":[{}]}', b'not json',
                      b'{"candidates":[{"name":"a","emotion":"joy","seed":1,"instruct":"i","seconds":1,"audio":"!!"}]}'):
            with self.subTest(reply=reply), patch.object(
                    server, 'call_speech_service', return_value=(200, 'application/json; charset=utf-8', reply)):
                code, _, body = self.request('POST', '/api/casting/generate', payload)
                self.assertEqual(code, 502)
                self.assertIn('error', json.loads(body))
        self.assertEqual(self.casting.list_sessions(), [])

    def test_delete_candidate_and_session(self):
        session = self.seed_session()
        candidate = session['candidates'][0]
        file = self.root / 'artifacts' / 'casting' / session['id'] / (candidate['id'] + '.wav')
        self.assertTrue(file.exists())
        code, _, body = self.request('POST', '/api/casting/delete', {'session': session['id'], 'id': candidate['id']})
        self.assertEqual((code, json.loads(body)), (200, {'ok': True}))
        self.assertFalse(file.exists())
        remaining = json.loads(self.request('GET', '/api/casting/session?id=' + session['id'])[2])
        self.assertEqual([item['id'] for item in remaining['candidates']], [session['candidates'][1]['id']])
        code, _, _ = self.request('POST', '/api/casting/delete', {'session': session['id'], 'id': candidate['id']})
        self.assertEqual(code, 404)

        code, _, body = self.request('POST', '/api/casting/delete', {'session': session['id']})
        self.assertEqual((code, json.loads(body)), (200, {'ok': True}))
        self.assertFalse((self.root / 'artifacts' / 'casting' / session['id']).exists())
        code, _, _ = self.request('GET', '/api/casting/session?id=' + session['id'])
        self.assertEqual(code, 404)
        code, _, _ = self.request('POST', '/api/casting/delete', {'session': session['id']})
        self.assertEqual(code, 404)

    def test_invalid_identifiers_and_traversal_are_rejected(self):
        session = self.seed_session()
        candidate = session['candidates'][0]
        outside = self.root / 'secret.wav'
        outside.write_bytes(b'secret')
        missing = 'a' * 32
        bad_paths = [
            ('GET', '/api/casting/session?id=../secret', 400),
            ('GET', '/api/casting/session?id=' + 'A' * 32, 400),
            ('GET', '/api/casting/session?id=' + missing, 404),
            ('GET', f"/api/casting/audio?session=../..&id={candidate['id']}", 400),
            ('GET', f"/api/casting/audio?session={session['id']}&id=../secret", 400),
            ('GET', f"/api/casting/audio?session={session['id']}&id={candidate['id']}/../x", 400),
            ('GET', f"/api/casting/audio?session={session['id']}&id={missing}", 404),
            ('GET', f"/api/casting/audio?session={missing}&id={candidate['id']}", 404),
        ]
        for method, path, expected in bad_paths:
            with self.subTest(path=path):
                code, _, _ = self.request(method, path)
                self.assertEqual(code, expected)
        for payload in ({'session': '../x'}, {'session': session['id'], 'id': 'zz'},
                        {'session': 'A' * 32}, {'id': candidate['id']}):
            code, _, _ = self.request('POST', '/api/casting/delete', payload)
            self.assertEqual(code, 400, payload)
        audio_path = self.root / 'artifacts' / 'casting' / session['id'] / (candidate['id'] + '.wav')
        audio_path.unlink()
        code, _, _ = self.request('GET', f"/api/casting/audio?session={session['id']}&id={candidate['id']}")
        self.assertEqual(code, 404)
        self.assertEqual(outside.read_bytes(), b'secret')

    def test_save_candidate_posts_sample_and_records_voice_id(self):
        session = self.seed_session()
        candidate = session['candidates'][1]
        calls = []
        speech_body = json.dumps({
            'ok': True, 'id': VOICE_ID, 'name': 'Баритон', 'emotion': 'anger',
            'parent_id': None, 'duration': 3.2, 'transferred': False,
        }, ensure_ascii=False).encode()

        def fake_speech(method, path, body=None, content_type=None, timeout=900):
            calls.append((method, path, json.loads(body), content_type))
            return 200, 'application/json; charset=utf-8', speech_body

        with patch.object(server, 'call_speech_service', side_effect=fake_speech):
            code, content_type, body = self.request('POST', '/api/casting/save', {
                'session': session['id'], 'id': candidate['id'], 'name': '  Баритон  '})
        self.assertEqual((code, content_type, body), (200, 'application/json; charset=utf-8', speech_body))
        self.assertEqual(len(calls), 1)
        method, path, payload, forwarded_type = calls[0]
        self.assertEqual((method, path, forwarded_type), ('POST', '/api/voice-sample', 'application/json'))
        self.assertEqual(payload, {
            'audio': base64.b64encode(WAV + bytes([1])).decode('ascii'),
            'transcript': 'Ну что, начнём.', 'name': 'Баритон', 'emotion': 'anger',
            'parent_id': None, 'transfer': True})
        stored = json.loads(self.request('GET', '/api/casting/session?id=' + session['id'])[2])
        self.assertEqual(stored['candidates'][1]['saved_voice_id'], VOICE_ID)

    def test_save_with_parent_and_transfer_flag(self):
        session = self.seed_session()
        candidate = session['candidates'][1]
        parent_id = 'p' * 32
        captured = {}

        def fake_speech(method, path, body=None, content_type=None, timeout=900):
            captured['payload'] = json.loads(body)
            return 200, 'application/json; charset=utf-8', b'{"ok":true,"id":"' + VOICE_ID.encode() + b'","name":"x"}'

        with patch.object(server, 'call_speech_service', side_effect=fake_speech):
            code, _, _ = self.request('POST', '/api/casting/save', {
                'session': session['id'], 'id': candidate['id'], 'name': 'Вариант',
                'parent_id': parent_id, 'transfer': False})
        self.assertEqual(code, 200)
        self.assertEqual(captured['payload']['parent_id'], parent_id)
        self.assertFalse(captured['payload']['transfer'])

    def test_save_errors_are_forwarded_and_validated(self):
        session = self.seed_session()
        candidate = session['candidates'][0]
        base = {'session': session['id'], 'id': candidate['id'], 'name': 'Голос'}
        error_body = b'Invalid WAV or transcript'
        with patch.object(server, 'call_speech_service', return_value=(400, 'text/html; charset=utf-8', error_body)):
            code, content_type, body = self.request('POST', '/api/casting/save', base)
        self.assertEqual((code, content_type, body), (400, 'text/html; charset=utf-8', error_body))
        stored = self.casting.get_session(session['id'])
        self.assertIsNone(stored['candidates'][0]['saved_voice_id'])

        with patch.object(server, 'call_speech_service', side_effect=server.SpeechServiceUnavailable('down')):
            code, _, body = self.request('POST', '/api/casting/save', base)
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(body), server.SPEECH_UNAVAILABLE)

        with patch.object(server, 'call_speech_service') as speech_call:
            for bad in ({'session': session['id'], 'id': 'bad', 'name': 'x'},
                        {'session': session['id'], 'id': candidate['id'], 'name': '  '},
                        {'session': session['id'], 'id': candidate['id'], 'name': 'x', 'transfer': 'yes'},
                        {'session': session['id'], 'id': candidate['id'], 'name': 'x', 'parent_id': 5}):
                code, _, _ = self.request('POST', '/api/casting/save', bad)
                self.assertEqual(code, 400, bad)
            speech_call.assert_not_called()
        code, _, _ = self.request('POST', '/api/casting/save', dict(base, id='b' * 32))
        self.assertEqual(code, 404)
        code, _, _ = self.request('POST', '/api/casting/save', dict(base, session='c' * 32))
        self.assertEqual(code, 404)

    def test_casting_page_and_assets(self):
        code, content_type, page = self.request('GET', '/casting')
        self.assertEqual((code, content_type), (200, 'text/html; charset=utf-8'))
        self.assertIn(b'id="casting-form"', page)
        self.assertIn(b'/assets/casting.js', page)
        self.assertIn('Подобрать голоса'.encode(), page)
        code, content_type, script = self.request('GET', '/assets/casting.js')
        self.assertEqual((code, content_type), (200, 'text/javascript; charset=utf-8'))
        self.assertIn('Генерация… это может занять несколько минут'.encode(), script)
        for path in ('/', '/settings'):
            _, _, html = self.request('GET', path)
            self.assertIn(b'href="/casting"', html, path)
        _, _, styles = self.request('GET', '/assets/styles.css')
        self.assertIn(b'.casting-page', styles)

    def test_cross_origin_casting_post_is_rejected(self):
        body = json.dumps({'description': DESCRIPTION, 'text': TEXT}).encode()
        code, _, _ = self.request('POST', '/api/casting/generate', raw=body, origin='https://example.com')
        self.assertEqual(code, 403)


if __name__ == '__main__':
    unittest.main()
