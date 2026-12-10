import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app_config
import server


class ConfigTests(unittest.TestCase):
    def test_defaults_preserve_current_locations(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = app_config.load_settings(Path(folder) / 'absent.json')
        self.assertEqual(settings.books_root, Path.home() / 'Documents/stories/books')
        self.assertEqual(settings.games_root, (Path.home() / 'Development/games').resolve())
        self.assertEqual(settings.qwen_tts_model, app_config.BASE / 'models/qwen3-tts-0.6b')
        self.assertEqual(settings.port, 8765)
        self.assertEqual(settings.piper_python, app_config.BASE / '.piper-env/bin/python')
        self.assertEqual(settings.mlx_python, app_config.BASE / '.clone-env/bin/python')
        self.assertEqual(settings.speech_service_url, 'http://127.0.0.1:8766')

    def test_overrides_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'config.json'
            config.write_text(json.dumps({'games_root': '/tmp/example-games', 'port': 9000}))
            settings = app_config.load_settings(config)
            self.assertEqual(settings.games_root, Path('/tmp/example-games'))
            self.assertEqual(settings.port, 9000)
            for value in ({'port': 0}, {'port': True}, {'unexpected': 1}, {'qwen_timeout': -1}):
                config.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    app_config.load_settings(config)

    def test_speech_service_url_is_normalized_and_validated(self):
        self.assertEqual(app_config.validate_settings({'speech_service_url': 'http://192.168.0.2:8766/'}).speech_service_url,
                         'http://192.168.0.2:8766')
        self.assertEqual(app_config.validate_settings({}).speech_service_url, 'http://127.0.0.1:8766')
        for value in ('', '   ', '127.0.0.1:8766', 'ftp://127.0.0.1:8766', 'http://', '/', None, 8766):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app_config.validate_settings({'speech_service_url': value})


class HandlerHarness(server.Handler):
    def __init__(self, body, origin=None):
        self.headers = {'Content-Length': str(len(body))}
        if origin is not None:
            self.headers['Origin'] = origin
        self.path = '/api/save'
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.server = type('Server', (), {'server_port': 8765})()
        self.status = None

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def send_error(self, code, message=None):
        self.status = code


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'project').mkdir()
        self.file = self.root / 'project/chapter.md'
        self.file.write_text('Оригинал', encoding='utf-8')
        os.chmod(self.file, 0o640)
        self.roots = patch.object(server, 'ROOTS', {'books': self.root})
        self.roots.start()
        self.addCleanup(self.roots.stop)
        self.addCleanup(self.temp.cleanup)

    def request(self, content, digest, origin=None):
        body = json.dumps({'kind': 'books', 'path': 'project/chapter.md', 'content': content, 'source_hash': digest}).encode()
        handler = HandlerHarness(body, origin)
        handler.do_POST()
        return handler.status

    def test_save_rejects_conflict_and_keeps_original(self):
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.file.write_text('Новое извне', encoding='utf-8')
        self.assertEqual(self.request('Редактор', digest), 409)
        self.assertEqual(self.file.read_text(encoding='utf-8'), 'Новое извне')

    def test_save_is_atomic_and_keeps_mode(self):
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.assertEqual(self.request('Изменено', digest), 200)
        self.assertEqual(self.file.read_text(encoding='utf-8'), 'Изменено')
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.file.parent.glob('.catalog-save-*')), [])

    def test_cross_origin_post_is_rejected(self):
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.assertEqual(self.request('Злоумышленник', digest, 'https://example.com'), 403)
        self.assertEqual(self.file.read_text(encoding='utf-8'), 'Оригинал')


class NotesTests(unittest.TestCase):
    def test_notes_are_scoped_and_survive_reopening(self):
        from notes_store import NotesStore
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'notes.sqlite3'
            notes = NotesStore(path)
            item = notes.create('books', 'one.md', 'Заметка', 'Цитата')
            self.assertEqual(NotesStore(path).list('books', 'one.md')[0]['quote'], 'Цитата')
            self.assertFalse(notes.update('books', 'other.md', item['id'], 'Чужое'))
            self.assertTrue(notes.update('books', 'one.md', item['id'], 'Новая'))
            self.assertEqual(notes.list('books', 'one.md')[0]['body'], 'Новая')
            self.assertTrue(notes.delete('books', 'one.md', item['id']))
            self.assertEqual(notes.list('books', 'one.md'), [])


class CatalogPathTests(unittest.TestCase):
    def test_note_paths_stay_inside_project_roots(self):
        from catalog_paths import valid_note_path
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'book').mkdir()
            (root / 'book/chapter.md').write_text('Текст', encoding='utf-8')
            (root / 'book/picture.png').write_bytes(b'png')
            roots = {'books': root}
            self.assertTrue(valid_note_path(roots, 'books', 'book/chapter.md'))
            self.assertFalse(valid_note_path(roots, 'books', 'book/picture.png'))
            self.assertFalse(valid_note_path(roots, 'books', '../chapter.md'))
            self.assertFalse(valid_note_path(roots, 'games', 'book/chapter.md'))
            self.assertFalse(valid_note_path(roots, 'books', ''))


if __name__ == '__main__':
    unittest.main()