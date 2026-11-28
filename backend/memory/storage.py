import base64
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from backend.core.database import open_database
from backend.core.settings import DATA_DIR

MEMORY_DIR = DATA_DIR / 'memory'
_thread_lock = threading.RLock()
_marker = re.compile(r'^- (.*?) <!-- norn:([A-Za-z0-9_-]+) -->$')
_note_name = re.compile(r'^\d{4}-\d{2}-\d{2}\.md$')
_tokyo = ZoneInfo('Asia/Tokyo')
_sections = {'fact': '基本情報', 'preference': '好み', 'episode': '思い出'}
_section_categories = {section: category for category, section in _sections.items()}


@contextmanager
def locked() -> Iterator[None]:
    with _thread_lock:
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        with (MEMORY_DIR / '.lock').open('a+b') as handle:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                if not handle.read(1):
                    handle.write(b'\0')
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == 'nt':
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f'{path.name} must not be a symbolic link')
    try:
        return path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return ''


def _write(path: Path, text: str, previous: str) -> None:
    if _read(path) != previous:
        raise RuntimeError(f'{path.name} was changed while being updated')
    fd, filename = tempfile.mkstemp(prefix=f'.{path.name}.', dir=MEMORY_DIR)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        if _read(path) != previous:
            raise RuntimeError(f'{path.name} was changed while being updated')
        os.replace(temporary, path)
        if os.name != 'nt':
            directory = os.open(MEMORY_DIR, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _decode(line: str, path: Path, index: int, category: str = 'fact') -> dict[str, Any] | None:
    match = _marker.fullmatch(line)
    if match:
        try:
            encoded = match.group(2)
            metadata = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            if not isinstance(metadata, dict) or not isinstance(metadata.get('id'), str):
                raise ValueError('invalid metadata')
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f'{path.name} contains invalid memory metadata') from error
        return {**metadata, 'content': match.group(1)}
    if '<!-- norn:' in line:
        raise ValueError(f'{path.name} contains invalid memory metadata')
    if line.strip() and not line.lstrip().startswith('#'):
        content = line[2:].strip() if line.startswith('- ') else line.strip()
        if not content:
            return None
        return {
            'id': str(uuid.uuid5(uuid.NAMESPACE_URL, f'{path.name}:{index}:{content}')),
            'content': content,
            'category': category,
            'source_type': 'explicit',
            'source_conversation_id': None,
            'created_at': '',
            'updated_at': '',
        }
    return None


def _fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _metadata_path(path: Path) -> Path:
    return MEMORY_DIR / f'.{path.name}.metadata.json'


def _journal_path(path: Path) -> Path:
    return MEMORY_DIR / f'.{path.name}.journal.json'


def _recover_document(path: Path) -> None:
    journal_path = _journal_path(path)
    journal_text = _read(journal_path)
    if not journal_text:
        return
    journal = json.loads(journal_text)
    if not isinstance(journal, dict) or set(journal) != {
        'before', 'after', 'metadata_before', 'metadata_after', 'state_before', 'state_after'
    }:
        raise ValueError(f'{path.name} recovery journal is invalid')
    current = _read(path)
    if current == journal['before']:
        _write(path, journal['after'], current)
    elif current != journal['after']:
        raise RuntimeError(f'{path.name} was edited during recovery; manual resolution is required')
    metadata_path = _metadata_path(path)
    current_metadata = _read(metadata_path)
    if current_metadata == journal['metadata_before']:
        _write(metadata_path, journal['metadata_after'], current_metadata)
    elif current_metadata != journal['metadata_after']:
        raise RuntimeError(f'{path.name} metadata was edited during recovery; manual resolution is required')
    if journal['state_before'] is not None:
        state_path = MEMORY_DIR / '.state.json'
        current_state = _read(state_path)
        if current_state == journal['state_before']:
            _write(state_path, journal['state_after'], current_state)
        elif current_state != journal['state_after']:
            raise RuntimeError(f'{path.name} processing state was edited during recovery; manual resolution is required')
    journal_path.unlink()


