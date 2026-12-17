from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import base64
import binascii
import json
import os
import urllib.request
import urllib.error
import tempfile
import hashlib
import re
import sqlite3
import stat
import shutil
from app_config import BASE, SETTINGS, validate_settings
from catalog_paths import valid_note_path as validate_note_path
from notes_store import NotesStore
from casting_store import CastingStore
from config_store import ConfigStore, ConfigurationConflict

ROOTS = {'books': SETTINGS.books_root, 'games': SETTINGS.games_root}

NOTES = NotesStore(BASE / '.notes.sqlite3')
CONFIG = ConfigStore(BASE)
CASTING = CastingStore(BASE / '.casting.sqlite3', BASE)

# Speech generation lives in the separate speech-studio service; the catalogue only proxies it.
SPEECH_POST_ENDPOINTS = frozenset((
    '/api/speech', '/api/speech-preview', '/api/speech-job', '/api/speech-pause',
    '/api/speech-regenerate', '/api/speech-regenerate-stop', '/api/speech-reset',
    '/api/transcribe-sample', '/api/synthetic-voice-save', '/api/voice-rename', '/api/voice-sample',
    '/api/voice-casting',
))
SPEECH_GET_ENDPOINTS = frozenset((
    '/api/speech-job', '/api/speech-part', '/api/speech-parts', '/api/speech-timeline',
    '/api/speech-latest', '/api/voices',
))
SPEECH_TIMEOUT = 900
SPEECH_STATUS_TIMEOUT = 2
SPEECH_UNAVAILABLE = {'error': 'Сервис озвучки недоступен. Запустите speech-studio.'}


class SpeechServiceUnavailable(Exception):
    pass


