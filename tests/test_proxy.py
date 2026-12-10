import json
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app_config
import config_store
import notes_store
import server


DEAD_SERVICE = 'http://127.0.0.1:1'

STATUS = {
    'generation_active': True,
    'openai_key_configured': True,
    'path_checks': {'voices_dir': True, 'qwen_tts_model': True, 'qwen_asr_model': False,
                    'piper_python': True, 'mlx_python': False, 'f5_python': True},
}


class StubSpeechService(BaseHTTPRequestHandler):
    """In-process stand-in for speech-studio; records what the proxy actually forwarded."""
    records = []
    responses = {}

    def log_message(self, format, *args):
        pass

    def reply(self, status, content_type, payload):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def handle_request(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(length) if length else b''
        type(self).records.append({'method': self.command, 'path': self.path, 'body': body,
                                   'headers': {key: value for key, value in self.headers.items()}})
        if self.path == '/api/status':
            return self.reply(200, 'application/json; charset=utf-8', json.dumps(STATUS).encode())
        status, content_type, payload = type(self).responses.get(
            self.path.split('?')[0], (200, 'application/json; charset=utf-8', b'{"ok": true}'))
        self.reply(status, content_type, payload)

    do_GET = handle_request
    do_POST = handle_request


class FakeResponse:
    status = 200
    headers = {'Content-Type': 'application/json'}

    def read(self):
        return b'{}'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ProxyTests(unittest.TestCase):
    def setUp(self):
        StubSpeechService.records = []
        StubSpeechService.responses = {}
        try:
            self.stub = ThreadingHTTPServer(('127.0.0.1', 0), StubSpeechService)
        except PermissionError:
            self.skipTest('Sandbox does not allow local sockets')
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        self.addCleanup(self.stub.server_close)
        self.addCleanup(self.stub.shutdown)
        self.stub_url = f'http://127.0.0.1:{self.stub.server_port}'

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.books = self.root / 'books'
        self.books.mkdir()
        values = app_config.default_values() | {
            'books_root': str(self.books),
            'games_root': str(self.root / 'absent-games'),
            'speech_service_url': self.stub_url,
        }
        (self.root / 'config.local.json').write_text(json.dumps(values), encoding='utf-8')
        self.settings = app_config.validate_settings(values)
        patches = [
            patch.object(server, 'BASE', self.root),
            patch.object(server, 'SETTINGS', self.settings),
            patch.object(server, 'NOTES', notes_store.NotesStore(self.root / 'notes.sqlite3')),
            patch.object(server, 'CONFIG', config_store.ConfigStore(self.root)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        try:
            self.http = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        except PermissionError:
            self.skipTest('Sandbox does not allow local sockets')
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = f'http://127.0.0.1:{self.http.server_port}'

    def request(self, method, path, body=None, content_type=None, origin=None):
        headers = {}
        if content_type:
            headers['Content-Type'] = content_type
        if origin is not None:
            headers['Origin'] = origin
        request = Request(self.url + path, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, response.headers.get('Content-Type'), response.read()
        except HTTPError as error:
            return error.code, error.headers.get('Content-Type'), error.read()

    def test_contract_lists_seventeen_endpoints(self):
        self.assertEqual(server.SPEECH_POST_ENDPOINTS, frozenset({
            '/api/speech', '/api/speech-preview', '/api/speech-job', '/api/speech-pause',
            '/api/speech-regenerate', '/api/speech-regenerate-stop', '/api/speech-reset',
            '/api/transcribe-sample', '/api/synthetic-voice-save', '/api/voice-rename', '/api/voice-sample',
        }))
        self.assertEqual(server.SPEECH_GET_ENDPOINTS, frozenset({
            '/api/speech-job', '/api/speech-part', '/api/speech-parts', '/api/speech-timeline',
            '/api/speech-latest', '/api/voices',
        }))
        self.assertEqual(len(server.SPEECH_POST_ENDPOINTS) + len(server.SPEECH_GET_ENDPOINTS), 17)

    def test_all_post_endpoints_are_forwarded(self):
        for path in sorted(server.SPEECH_POST_ENDPOINTS):
            code, _, _ = self.request('POST', path, b'{}', 'application/json')
            self.assertEqual(code, 200, path)
            self.assertEqual(StubSpeechService.records[-1]['path'], path)

    def test_all_get_endpoints_are_forwarded_with_query(self):
        for path in sorted(server.SPEECH_GET_ENDPOINTS):
            code, _, _ = self.request('GET', path + '?probe=1')
            self.assertEqual(code, 200, path)
            self.assertEqual(StubSpeechService.records[-1]['path'], path + '?probe=1')
            self.assertEqual(StubSpeechService.records[-1]['method'], 'GET')

    def test_post_forwards_method_path_query_body_and_content_type(self):
        payload = json.dumps({'id': 'abc', 'index': 2}, ensure_ascii=False).encode()
        code, content_type, body = self.request('POST', '/api/speech-regenerate?tab=main', payload,
                                                'application/json; charset=utf-8', origin=self.url)
        self.assertEqual((code, content_type), (200, 'application/json; charset=utf-8'))
        self.assertEqual(json.loads(body), {'ok': True})
        record = StubSpeechService.records[-1]
        self.assertEqual(record['method'], 'POST')
        self.assertEqual(record['path'], '/api/speech-regenerate?tab=main')
        self.assertEqual(record['body'], payload)
        self.assertEqual(record['headers'].get('Content-Type'), 'application/json; charset=utf-8')
        # The browser origin is accepted by the catalogue but never forwarded to the service.
        self.assertNotIn('Origin', record['headers'])
        self.assertEqual(record['headers'].get('Host'), self.stub_url.removeprefix('http://'))

    def test_service_status_and_body_are_returned_unchanged(self):
        expected = json.dumps({'error': 'Pause generation before editing fragments'}, ensure_ascii=False).encode()
        StubSpeechService.responses['/api/speech-pause'] = (409, 'application/json; charset=utf-8', expected)
        code, content_type, body = self.request('POST', '/api/speech-pause', b'{"id": "abc"}', 'application/json')
        self.assertEqual((code, content_type), (409, 'application/json; charset=utf-8'))
        self.assertEqual(body, expected)
        StubSpeechService.responses['/api/transcribe-sample'] = (502, 'text/plain; charset=utf-8', b'Transcription failed')
        code, content_type, body = self.request('POST', '/api/transcribe-sample', b'{}', 'application/json')
        self.assertEqual((code, content_type, body), (502, 'text/plain; charset=utf-8', b'Transcription failed'))

    def test_audio_response_keeps_content_type(self):
        audio = b'RIFF' + bytes(64)
        StubSpeechService.responses['/api/speech-preview'] = (200, 'audio/wav', audio)
        code, content_type, body = self.request('POST', '/api/speech-preview', json.dumps({'text': 'Привет'}).encode(), 'application/json')
        self.assertEqual((code, content_type, body), (200, 'audio/wav', audio))

    def test_cross_origin_speech_request_is_rejected_locally(self):
        code, _, _ = self.request('POST', '/api/speech-reset', b'{}', 'application/json', origin='https://example.com')
        self.assertEqual(code, 403)
        self.assertEqual(StubSpeechService.records, [])

    def test_unavailable_service_returns_503(self):
        with patch.object(server, 'SETTINGS', replace(self.settings, speech_service_url=DEAD_SERVICE)):
            code, content_type, body = self.request('GET', '/api/voices')
        self.assertEqual((code, content_type), (503, 'application/json; charset=utf-8'))
        self.assertEqual(json.loads(body), {'error': 'Сервис озвучки недоступен. Запустите speech-studio.'})
        self.assertEqual(StubSpeechService.records, [])

    def test_settings_take_speech_fields_from_service(self):
        code, _, body = self.request('GET', '/api/settings')
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertTrue(data['generation_active'])
        self.assertTrue(data['openai_key_configured'])
        self.assertEqual(data['path_checks'], {'books_root': True, 'games_root': False} | STATUS['path_checks'])
        self.assertEqual(data['speech_service'], {'available': True, 'url': self.stub_url})
        self.assertIn('values', data)
        self.assertIn('revision', data)
        self.assertIn('restart_required', data)

    def test_settings_fall_back_to_false_without_service(self):
        with patch.object(server, 'SETTINGS', replace(self.settings, speech_service_url=DEAD_SERVICE)):
            code, _, body = self.request('GET', '/api/settings')
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertFalse(data['generation_active'])
        self.assertFalse(data['openai_key_configured'])
        self.assertEqual(data['path_checks'], {'books_root': True, 'games_root': False,
                                               'voices_dir': False, 'qwen_tts_model': False, 'qwen_asr_model': False,
                                               'piper_python': False, 'mlx_python': False, 'f5_python': False})
        self.assertEqual(data['speech_service'], {'available': False, 'url': DEAD_SERVICE})

    def test_proxy_uses_long_read_timeout_and_drops_origin(self):
        captured = {}

        def fake_open(request, timeout=None):
            captured['timeout'] = timeout
            captured['url'] = request.full_url
            captured['headers'] = {key.lower(): value for key, value in request.header_items()}
            return FakeResponse()

        with patch.object(server.urllib.request, 'urlopen', fake_open):
            result = server.call_speech_service('POST', '/api/speech?probe=1', b'{}', 'application/json')
        self.assertEqual(result, (200, 'application/json', b'{}'))
        self.assertEqual(captured['timeout'], 900)
        self.assertEqual(captured['url'], server.SETTINGS.speech_service_url + '/api/speech?probe=1')
        self.assertEqual(captured['headers'].get('content-type'), 'application/json')
        self.assertNotIn('origin', captured['headers'])


if __name__ == '__main__':
    unittest.main()