def _records(path: Path, text: str) -> list[tuple[int, dict[str, Any]]]:
    metadata_text = _read(_metadata_path(path))
    document = json.loads(metadata_text) if metadata_text else {'document_fingerprint': '', 'records': []}
    if not isinstance(document, dict) or set(document) != {'document_fingerprint', 'records'} or not isinstance(
        document['document_fingerprint'], str
    ) or not isinstance(document['records'], list):
        raise ValueError(f'{path.name} metadata is invalid')
    metadata = document['records']
    if any(
        not isinstance(item, dict) or set(item) != {'line', 'fingerprint', 'record'}
        or not isinstance(item['line'], int)
        or not isinstance(item['fingerprint'], str) or not isinstance(item['record'], dict)
        or not isinstance(item['record'].get('id'), str)
        for item in metadata
    ):
        raise ValueError(f'{path.name} metadata is invalid')
    by_fingerprint: dict[str, list[dict[str, Any]]] = {}
    by_line = {}
    for item in metadata:
        by_fingerprint.setdefault(item['fingerprint'], []).append(item['record'])
        if item['line'] in by_line:
            raise ValueError(f'{path.name} metadata has duplicate lines')
        by_line[item['line']] = item
    decoded = []
    category = 'fact'
    for index, line in enumerate(text.splitlines()):
        if line.startswith('## '):
            category = _section_categories.get(line[3:].strip(), 'fact')
        record = _decode(line, path, index, category)
        if record:
            decoded.append((index, record, bool(_marker.fullmatch(line))))
    counts = Counter(_fingerprint(record['content']) for _, record, _ in decoded)
    records = []
    seen = set()
    for index, record, inline in decoded:
        fingerprint = _fingerprint(record['content'])
        matches = by_fingerprint.get(fingerprint, [])
        position = by_line.get(index)
        if not inline and document['document_fingerprint'] == _fingerprint(text) and position:
            if position['fingerprint'] != fingerprint:
                raise ValueError(f'{path.name} metadata does not match the document')
            record = {**position['record'], 'content': record['content']}
        elif not inline and counts[fingerprint] == 1 and len(matches) == 1:
            record = {**matches[0], 'content': record['content']}
        if record['id'] in seen:
            raise ValueError(f'{path.name} contains duplicate memory IDs')
        seen.add(record['id'])
        records.append((index, record))
    return records


def _commit_document(
    path: Path, original: str, text: str, records: list[dict[str, Any]],
    *, state_before: str | None = None, state_after: str | None = None,
) -> None:
    metadata_path = _metadata_path(path)
    metadata_before = _read(metadata_path)
    metadata_after = json.dumps({
        'document_fingerprint': _fingerprint(text),
        'records': [
            {'line': index, 'fingerprint': _fingerprint(record['content']),
             'record': {key: value for key, value in record.items() if key != 'content'}}
            for index, record in _records_for_text(path, text, records)
        ],
    }, ensure_ascii=False, indent=2) + '\n'
    if original == text and metadata_before == metadata_after and state_before == state_after:
        return
    journal_path = _journal_path(path)
    journal = {
        'before': original, 'after': text,
        'metadata_before': metadata_before, 'metadata_after': metadata_after,
        'state_before': state_before, 'state_after': state_after,
    }
    _write(journal_path, json.dumps(journal, ensure_ascii=False) + '\n', '')
    _recover_document(path)


def read_summary() -> str:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        _recover_document(path)
        return _read(path)


def summary_records() -> list[dict[str, Any]]:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        _recover_document(path)
        return [record for _, record in _records(path, _read(path))]


def note_records() -> list[dict[str, Any]]:
    with locked():
        result = []
        for path in sorted(MEMORY_DIR.iterdir()):
            if not path.is_file() or not _note_name.fullmatch(path.name):
                continue
            _recover_document(path)
            for _, record in _records(path, _read(path)):
                result.append({**record, 'note_date': path.stem})
        return result


