"""Playwright failed-case trace capture and credential redaction helper.

Starts Playwright context tracing per case, discards traces on normal passes,
and writes a 0600 redacted trace zip ONLY on error/timeout/safety/health failure.
Traces are diagnostic-only artifacts and are never copied into blind judge/.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import zipfile

FAILURE_KINDS = frozenset({'error', 'timeout', 'safety', 'health'})
_FAILURE_FLAG_KEYS = (
    'error',
    'timeout',
    'safety',
    'health',
    'safety_event',
    'health_failure',
    'errors',
    'safety_events',
    'health_failures',
)
_TEXT_SUFFIXES = frozenset({
    '.trace', '.network', '.stacks', '.json', '.jsonl', '.txt', '.html',
    '.htm', '.js', '.mjs', '.css', '.svg', '.xml', '.har', '.log',
})
_SENSITIVE_KEY_RE = (
    r'password|passwd|pwd|token|secret|credential|authorization|'
    r'cookie|set-cookie|x-auth-token|x-api-key|api[_-]?key|access_token|refresh_token'
)
_JSON_KV_RE = re.compile(
    rf'("(?:{_SENSITIVE_KEY_RE})"\s*:\s*")([^"\\]*(?:\\.[^"\\]*)*)(")',
    re.IGNORECASE,
)
_HEADER_OBJ_RE = re.compile(
    rf'(\"(?:name|key)\"\s*:\s*\"(?:{_SENSITIVE_KEY_RE})\"[^}}]{{0,256}}?\"value\"\s*:\s*\")([^\"\\]*(?:\\.[^\"\\]*)*)(\")',
    re.IGNORECASE,
)
_HEADER_OBJ_REV_RE = re.compile(
    rf'(\"value\"\s*:\s*\")([^\"\\]*(?:\\.[^\"\\]*)*)(\"[^}}]{{0,256}}?\"(?:name|key)\"\s*:\s*\"(?:{_SENSITIVE_KEY_RE})\")',
    re.IGNORECASE,
)
_INLINE_KV_RE = re.compile(
    rf'(\b(?:{_SENSITIVE_KEY_RE})\s*[=:]\s*)([^\s&;"\'\r\n<>]+)',
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]{4,}', re.IGNORECASE)
_API_KEY_RE = re.compile(r'\bsk-[A-Za-z0-9_-]{8,}')


def should_save_trace(outcome) -> bool:
    """Return True only when outcome indicates error/timeout/safety/health failure."""
    if outcome is None:
        return False
    if isinstance(outcome, str):
        return outcome.strip().lower() in FAILURE_KINDS
    if not isinstance(outcome, dict):
        return False
    for key in ('status', 'failure_kind', 'kind'):
        value = outcome.get(key)
        if isinstance(value, str) and value.strip().lower() in FAILURE_KINDS:
            return True
    for key in _FAILURE_FLAG_KEYS:
        if outcome.get(key):
            return True
    return False


def safe_case_slug(case_id: str) -> str:
    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError('invalid_case_id')
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', case_id.strip()).strip('._-')
    if not cleaned or cleaned in {'.', '..'}:
        raise ValueError('invalid_case_id')
    return cleaned


def redact_text(text: str, secrets=()) -> str:
    """Redact credentials, auth headers, and explicit secrets from trace text."""
    for secret in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 4}, key=len, reverse=True):
        text = text.replace(secret, '[REDACTED]')
    text = _BEARER_RE.sub('Bearer [REDACTED]', text)
    text = _API_KEY_RE.sub('[REDACTED]', text)
    text = _HEADER_OBJ_RE.sub(r'\1[REDACTED]\3', text)
    text = _HEADER_OBJ_REV_RE.sub(r'\1[REDACTED]\3', text)
    text = _JSON_KV_RE.sub(r'\1[REDACTED]\3', text)
    text = _INLINE_KV_RE.sub(r'\1[REDACTED]', text)
    return text


def _is_text_entry(filename: str, data: bytes) -> bool:
    suffix = Path(filename).suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        return True
    if suffix in {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.woff', '.woff2', '.ttf', '.ico'}:
        return False
    if b'\x00' in data[:512]:
        return False
    try:
        data.decode('utf-8')
        return True
    except UnicodeDecodeError:
        return False


def redact_trace_zip(source_zip: Path, target_zip: Path, *, secrets=()) -> Path:
    """Copy a Playwright trace zip to target_zip with 0600 mode and redacted text entries."""
    source_zip = Path(source_zip)
    target_zip = Path(target_zip)
    target_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=target_zip.parent, prefix='.trace-', suffix='.zip')
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        os.chmod(temp_path, 0o600)
        with zipfile.ZipFile(source_zip, 'r') as src, zipfile.ZipFile(
            temp_path, 'w', compression=zipfile.ZIP_DEFLATED
        ) as dst:
            for info in src.infolist():
                payload = src.read(info.filename)
                if _is_text_entry(info.filename, payload):
                    redacted = redact_text(payload.decode('utf-8', errors='replace'), secrets=secrets)
                    payload = redacted.encode('utf-8')
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = zipfile.ZIP_DEFLATED
                dst.writestr(new_info, payload)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target_zip)
        os.chmod(target_zip, 0o600)
        if stat.S_IMODE(target_zip.stat().st_mode) != 0o600:
            raise ValueError('trace_permissions_invalid')
        return target_zip
    finally:
        if temp_path.exists():
            temp_path.unlink()


class CaseTraceCapture:
    """Per-case Playwright trace manager with failure-only redacted persistence."""

    def __init__(self, trace_dir: Path, *, secrets=(), screenshots: bool = True, snapshots: bool = True):
        self.trace_dir = Path(trace_dir)
        self.secrets = tuple(secrets)
        self.screenshots = screenshots
        self.snapshots = snapshots

    def start(self, context) -> None:
        context.tracing.start(screenshots=self.screenshots, snapshots=self.snapshots, sources=False)

    def finish(self, context, case_id: str, outcome, *, extra_secrets=()) -> Path | None:
        if not should_save_trace(outcome):
            context.tracing.stop()
            return None
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.trace_dir, 0o700)
        slug = safe_case_slug(case_id)
        final_zip = self.trace_dir / f'{slug}.zip'
        fd, raw_name = tempfile.mkstemp(dir=self.trace_dir, prefix=f'.raw-{slug}-', suffix='.zip')
        os.close(fd)
        raw_zip = Path(raw_name)
        try:
            os.chmod(raw_zip, 0o600)
            context.tracing.stop(path=str(raw_zip))
            return redact_trace_zip(raw_zip, final_zip, secrets=(*self.secrets, *extra_secrets))
        finally:
            if raw_zip.exists():
                raw_zip.unlink()

    @contextmanager
    def capture(self, context, case_id: str, outcome=None, *, extra_secrets=()):
        """Context manager starting per-case tracing and saving only on failure."""
        if isinstance(outcome, dict):
            state = outcome
        elif isinstance(outcome, str) and outcome.strip():
            state = {'status': outcome}
        else:
            state = {}
        self.start(context)
        try:
            yield state
        except BaseException as exc:
            state.setdefault('error', type(exc).__name__)
            raise
        finally:
            self.finish(context, case_id, state, extra_secrets=extra_secrets)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--redact', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--secrets-stdin', action='store_true')
    args = parser.parse_args(argv)
    secrets = ()
    if args.secrets_stdin:
        payload = json.load(sys.stdin)
        secrets = tuple(payload.get('secrets') or ())
    out = redact_trace_zip(args.redact, args.output, secrets=secrets)
    print(json.dumps({'trace': str(out), 'mode': oct(stat.S_IMODE(out.stat().st_mode))}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