def call_speech_service(method, path, body=None, content_type=None, timeout=SPEECH_TIMEOUT):
    """Forward the request to speech-studio and return its status, content type and body."""
    headers = {}
    if content_type:
        headers['Content-Type'] = content_type
    # Origin and Host are never forwarded: the service accepts only its own origin.
    request = urllib.request.Request(SETTINGS.speech_service_url + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers.get('Content-Type'), response.read()
    except urllib.error.HTTPError as error:
        try:
            payload = error.read()
        except OSError:
            payload = b''
        return error.code, error.headers.get('Content-Type') if error.headers else None, payload
    except (urllib.error.URLError, OSError) as error:
        raise SpeechServiceUnavailable(str(error)) from error


def speech_status(timeout=SPEECH_STATUS_TIMEOUT):
    """Return the service status document, or None when the service is unavailable."""
    try:
        status, _, payload = call_speech_service('GET', '/api/status', timeout=timeout)
    except SpeechServiceUnavailable:
        return None
    if status != 200:
        return None
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def valid_note_path(kind, path):
    return validate_note_path(ROOTS, kind, path)


CASTING_EMOTIONS = ('neutral', 'joy', 'anxiety', 'anger', 'whisper')
CASTING_BODY_LIMIT = 10_000
HEX32 = re.compile(r'[0-9a-f]{32}')


def validate_casting_request(data):
    """Validate a casting request according to the contract and return normalized fields."""
    if not isinstance(data, dict):
        raise ValueError('Некорректный запрос.')
    description = data.get('description')
    if not isinstance(description, str):
        raise ValueError('Описание должно быть строкой.')
    description = description.strip()
    if not 10 <= len(description) <= 1000:
        raise ValueError('Описание должно содержать от 10 до 1000 символов.')
    text = data.get('text')
    if not isinstance(text, str):
        raise ValueError('Текст должен быть строкой.')
    text = text.strip()
    if not 1 <= len(text) <= 300:
        raise ValueError('Текст должен содержать от 1 до 300 символов.')
    emotions = data.get('emotions', ['neutral'])
    if not isinstance(emotions, list) or not 1 <= len(emotions) <= 5:
        raise ValueError('Нужно выбрать от 1 до 5 эмоций.')
    if any(not isinstance(item, str) or item not in CASTING_EMOTIONS for item in emotions):
        raise ValueError('Неизвестная эмоция.')
    if len(set(emotions)) != len(emotions):
        raise ValueError('Эмоции не должны повторяться.')
    seeds = data.get('seeds', [42])
    if not isinstance(seeds, list) or not 1 <= len(seeds) <= 4:
        raise ValueError('Нужно указать от 1 до 4 сидов.')
    for seed in seeds:
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2147483647:
            raise ValueError('Сиды должны быть целыми числами от 0 до 2147483647.')
    if len(set(seeds)) != len(seeds):
        raise ValueError('Сиды не должны повторяться.')
    similarity = data.get('similarity', False)
    if not isinstance(similarity, bool):
        raise ValueError('Параметр similarity должен быть булевым.')
    if len(emotions) * len(seeds) > 12:
        raise ValueError('Слишком много кандидатов: не более 12.')
    return {'description': description, 'text': text, 'emotions': emotions, 'seeds': seeds, 'similarity': similarity}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, value, status=200):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type', 'application/json; charset=utf-8'); self.end_headers(); self.wfile.write(data)
    def settings_state(self):
        result = CONFIG.read(SETTINGS)
        status = speech_status()
        result['generation_active'] = bool(status.get('generation_active')) if status else False
        result['openai_key_configured'] = bool(status.get('openai_key_configured')) if status else False
        configured = validate_settings(result['values'])
        result['path_checks'] = {'books_root': configured.books_root.is_dir(), 'games_root': configured.games_root.is_dir()}
        result['speech_service'] = {'available': status is not None, 'url': SETTINGS.speech_service_url}
        return result
    def proxy_speech(self):
        body = None
        content_type = None
        if self.command == 'POST':
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                return self.send_error(400)
            if length < 0: return self.send_error(400)
            body = self.rfile.read(length) if length else b''
            content_type = self.headers.get('Content-Type')
        try:
            status, response_type, payload = call_speech_service(self.command, self.path, body, content_type)
        except SpeechServiceUnavailable:
            return self.send_json(SPEECH_UNAVAILABLE, 503)
        self.send_response(status)
        if response_type: self.send_header('Content-Type', response_type)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers(); self.wfile.write(payload)
    def read_json_body(self, limit):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise ValueError('Некорректный размер запроса.')
        if length <= 0 or length > limit:
            # Drain modest oversized bodies so the client receives the 400 instead of a connection reset.
            if 0 < length <= 1_000_000:
                self.rfile.read(length)
            raise ValueError('Некорректный размер запроса.')
        return json.loads(self.rfile.read(length))
    def forward_speech_response(self, status, content_type, payload):
        self.send_response(status)
        if content_type: self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers(); self.wfile.write(payload)
    def casting_generate(self):
        try:
            request = validate_casting_request(self.read_json_body(CASTING_BODY_LIMIT))
        except (ValueError, TypeError, UnicodeError) as exc:
            return self.send_json({'error': str(exc)}, 400)
        body = json.dumps(request, ensure_ascii=False).encode()
        try:
            status, content_type, payload = call_speech_service('POST', '/api/voice-casting', body, 'application/json')
        except SpeechServiceUnavailable:
            return self.send_json(SPEECH_UNAVAILABLE, 503)
        if status != 200:
            return self.forward_speech_response(status, content_type, payload)
        try:
            result = json.loads(payload)
            if not isinstance(result, dict) or not isinstance(result.get('candidates'), list):
                raise ValueError
            candidates = []
            for item in result['candidates']:
                if not isinstance(item, dict):
                    raise ValueError
                candidates.append({
                    'name': item['name'], 'emotion': item['emotion'], 'seed': item['seed'],
                    'instruct': item['instruct'], 'seconds': item['seconds'],
                    'similarity': item.get('similarity'),
                    'audio': base64.b64decode(item.get('audio'), validate=True),
                })
            session = CASTING.create_session(
                result.get('description', request['description']),
                result.get('text', request['text']), candidates)
        except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, OSError, sqlite3.Error):
            return self.send_json({'error': 'Некорректный ответ сервиса озвучки.'}, 502)
        self.send_json(session)
    def casting_delete(self):
        try:
            data = self.read_json_body(CASTING_BODY_LIMIT)
            if not isinstance(data, dict):
                raise ValueError('Некорректный запрос.')
            session_id = data.get('session')
            candidate_id = data.get('id')
            if not isinstance(session_id, str) or not HEX32.fullmatch(session_id):
                raise ValueError('Некорректный идентификатор сессии.')
            if candidate_id is not None and (not isinstance(candidate_id, str) or not HEX32.fullmatch(candidate_id)):
                raise ValueError('Некорректный идентификатор кандидата.')
        except (ValueError, TypeError, UnicodeError) as exc:
            return self.send_json({'error': str(exc)}, 400)
        try:
            changed = CASTING.delete_candidate(session_id, candidate_id) if candidate_id is not None else CASTING.delete_session(session_id)
        except (OSError, sqlite3.Error):
            return self.send_json({'error': 'Не удалось удалить запись.'}, 500)
        if not changed:
            return self.send_json({'error': 'Запись не найдена.'}, 404)
        self.send_json({'ok': True})
    def casting_save(self):
        try:
            data = self.read_json_body(CASTING_BODY_LIMIT)
            if not isinstance(data, dict):
                raise ValueError('Некорректный запрос.')
            session_id = data.get('session')
            candidate_id = data.get('id')
            if not isinstance(session_id, str) or not HEX32.fullmatch(session_id):
                raise ValueError('Некорректный идентификатор сессии.')
            if not isinstance(candidate_id, str) or not HEX32.fullmatch(candidate_id):
                raise ValueError('Некорректный идентификатор кандидата.')
            name = data.get('name')
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                raise ValueError('Укажите название голоса.')
            parent_id = data.get('parent_id')
            if parent_id is not None and (not isinstance(parent_id, str) or not 1 <= len(parent_id) <= 64):
                raise ValueError('Некорректный родительский голос.')
            transfer = data.get('transfer', True)
            if not isinstance(transfer, bool):
                raise ValueError('Параметр transfer должен быть булевым.')
        except (ValueError, TypeError, UnicodeError) as exc:
            return self.send_json({'error': str(exc)}, 400)
        try:
            session = CASTING.get_session(session_id)
            candidate = next((item for item in session['candidates'] if item['id'] == candidate_id), None) if session else None
            audio = CASTING.read_audio(session_id, candidate_id) if candidate else None
        except (OSError, sqlite3.Error):
            return self.send_json({'error': 'Не удалось прочитать сессию.'}, 500)
        if not session or not candidate:
            return self.send_json({'error': 'Кандидат не найден.'}, 404)
        if audio is None:
            return self.send_json({'error': 'Аудиофайл кандидата не найден.'}, 404)
        payload = {
            'audio': base64.b64encode(audio).decode('ascii'), 'transcript': session['text'],
            'name': name.strip(), 'emotion': candidate['emotion'],
            'parent_id': parent_id or None, 'transfer': transfer,
        }
        try:
            status, content_type, body = call_speech_service('POST', '/api/voice-sample', json.dumps(payload, ensure_ascii=False).encode(), 'application/json')
        except SpeechServiceUnavailable:
            return self.send_json(SPEECH_UNAVAILABLE, 503)
        if status != 200:
            return self.forward_speech_response(status, content_type, body)
        try:
            result = json.loads(body)
        except (ValueError, UnicodeError):
            return self.send_json({'error': 'Некорректный ответ сервиса озвучки.'}, 502)
        if isinstance(result, dict) and isinstance(result.get('id'), str):
            try:
                CASTING.mark_saved(session_id, candidate_id, result['id'])
            except (OSError, sqlite3.Error):
                pass
        self.forward_speech_response(status, content_type, body)
    def do_POST(self):
        if self.headers.get('Origin') not in (None, f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'):
            return self.send_error(403)
        route = urlparse(self.path).path
        if route in SPEECH_POST_ENDPOINTS:
            return self.proxy_speech()
        if route == '/api/casting/generate': return self.casting_generate()
        if route == '/api/casting/delete': return self.casting_delete()
        if route == '/api/casting/save': return self.casting_save()
        if self.path == '/api/settings':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length <= 0 or length > 50000: return self.send_json({'error': 'Некорректный размер запроса.'}, 400)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict): return self.send_json({'error': 'Некорректные настройки.'}, 400)
                CONFIG.save(data.get('values'), data.get('revision'))
                return self.send_json(self.settings_state())
            except ConfigurationConflict as exc: return self.send_json({'error': str(exc)}, 409)
            except (ValueError, TypeError, OSError) as exc: return self.send_json({'error': str(exc)}, 400)
        if self.path == '/api/notes':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length <= 0 or length > 30000: return self.send_error(413)
                data = json.loads(self.rfile.read(length)); kind = data.get('kind'); path = data.get('path'); action = data.get('action')
                if not valid_note_path(kind, path): return self.send_error(400)
                if action == 'create':
                    body = data.get('body'); quote = data.get('quote', '')
                    if not isinstance(body, str) or not body.strip() or len(body) > 5000 or not isinstance(quote, str) or len(quote) > 1000: return self.send_error(400)
                    return self.send_json(NOTES.create(kind, path, body.strip(), quote.strip()))
                if action in ('delete', 'update'):
                    identifier = data.get('id')
                    if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier): return self.send_error(400)
                    if action == 'delete': changed = NOTES.delete(kind, path, identifier)
                    else:
                        body = data.get('body')
                        if not isinstance(body, str) or not body.strip() or len(body) > 5000: return self.send_error(400)
                        changed = NOTES.update(kind, path, identifier, body.strip())
                    if not changed: return self.send_error(404)
                    return self.send_json({'ok': True})
                return self.send_error(400)
            except (ValueError, OSError, TypeError, sqlite3.Error): return self.send_error(400)
        if self.path == '/api/tags':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length <= 0 or length > 100000: return self.send_error(413)
                data = json.loads(self.rfile.read(length))
                if data.get('kind') not in ROOTS or not isinstance(data.get('name'), str) or not isinstance(data.get('tags'), list) or not all(isinstance(t, str) and len(t) <= 60 for t in data['tags']): return self.send_error(400)
                file = Path(__file__).parent / 'tags.json'
                tags = json.loads(file.read_text(encoding='utf-8')) if file.exists() else {}
                tags[data['kind'] + ':' + data['name']] = data['tags']
                file.write_text(json.dumps(tags, ensure_ascii=False, indent=2), encoding='utf-8')
                return self.send_json({'ok': True})
            except (ValueError, OSError, TypeError): return self.send_error(400)
        if self.path != '/api/save': return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > 2_000_000: return self.send_error(413)
            data = json.loads(self.rfile.read(length))
            root = ROOTS.get(data.get('kind'))
            if not root: return self.send_error(400)
            root = root.resolve()
            target = (root / data.get('path', '')).resolve()
            if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in ('.md', '.markdown') or not isinstance(data.get('content'), str): return self.send_error(400)
            expected = data.get('source_hash')
            if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected): return self.send_error(400, 'File revision is required')
            current = target.read_bytes()
            if hashlib.sha256(current).hexdigest() != expected: return self.send_error(409, 'File changed since it was opened')
            encoded = data['content'].encode('utf-8')
            mode = stat.S_IMODE(target.stat().st_mode)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.catalog-save-', delete=False) as handle:
                    temporary = Path(handle.name); handle.write(encoded); handle.flush(); os.fsync(handle.fileno())
                os.chmod(temporary, mode)
                # Recheck immediately before replacing to avoid overwriting a newer edit.
                if hashlib.sha256(target.read_bytes()).hexdigest() != expected: return self.send_error(409, 'File changed since it was opened')
                os.replace(temporary, target); temporary = None
            finally:
                if temporary is not None: temporary.unlink(missing_ok=True)
            self.send_json({'ok': True, 'source_hash': hashlib.sha256(encoded).hexdigest()})
        except (ValueError, OSError, TypeError): self.send_error(400)
    def do_GET(self):
        url = urlparse(self.path)
        if url.path in SPEECH_GET_ENDPOINTS:
            return self.proxy_speech()
        if url.path == '/api/casting/sessions':
            try:
                return self.send_json({'sessions': CASTING.list_sessions()})
            except (OSError, sqlite3.Error):
                return self.send_json({'error': 'Не удалось прочитать сессии.'}, 500)
        if url.path == '/api/casting/session':
            q = parse_qs(url.query); session_id = q.get('id', [''])[0]
            if not HEX32.fullmatch(session_id):
                return self.send_json({'error': 'Некорректный идентификатор сессии.'}, 400)
            try:
                session = CASTING.get_session(session_id)
            except (OSError, sqlite3.Error):
                return self.send_json({'error': 'Не удалось прочитать сессию.'}, 500)
            if not session:
                return self.send_json({'error': 'Сессия не найдена.'}, 404)
            return self.send_json(session)
        if url.path == '/api/casting/audio':
            q = parse_qs(url.query); session_id = q.get('session', [''])[0]; candidate_id = q.get('id', [''])[0]
            if not HEX32.fullmatch(session_id) or not HEX32.fullmatch(candidate_id):
                return self.send_json({'error': 'Некорректный идентификатор файла.'}, 400)
            try:
                path = CASTING.audio_path(session_id, candidate_id)
                data = path.read_bytes() if path is not None else None
            except (OSError, sqlite3.Error):
                data = None
            if data is None:
                return self.send_json({'error': 'Аудиофайл не найден.'}, 404)
            self.send_response(200); self.send_header('Content-Type', 'audio/wav'); self.send_header('Content-Length', str(len(data))); self.send_header('X-Content-Type-Options', 'nosniff'); self.send_header('Cache-Control', 'no-store'); self.end_headers(); self.wfile.write(data)
            return
        if url.path == '/api/settings':
            try:
                return self.send_json(self.settings_state())
            except (ValueError, OSError) as exc: return self.send_json({'error': str(exc)}, 500)
        if url.path == '/api/notes':
            try:
                q = parse_qs(url.query); kind = q.get('kind', [''])[0]; path = q.get('path', [''])[0]
                if not valid_note_path(kind, path): return self.send_error(400)
                return self.send_json(NOTES.list(kind, path))
            except (OSError, sqlite3.Error): return self.send_error(500)
        if url.path == '/api/search':
            q = parse_qs(url.query); term = q.get('q', [''])[0].strip().casefold(); kind_filter = q.get('kind', ['all'])[0]
            if not term or len(term) > 200 or kind_filter not in ('all', 'books', 'games'): return self.send_error(400)
            results = []
            for kind, root in ROOTS.items():
                if kind_filter != 'all' and kind != kind_filter: continue
                root = root.resolve()
                if not root.is_dir(): continue
                for directory, dirs, files in os.walk(root, followlinks=False):
                    dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (Path(directory) / d).is_symlink())
                    for name in sorted(files):
                        file = Path(directory) / name
                        if name.startswith('.') or file.is_symlink() or file.suffix.lower() not in ('.md', '.markdown') or len(file.relative_to(root).parts) < 2: continue
                        try:
                            if file.stat().st_size > 2_000_000: continue
                            lines = file.read_text(encoding='utf-8').splitlines()
                        except (OSError, UnicodeError): continue
                        for number, line in enumerate(lines, 1):
                            if term in line.casefold():
                                results.append({'kind': kind, 'path': str(file.relative_to(root)), 'line': number, 'snippet': line.strip()[:300]})
                                if len(results) >= 200: return self.send_json({'results': results, 'truncated': True})
            return self.send_json({'results': results, 'truncated': False})
        if url.path == '/api/projects':
            projects = []
            for kind, root in ROOTS.items():
                for p in root.iterdir():
                    if not p.is_dir() or p.name.startswith('.') or p == Path(__file__).resolve().parent: continue
                    projects.append({'name': p.name, 'kind': kind, 'modified': p.stat().st_mtime})
            tagfile = Path(__file__).parent / 'tags.json'
            tags = json.loads(tagfile.read_text(encoding='utf-8')) if tagfile.exists() else {}
            for project in projects: project['tags'] = tags.get(project['kind'] + ':' + project['name'], [])
            self.send_json(projects)
        elif url.path == '/api/resolve':
            q = parse_qs(url.query); root = ROOTS.get(q.get('kind', [''])[0]); current = q.get('path', [''])[0]; link = q.get('link', [''])[0].split('#', 1)[0].strip()
            if not root or not current or not link: return self.send_error(400)
            root = root.resolve(); project_name = current.split('/')[0]; project = (root / project_name).resolve()
            if not project.is_relative_to(root) or not project.is_dir(): return self.send_error(404)
            candidates = []
            for base in ((root / current).parent, project):
                for suffix in ('', '.md', '.markdown'):
                    candidate = (base / (link + suffix)).resolve()
                    if candidate.is_relative_to(project) and candidate.is_file(): candidates.append(candidate)
            if not candidates and '/' not in link and '\\' not in link:
                for candidate in project.rglob('*'):
                    if candidate.is_file() and candidate.resolve().is_relative_to(project) and (candidate.name.casefold() == link.casefold() or candidate.stem.casefold() == link.casefold() and candidate.suffix.lower() in ('.md', '.markdown')): candidates.append(candidate.resolve())
            if not candidates: return self.send_error(404)
            self.send_json({'path': str(candidates[0].relative_to(root))})
        elif url.path == '/api/image':
            q = parse_qs(url.query); root = ROOTS.get(q.get('kind', [''])[0]); relative = q.get('path', [''])[0]
            if not root or not relative: return self.send_error(400)
            root = root.resolve(); target = (root / relative).resolve()
            if not target.is_relative_to(root) or target == root or target.suffix.lower() != '.png' or not target.is_file(): return self.send_error(404)
            try:
                with target.open('rb') as image:
                    if image.read(8) != b'\x89PNG\r\n\x1a\n': return self.send_error(415, 'Invalid PNG file')
                    image.seek(0); size = os.fstat(image.fileno()).st_size
                    self.send_response(200); self.send_header('Content-Type', 'image/png'); self.send_header('Content-Length', str(size)); self.send_header('X-Content-Type-Options', 'nosniff'); self.send_header('Cache-Control', 'no-store'); self.end_headers()
                    shutil.copyfileobj(image, self.wfile)
            except OSError: return self.send_error(404)
        elif url.path == '/api/browse':
            q = parse_qs(url.query); root = ROOTS.get(q.get('kind', [''])[0]); relative = q.get('path', [''])[0]
            if not root: return self.send_error(400)
            root = root.resolve(); target = (root / relative).resolve()
            if not target.is_relative_to(root) or target == root or not target.exists(): return self.send_error(404)
            try:
                if target.is_dir():
                    entries = [{'name': p.name, 'directory': p.is_dir()} for p in target.iterdir() if not p.name.startswith('.') and p.resolve().is_relative_to(root)]
                    self.send_json({'directory': True, 'entries': sorted(entries, key=lambda x: (not x['directory'], x['name'].casefold()))})
                else:
                    if target.suffix.lower() == '.png': return self.send_json({'directory': False, 'image': True})
                    if target.stat().st_size > 2_000_000: return self.send_error(413)
                    raw = target.read_bytes()
                    self.send_json({'directory': False, 'content': raw.decode('utf-8'), 'source_hash': hashlib.sha256(raw).hexdigest()})
            except (OSError, UnicodeError): self.send_error(415, 'Cannot display this file')
        elif url.path in ('/assets/app.js', '/assets/styles.css', '/assets/sidebar.js', '/assets/markdown.js', '/assets/vendor/markdown-it.mjs', '/assets/canvas.js', '/assets/notes.js', '/assets/speech.js', '/assets/settings.js', '/assets/casting.js'):
            asset = {'/assets/app.js': ('app.js', 'text/javascript; charset=utf-8'), '/assets/styles.css': ('styles.css', 'text/css; charset=utf-8'), '/assets/sidebar.js': ('sidebar.js', 'text/javascript; charset=utf-8'), '/assets/vendor/markdown-it.mjs': ('vendor/markdown-it.mjs', 'text/javascript; charset=utf-8'), '/assets/markdown.js': ('markdown.js', 'text/javascript; charset=utf-8'), '/assets/canvas.js': ('canvas.js', 'text/javascript; charset=utf-8'), '/assets/notes.js': ('notes.js', 'text/javascript; charset=utf-8'), '/assets/speech.js': ('speech.js', 'text/javascript; charset=utf-8'), '/assets/settings.js': ('settings.js', 'text/javascript; charset=utf-8'), '/assets/casting.js': ('casting.js', 'text/javascript; charset=utf-8')}[url.path]
            data = (BASE / 'web' / asset[0]).read_bytes()
            self.send_response(200); self.send_header('Content-Type', asset[1]); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        elif url.path == '/settings':
            data = (BASE / 'web' / 'settings.html').read_bytes()
            self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        elif url.path == '/casting':
            data = (BASE / 'web' / 'casting.html').read_bytes()
            self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        elif url.path in ('/', '/project'):
            data = (BASE / 'web' / 'index.html').read_bytes()
            self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.end_headers(); self.wfile.write(data)
        else: self.send_error(404)
if __name__ == '__main__':
    print(f'Каталог: http://127.0.0.1:{SETTINGS.port}', flush=True)
    server = ThreadingHTTPServer(('127.0.0.1', SETTINGS.port), Handler)
    server.serve_forever()