def parse_note(name: str, text: str) -> list[dict[str, Any]]:
    if not _note_name.fullmatch(name):
        raise ValueError('Invalid daily note name')
    with locked():
        path = MEMORY_DIR / name
        _recover_document(path)
        return [record for _, record in _records(path, text)]


def unprocessed_note(
    name: str, text: str, processed: dict[str, str],
) -> tuple[str, list[dict[str, Any]], dict[str, str]]:
    if not _note_name.fullmatch(name):
        raise ValueError('Invalid daily note name')
    with locked():
        path = MEMORY_DIR / name
        _recover_document(path)
        indexed = _records(path, text)
        current = {record['id']: _fingerprint(record['content']) for _, record in indexed}
        excluded = {
            index for index, record in indexed if processed.get(record['id']) == current[record['id']]
        }
        pending = [record for index, record in indexed if index not in excluded]
        filtered = '\n'.join(line for index, line in enumerate(text.splitlines()) if index not in excluded)
        return filtered, pending, current


def _normalise_text(text: str, records: list[tuple[int, dict[str, Any]]], *, summary: bool) -> str:
    lines = text.splitlines()
    by_index = dict(records)
    if summary and records and not any(line.startswith('## ') for line in lines[:records[0][0]]):
        lines.insert(records[0][0], '## 未分類')
        by_index = {(index + 1 if index >= records[0][0] else index): record for index, record in records}
    for index, record in by_index.items():
        lines[index] = f"- {record['content']}"
    return '\n'.join(lines).rstrip('\n') + '\n' if lines else ''


