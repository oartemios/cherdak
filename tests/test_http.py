import base64
import json
import shutil
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app_config
import config_store
import notes_store
import server


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(server.BASE / 'web', self.root / 'web')
        (self.root / 'book').mkdir()
        (self.root / 'book/chapter.md').write_text('Тестовая глава.', encoding='utf-8')
        # Point the catalogue at a dead speech service so settings never reach the network.
        values = app_config.default_values() | {'speech_service_url': 'http://127.0.0.1:1'}
        (self.root / 'config.local.json').write_text(json.dumps(values), encoding='utf-8')
        self.settings = app_config.validate_settings(values)
        patches = [
            patch.object(server, 'ROOTS', {'books': self.root}),
            patch.object(server, 'BASE', self.root),
            patch.object(server, 'SETTINGS', self.settings),
            patch.object(server, 'NOTES', notes_store.NotesStore(self.root / 'notes.sqlite3')),
            patch.object(server, 'CONFIG', config_store.ConfigStore(self.root)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        try:
            self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        except PermissionError:
            self.skipTest('Sandbox does not allow local sockets')
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = f'http://127.0.0.1:{self.http.server_port}'

    def get(self, path):
        with urlopen(self.url + path, timeout=5) as response:
            return response.status, response.headers.get_content_type(), response.read()

    def post(self, path, data, origin=None):
        headers = {'Content-Type': 'application/json'}
        if origin is not None:
            headers['Origin'] = origin
        request = Request(self.url + path, data=json.dumps(data).encode(), headers=headers)
        with urlopen(request, timeout=5) as response:
            return response.status, response.headers.get_content_type(), response.read()

    def test_png_viewing_respects_project_roots_and_file_type(self):
        image = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
        (self.root / 'book/picture.PNG').write_bytes(image)
        code, _, body = self.get('/api/browse?kind=books&path=book%2Fpicture.PNG')
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)['image'])
        code, content_type, body = self.get('/api/image?kind=books&path=book%2Fpicture.PNG')
        self.assertEqual((code, content_type), (200, 'image/png'))
        self.assertEqual(body, image)
        (self.root / 'book/fake.png').write_text('not a PNG', encoding='utf-8')
        with self.assertRaises(HTTPError) as invalid:
            self.get('/api/image?kind=books&path=book%2Ffake.png')
        self.assertEqual(invalid.exception.code, 415)
        with self.assertRaises(HTTPError) as wrong_type:
            self.get('/api/image?kind=books&path=book%2Fchapter.md')
        self.assertEqual(wrong_type.exception.code, 404)
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside) / 'external.png'; external.write_bytes(image)
            (self.root / 'book/outside.png').symlink_to(external)
            with self.assertRaises(HTTPError) as escaped:
                self.get('/api/image?kind=books&path=book%2Foutside.png')
            self.assertEqual(escaped.exception.code, 404)

    def test_web_assets_document_notes_and_save(self):
        code, content_type, html = self.get('/')
        self.assertEqual((code, content_type), (200, 'text/html'))
        self.assertIn(b'/assets/app.js', html)
        for asset in ('app.js', 'sidebar.js', 'markdown.js', 'vendor/markdown-it.mjs', 'notes.js', 'speech.js', 'settings.js', 'styles.css'):
            code, content_type, body = self.get('/assets/' + asset)
            self.assertEqual(code, 200)
            self.assertTrue(body)
        code, content_type, page = self.get('/settings')
        self.assertEqual((code, content_type), (200, 'text/html'))
        self.assertIn(b'/assets/settings.js', page)
        _, _, body = self.get('/api/settings')
        config = json.loads(body)
        self.assertFalse(config['restart_required'])
        self.assertEqual(set(config['values']), {'books_root', 'games_root', 'port', 'speech_service_url'})
        self.assertEqual(set(config['path_checks']), {'books_root', 'games_root'})
        self.assertEqual(config['speech_service'], {'available': False, 'url': 'http://127.0.0.1:1'})
        changed = dict(config['values'], port=9876)
        _, _, body = self.post('/api/settings', {'values': changed, 'revision': config['revision']})
        self.assertTrue(json.loads(body)['restart_required'])
        with self.assertRaises(HTTPError) as conflict:
            self.post('/api/settings', {'values': changed, 'revision': config['revision']})
        self.assertEqual(conflict.exception.code, 409)
        code, _, body = self.get('/api/browse?kind=books&path=book%2Fchapter.md')
        document = json.loads(body)
        self.assertEqual(document['content'], 'Тестовая глава.')
        _, _, body = self.post('/api/notes', {'action': 'create', 'kind': 'books', 'path': 'book/chapter.md', 'body': 'Заметка', 'quote': ''})
        self.assertTrue(json.loads(body)['id'])
        _, _, body = self.get('/api/notes?kind=books&path=book%2Fchapter.md')
        self.assertEqual(json.loads(body)[0]['body'], 'Заметка')
        file = self.root / 'book/chapter.md'
        file.write_text('Внешняя правка.', encoding='utf-8')
        with self.assertRaises(HTTPError) as error:
            self.post('/api/save', {'kind': 'books', 'path': 'book/chapter.md', 'content': 'Новая версия', 'source_hash': document['source_hash']})
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(file.read_text(encoding='utf-8'), 'Внешняя правка.')
        with self.assertRaises(HTTPError) as forbidden:
            self.post('/api/save', {'kind': 'books', 'path': 'book/chapter.md', 'content': 'Чужое', 'source_hash': document['source_hash']}, 'https://example.com')
        self.assertEqual(forbidden.exception.code, 403)
        self.assertEqual(file.read_text(encoding='utf-8'), 'Внешняя правка.')


if __name__ == '__main__':
    unittest.main()