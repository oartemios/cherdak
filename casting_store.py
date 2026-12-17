"""Persistence for voice casting sessions and their candidate audio."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4


class CastingStore:
    def __init__(self, path, data_dir):
        self.path = Path(path)
        self.artifacts = Path(data_dir) / 'artifacts' / 'casting'

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, description TEXT NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, name TEXT NOT NULL, emotion TEXT NOT NULL, seed INTEGER NOT NULL, instruct TEXT NOT NULL, seconds REAL, similarity REAL, saved_voice_id TEXT)')
        return db

    @staticmethod
    def _candidate(row, session_id):
        identifier, name, emotion, seed, instruct, seconds, similarity, saved_voice_id = row
        return {
            'id': identifier, 'name': name, 'emotion': emotion, 'seed': seed, 'instruct': instruct,
            'seconds': seconds, 'similarity': similarity, 'saved_voice_id': saved_voice_id,
            'audio_url': f'/api/casting/audio?session={session_id}&id={identifier}',
        }

    def _session(self, db, row):
        session_id, description, text, created = row
        rows = db.execute(
            'SELECT id, name, emotion, seed, instruct, seconds, similarity, saved_voice_id '
            'FROM candidates WHERE session_id=? ORDER BY rowid', (session_id,)).fetchall()
        return {
            'id': session_id, 'description': description, 'text': text, 'created': created,
            'candidates': [self._candidate(item, session_id) for item in rows],
        }

    def create_session(self, description, text, candidates):
        session_id = uuid4().hex
        created = datetime.now(timezone.utc).isoformat()
        directory = self.artifacts / session_id
        stored = [(uuid4().hex, item) for item in candidates]
        try:
            directory.mkdir(parents=True, exist_ok=True)
            for candidate_id, item in stored:
                audio = item.get('audio')
                if audio is not None:
                    (directory / (candidate_id + '.wav')).write_bytes(audio)
            with closing(self._connect()) as db, db:
                db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?)', (session_id, description, text, created))
                for candidate_id, item in stored:
                    db.execute('INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', (
                        candidate_id, session_id, item['name'], item['emotion'], item['seed'],
                        item['instruct'], item.get('seconds'), item.get('similarity'), None))
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return self.get_session(session_id)

    def list_sessions(self):
        with closing(self._connect()) as db:
            rows = db.execute('SELECT id, description, text, created FROM sessions ORDER BY created DESC, rowid DESC').fetchall()
            return [self._session(db, row) for row in rows]

    def get_session(self, session_id):
        with closing(self._connect()) as db:
            row = db.execute('SELECT id, description, text, created FROM sessions WHERE id=?', (session_id,)).fetchone()
            return self._session(db, row) if row else None

    def delete_session(self, session_id):
        with closing(self._connect()) as db:
            exists = db.execute('SELECT 1 FROM sessions WHERE id=?', (session_id,)).fetchone()
            if not exists:
                return False
            with db:
                db.execute('DELETE FROM candidates WHERE session_id=?', (session_id,))
                db.execute('DELETE FROM sessions WHERE id=?', (session_id,))
        shutil.rmtree(self.artifacts / session_id, ignore_errors=True)
        return True

    def delete_candidate(self, session_id, candidate_id):
        with closing(self._connect()) as db:
            exists = db.execute('SELECT 1 FROM candidates WHERE id=? AND session_id=?', (candidate_id, session_id)).fetchone()
            if not exists:
                return False
            with db:
                db.execute('DELETE FROM candidates WHERE id=? AND session_id=?', (candidate_id, session_id))
        (self.artifacts / session_id / (candidate_id + '.wav')).unlink(missing_ok=True)
        return True

    def audio_path(self, session_id, candidate_id):
        with closing(self._connect()) as db:
            row = db.execute('SELECT 1 FROM candidates WHERE id=? AND session_id=?', (candidate_id, session_id)).fetchone()
        if not row:
            return None
        path = self.artifacts / session_id / (candidate_id + '.wav')
        return path if path.is_file() else None

    def read_audio(self, session_id, candidate_id):
        path = self.audio_path(session_id, candidate_id)
        return path.read_bytes() if path is not None else None

    def mark_saved(self, session_id, candidate_id, voice_id):
        with closing(self._connect()) as db, db:
            result = db.execute('UPDATE candidates SET saved_voice_id=? WHERE id=? AND session_id=?', (voice_id, candidate_id, session_id))
            return result.rowcount == 1