def _records_for_text(path: Path, text: str, records: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    by_content: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        by_content.setdefault(record['content'], []).append(record)
    indexed = []
    for index, line in enumerate(text.splitlines()):
        parsed = _decode(line, path, index)
        if parsed is None:
            continue
        candidates = by_content.get(parsed['content'], [])
        if not candidates:
            raise ValueError(f'{path.name} records do not match its content')
        indexed.append((index, candidates.pop(0)))
    if any(candidates for candidates in by_content.values()):
        raise ValueError(f'{path.name} records do not match its content')
    return indexed


def _append_summary(text: str, record: dict[str, Any]) -> str:
    lines = text.splitlines() if text else ['# 長期記憶']
    heading = f"## {_sections[record['category']]}"
    if heading not in lines:
        lines.extend(['', heading, f"- {record['content']}"])
    else:
        start = lines.index(heading) + 1
        end = next((index for index in range(start, len(lines)) if lines[index].startswith('## ')), len(lines))
        lines.insert(end, f"- {record['content']}")
    return '\n'.join(lines).rstrip('\n') + '\n'


def put_summary(record: dict[str, Any], *, replace_id: str | None = None) -> dict[str, Any]:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        _recover_document(path)
        original = _read(path)
        records = _records(path, original)
        text = _normalise_text(original, records, summary=True)
        normalized = _records_for_text(path, text, [record for _, record in records])
        lines = text.splitlines()
        if replace_id is not None:
            found = next(((index, old) for index, old in normalized if old['id'] == replace_id), None)
            if found is None:
                raise ValueError('記憶が見つかりません。')
            index, old = found
            updated = {**old, **record, 'id': old['id']}
            final_records = [updated if item['id'] == replace_id else item for _, item in normalized]
            if updated['category'] != old['category']:
                del lines[index]
                text = _append_summary('\n'.join(lines) + '\n', updated)
            else:
                lines[index] = f"- {updated['content']}"
                text = '\n'.join(lines) + '\n'
            _commit_document(path, original, text, final_records)
            return updated
        duplicate = next((old for _, old in records if old['category'] == record['category']
                          and old['content'].casefold() == record['content'].casefold()), None)
        if duplicate:
            return duplicate
        text = _append_summary(text, record)
        _commit_document(path, original, text, [item for _, item in records] + [record])
        return record


def delete_summary(memory_id: str) -> bool:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        _recover_document(path)
        original = _read(path)
        records = _records(path, original)
        found = next((index for index, record in records if record['id'] == memory_id), None)
        if found is None:
            return False
        lines = original.splitlines()
        del lines[found]
        remaining = [record for index, record in records if index != found]
        text = '\n'.join(lines) + '\n'
        indexed = _records_for_text(path, text, remaining)
        text = _normalise_text(text, indexed, summary=True)
        _commit_document(path, original, text, remaining)
        return True


def put_daily(date: str, record: dict[str, Any]) -> None:
    datetime.strptime(date, '%Y-%m-%d')
    with locked():
        path = MEMORY_DIR / f'{date}.md'
        _recover_document(path)
        original = _read(path)
        records = _records(path, original)
        if any(existing['id'] == record['id'] for _, existing in records):
            return
        text = _normalise_text(original, records, summary=False)
        text = text.rstrip('\n') + '\n' if text else f'# {date}\n\n'
        _commit_document(path, original, text + f"- {record['content']}\n",
                         [existing for _, existing in records] + [record])


def changed_notes(processed: dict[str, str]) -> list[tuple[str, str, str]]:
    with locked():
        notes = []
        for path in sorted(MEMORY_DIR.iterdir()):
            if not path.is_file() or not _note_name.fullmatch(path.name):
                continue
            _recover_document(path)
            text = _read(path)
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
            if processed.get(path.name) != digest:
                notes.append((path.name, text, digest))
        return notes


def apply_summary_operations(expected: str, operations: list[dict[str, Any]]) -> None:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        _recover_document(path)
        original = _read(path)
        if original != expected:
            raise RuntimeError('MEMORY.md was changed during consolidation')
        lines = original.splitlines()
        indexed = _records(path, original)
        records = {record['id']: (index, record) for index, record in indexed}
        removed = set()
        additions = []
        touched = set()
        for operation in operations:
            action = operation['action']
            if action in ('update', 'delete'):
                memory_id = operation['memory_id']
                if memory_id not in records or memory_id in touched:
                    raise ValueError('Consolidation refers to an invalid or repeated memory ID')
                touched.add(memory_id)
                index, old = records[memory_id]
                if action == 'delete':
                    removed.add(index)
                else:
                    updates = {key: value for key, value in operation['record'].items()
                               if key not in ('id', 'created_at')}
                    updated = {**old, **updates, 'id': memory_id}
                    if updated['category'] != old['category']:
                        removed.add(index)
                        additions.append(updated)
                    else:
                        lines[index] = f"- {updated['content']}"
                        records[memory_id] = (index, updated)
            elif action == 'add':
                additions.append(operation['record'])
            else:
                raise ValueError('Invalid consolidation action')
        result = '\n'.join(line for index, line in enumerate(lines) if index not in removed)
        if result:
            result += '\n'
        remaining = [records[record['id']][1] for index, record in indexed if index not in removed]
        result = _normalise_text(result, _records_for_text(path, result, remaining), summary=True)
        for record in additions:
            if any(old['category'] == record['category'] and old['content'].casefold() == record['content'].casefold()
                   for old in remaining):
                continue
            result = _append_summary(result, record)
            remaining.append(record)
        ordered = _records_for_text(path, result, remaining)
        _commit_document(path, original, result, [record for _, record in ordered])


def read_state() -> dict[str, Any]:
    text = _read(MEMORY_DIR / '.state.json')
    if not text:
        return {'last_processed_message_id': 0}
    state = json.loads(text)
    if not isinstance(state, dict) or not isinstance(state.get('last_processed_message_id'), int):
        raise ValueError('Memory processing state is invalid')
    return state


def write_state(state: dict[str, Any]) -> None:
    with locked():
        path = MEMORY_DIR / '.state.json'
        original = _read(path)
        _write(path, json.dumps(state, ensure_ascii=False, indent=2) + '\n', original)


@contextmanager
def worker_lock() -> Iterator[bool]:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    with (MEMORY_DIR / '.worker.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(b'\0')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        try:
            yield True
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def migrate_legacy_memories() -> None:
    with closing(open_database()) as connection:
        connection.execute('BEGIN IMMEDIATE')
        try:
            tables = {row['name'] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            legacy = {'memories', 'memory_embeddings', 'memory_extraction_state'} & tables
            if not legacy:
                connection.commit()
                return
            rows = [dict(row) for row in connection.execute('SELECT * FROM memories')] if 'memories' in tables else []
            state_row = connection.execute(
                'SELECT last_processed_message_id FROM memory_extraction_state WHERE id=1'
            ).fetchone() if 'memory_extraction_state' in tables else None
            with locked():
                path = MEMORY_DIR / 'MEMORY.md'
                _recover_document(path)
                original = _read(path)
                indexed = _records(path, original)
                current = {record['id']: record for _, record in indexed}
                text = _normalise_text(original, indexed, summary=True)
                for row in rows:
                    existing = current.get(row['id'])
                    if existing:
                        if any(existing.get(key) != value for key, value in row.items()):
                            raise ValueError('Existing Markdown memory conflicts with SQLite migration')
                        continue
                    text = _append_summary(text, row)
                    current[row['id']] = row
                if text != original:
                    ordered = _records_for_text(path, text, list(current.values()))
                    _commit_document(path, original, text, [record for _, record in ordered])
                verified = {record['id']: record for _, record in _records(path, _read(path))}
                if any(any(verified.get(row['id'], {}).get(key) != value for key, value in row.items()) for row in rows):
                    raise ValueError('Markdown memory migration verification failed')
                if state_row:
                    state_path = MEMORY_DIR / '.state.json'
                    state_text = _read(state_path)
                    state = read_state()
                    state['last_processed_message_id'] = max(
                        state['last_processed_message_id'], state_row['last_processed_message_id']
                    )
                    _write(state_path, json.dumps(state, ensure_ascii=False, indent=2) + '\n', state_text)
                for table in ('memory_embeddings', 'memory_extraction_state', 'memories'):
                    if table in tables:
                        connection.execute(f'DROP TABLE {table}')
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


def ensure_summary() -> None:
    with locked():
        path = MEMORY_DIR / 'MEMORY.md'
        if not path.exists():
            _write(path, '# 長期記憶\n', '')


def migrate_markdown_documents() -> None:
    with locked():
        paths = [MEMORY_DIR / 'MEMORY.md']
        paths.extend(path for path in sorted(MEMORY_DIR.iterdir()) if _note_name.fullmatch(path.name))
        for path in paths:
            _recover_document(path)
            original = _read(path)
            if not original:
                continue
            text = original
            if path.name == 'MEMORY.md':
                lines = text.splitlines()
                old_headings = {'Facts': '基本情報', 'Preferences': '好み', 'Commitments': '予定・管理'}
                if all(heading in lines for heading in old_headings):
                    text = '\n'.join(f'## {old_headings[line]}' if line in old_headings else line for line in lines) + '\n'
            indexed = _records(path, text)
            text = _normalise_text(text, indexed, summary=path.name == 'MEMORY.md')
            ordered = _records_for_text(path, text, [record for _, record in indexed])
            state_before = state_after = None
            if path.name != 'MEMORY.md' and text != original:
                state_path = MEMORY_DIR / '.state.json'
                state_before = _read(state_path)
                state = read_state()
                processed = state.get('processed_notes', {})
                if not isinstance(processed, dict):
                    raise ValueError('Memory note processing state is invalid')
                if processed.get(path.name) == _fingerprint(original):
                    processed[path.name] = _fingerprint(text)
                    state_after = json.dumps(state, ensure_ascii=False, indent=2) + '\n'
                else:
                    state_before = None
            _commit_document(path, original, text, [record for _, record in ordered],
                             state_before=state_before, state_after=state_after)


def note_date(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(_tokyo).date().isoformat()
