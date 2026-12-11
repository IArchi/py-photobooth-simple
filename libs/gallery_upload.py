"""Durable, resumable JPEG uploads. Network operations never run on the UI thread."""

import hashlib
import logging
import random
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image


class UploadError(Exception):
    def __init__(self, status, code, retry_after=0):
        super().__init__(f'Gallery API: HTTP {status}, {code}')
        self.status = status
        self.code = code
        self.retry_after = retry_after


class GalleryUpload:
    def __init__(self, directory, api_url, api_key, session=None):
        self.directory = Path(directory)
        self.api_url = api_url.strip()
        self.api_key = api_key.strip()
        parsed = urlsplit(self.api_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.query
                or parsed.fragment or parsed.username or parsed.password):
            raise ValueError('Gallery API_URL must be a direct HTTPS URL without query or credentials')
        if not self.api_key:
            raise ValueError('Gallery API_KEY is required')
        self._session = session or requests.Session()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._suspended = False
        # Keep photo identities and pending transfers when an operator rotates the key.
        self._gallery = hashlib.sha256(self.api_url.encode()).hexdigest()
        self._db = sqlite3.connect(str(self.directory.parent / '.gallery-uploads.sqlite3'),
                                   check_same_thread=False)
        self._db.execute('PRAGMA synchronous=FULL')
        self._db.row_factory = sqlite3.Row
        self._db.execute('''CREATE TABLE IF NOT EXISTS uploads (
            gallery TEXT NOT NULL, path TEXT NOT NULL, client_id TEXT NOT NULL,
            size INTEGER, sha256 TEXT, upload_id TEXT, photo_url TEXT,
            status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0, error TEXT,
            integrity_retries INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (gallery, path))''')
        self._db.commit()

    def start(self):
        self._thread = threading.Thread(target=self._run, name='gallery-upload', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=1)

    def enqueue(self, path):
        path = str(Path(path).resolve())
        with self._lock, self._db:
            self._db.execute('INSERT OR IGNORE INTO uploads (gallery, path, client_id) VALUES (?, ?, ?)',
                             (self._gallery, path, str(uuid.uuid4())))
        self._wake.set()

    def photo_url(self, path):
        if not path:
            return None
        with self._lock:
            row = self._db.execute('SELECT photo_url, status FROM uploads WHERE gallery=? AND path=?',
                                   (self._gallery, str(Path(path).resolve()))).fetchone()
        return row['photo_url'] if row and row['status'] in {'uploading', 'completed'} else None

    def _update(self, job, **values):
        with self._lock, self._db:
            self._db.execute(f'UPDATE uploads SET {", ".join(f"{key}=?" for key in values)} '
                             'WHERE gallery=? AND path=?',
                             (*values.values(), self._gallery, job['path']))

    @staticmethod
    def _metadata(path):
        size = Path(path).stat().st_size
        if not 0 < size <= 20 * 1024 * 1024:
            raise ValueError('JPEG exceeds the 20 MiB limit or is empty')
        try:
            with Image.open(path) as image:
                if image.format != 'JPEG' or image.width * image.height > 100_000_000:
                    raise ValueError('Expected a JPEG of at most 100 megapixels')
                image.verify()
        except Image.DecompressionBombError as exc:
            raise ValueError('JPEG exceeds the pixel limit') from exc
        digest = hashlib.sha256()
        with open(path, 'rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        return size, digest.hexdigest()

    @staticmethod
    def _retry_after(value):
        try:
            return max(0, float(value))
        except (TypeError, ValueError):
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return 0

    def _request(self, method, job, *, initialize=False, complete=False, data=None, offset=None):
        params = None if initialize else {'upload_id': job['upload_id']}
        if complete:
            params['action'] = 'complete'
        headers = {'Authorization': f'Bearer {self.api_key}'}
        kwargs = {}
        if initialize:
            headers['Content-Type'] = 'application/json'
            kwargs['json'] = {key: job[key] for key in ('client_id', 'size', 'sha256')}
        elif method in {'PUT', 'POST'}:
            headers['Content-Type'] = 'application/octet-stream'
            kwargs['data'] = data if data is not None else b''
            headers['Content-Length'] = str(len(kwargs['data']))
        if offset is not None:
            headers['Upload-Offset'] = str(offset)
        response = self._session.request(method, self.api_url, params=params, headers=headers,
                                         timeout=(15, 180), allow_redirects=False, **kwargs)
        try:
            retry_after = self._retry_after(response.headers.get('Retry-After'))
            try:
                result = response.json()
            except ValueError:
                # Preserve HTTP auth/throttle semantics even for proxy HTML errors.
                if response.status_code >= 300:
                    raise UploadError(response.status_code, 'non_json_response', retry_after)
                raise UploadError(502, 'non_json_response')
            if not isinstance(result, dict):
                raise UploadError(502, 'invalid_response')
            if not 200 <= response.status_code < 300:
                raise UploadError(response.status_code, result.get('error', 'http_error'), retry_after)
            return result
        finally:
            response.close()

    def _accept(self, job, result):
        # Never act on malformed offsets or a response for a different file.
        offset = result.get('offset')
        chunk_size = result.get('chunk_size')
        url = urlsplit(str(result.get('photo_url', '')))
        if (type(offset) is not int or not 0 <= offset <= job['size']
                or type(chunk_size) is not int or chunk_size <= 0
                or result.get('client_id') != job['client_id']
                or result.get('size') != job['size'] or result.get('sha256') != job['sha256']
                or not isinstance(result.get('upload_id'), str) or not result['upload_id']
                or (job['upload_id'] and result['upload_id'] != job['upload_id'])
                or result.get('status') not in {'uploading', 'completed'}
                or (result.get('status') == 'completed' and offset != job['size'])
                or url.scheme != 'https' or not url.hostname or url.username or url.password):
            raise UploadError(502, 'invalid_response')
        self._update(job, upload_id=result['upload_id'], photo_url=result['photo_url'],
                     status=result['status'])
        return result

    def _step(self, job):
        if not Path(job['path']).is_file():
            self._update(job, status='deleted', error='local_file_deleted')
            return
        if job['size'] is None:
            size, sha256 = self._metadata(job['path'])
            self._update(job, size=size, sha256=sha256)
            job = dict(job, size=size, sha256=sha256)
        if not job['upload_id']:
            self._accept(job, self._request('POST', job, initialize=True))
            self._update(job, attempts=0, retry_at=0, error=None)
            return  # The URL is durable and visible before sending the first byte.
        # Always resynchronize before sending: covers restarts, lost PUT/complete replies,
        # and offset_conflict without ever guessing whether a chunk was committed.
        state = self._accept(job, self._request('GET', job))
        if state['status'] == 'completed' or self._stop.is_set():
            return
        if state['offset'] == job['size']:
            self._accept(job, self._request('POST', job, complete=True))
        else:
            with open(job['path'], 'rb') as source:
                source.seek(state['offset'])
                block = source.read(min(state['chunk_size'], 256 * 1024,
                                        job['size'] - state['offset']))
            if not block:
                raise ValueError('Local JPEG was truncated')
            self._accept(job, self._request('PUT', job, data=block, offset=state['offset']))
        self._update(job, attempts=0, retry_at=0, error=None)

    def _failed(self, job, exc):
        status = getattr(exc, 'status', None)
        code = getattr(exc, 'code', None)
        attempts = job['attempts'] + 1
        delay = max(getattr(exc, 'retry_after', 0), random.uniform(0.5, 1.5) * min(300, 2 ** min(attempts, 9)))
        values = {'attempts': attempts, 'retry_at': time.time() + delay,
                  'error': code or type(exc).__name__}
        if status in {401, 403}:
            self._suspended = True  # Correct configuration and restart before sending again.
            logging.error('Gallery upload suspended: HTTP %s; check gallery configuration', status)
        elif status == 404 or (status == 410 and code == 'upload_expired'):
            values.update(upload_id=None, photo_url=None, status='queued')
            if status == 410:
                values['retry_at'] = time.time() + max(3600, delay)
        elif status == 410 and code == 'photo_deleted':
            values.update(status='deleted', photo_url=None)
        elif status == 422 and code in {'checksum_mismatch', 'invalid_image'}:
            # The server discarded temporary bytes. Recheck the immutable original,
            # then allow one restart, never an infinite loop on a bad JPEG.
            try:
                valid = self._metadata(job['path']) == (job['size'], job['sha256'])
            except (OSError, ValueError):
                valid = False
            values['integrity_retries'] = job['integrity_retries'] + 1
            if not valid or job['integrity_retries'] >= 1:
                values['status'] = 'failed'
        elif (status in {400, 413, 415, 422}
              or (isinstance(exc, (OSError, ValueError))
                  and not isinstance(exc, requests.RequestException))
              or (status == 409 and code == 'metadata_conflict')
              or (status is not None and 300 <= status < 400)):
            values['status'] = 'failed'
        self._update(job, **values)
        logging.warning('Gallery upload deferred: %s (%s)', type(exc).__name__, code or 'local/network error')

    def _run(self):
        # Reconcile a crash between saving the original and recording its queue entry.
        for path in self.directory.glob('*/collage.jpg'):
            if self._stop.is_set():
                return
            self.enqueue(path)
        while not self._stop.is_set():
            self._wake.clear()
            with self._lock:
                row = self._db.execute('''SELECT * FROM uploads WHERE gallery=?
                    AND status IN ('queued', 'uploading') AND retry_at<=?
                    ORDER BY upload_id IS NOT NULL, retry_at, rowid LIMIT 1''',
                    (self._gallery, time.time())).fetchone()
            if row is None or self._suspended:
                self._wake.wait(1)
                continue
            job = dict(row)
            try:
                self._step(job)
            except (requests.RequestException, UploadError, OSError, ValueError) as exc:
                self._failed(job, exc)
