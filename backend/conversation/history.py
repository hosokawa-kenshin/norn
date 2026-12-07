from contextlib import closing
from typing import Any

from fastapi import HTTPException

from backend.core.database import UNIFIED_CONVERSATION_ID, now_iso, open_database


def unified_messages_page(before: int | None, limit: int) -> dict[str, Any]:
    with closing(open_database()) as connection:
        parameters: tuple[Any, ...]
        where = ''
        if before is not None:
            cursor = connection.execute(
                'SELECT julianday(created_at) AS time, id FROM messages WHERE id = ?', (before,),
            ).fetchone()
            if cursor is None:
                raise HTTPException(status_code=404, detail='会話履歴の位置が見つかりません。')
            if cursor['time'] is None:
                raise HTTPException(status_code=500, detail='会話履歴の日時が不正です。')
            where = 'WHERE (julianday(created_at), id) < (?, ?)'
            parameters = (cursor['time'], cursor['id'], limit + 1)
        else:
            parameters = (limit + 1,)
        rows = connection.execute(
            f'''SELECT id, role, content, created_at FROM messages {where}
                ORDER BY julianday(created_at) DESC, id DESC LIMIT ?''',
            parameters,
        ).fetchall()
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        'messages': [dict(row) for row in reversed(page)],
        'next_before': page[-1]['id'] if has_more else None,
    }


def open_unified_conversation() -> dict[str, Any]:
    timestamp = now_iso()
    with closing(open_database()) as connection:
        connection.execute(
            'INSERT OR IGNORE INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)',
            (UNIFIED_CONVERSATION_ID, '会話', timestamp, timestamp),
        )
        connection.commit()
    return {'conversation_id': UNIFIED_CONVERSATION_ID, **unified_messages_page(None, 100)}


def query_conversations() -> list[dict[str, str]]:
    with closing(open_database()) as connection:
        rows = connection.execute(
            'SELECT id, title, updated_at FROM conversations ORDER BY updated_at DESC LIMIT 50'
        ).fetchall()
    return [dict(row) for row in rows]


def query_conversation_history(conversation_id: str) -> list[dict[str, str]]:
    with closing(open_database()) as connection:
        conversation = connection.execute(
            'SELECT id FROM conversations WHERE id = ?', (conversation_id,)
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail='会話が見つかりません。')
        rows = connection.execute(
            'SELECT role, content, created_at FROM messages WHERE conversation_id = ? ORDER BY id',
            (conversation_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_conversation_messages(conversation_id: str, limit: int = 20) -> list[dict[str, str]]:
    with closing(open_database()) as connection:
        rows = connection.execute(
            '''
            SELECT role, content FROM messages
            WHERE conversation_id = ? ORDER BY id DESC LIMIT ?
            ''',
            (conversation_id, limit),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


def get_unified_conversation_messages(limit: int = 20) -> list[dict[str, str]]:
    with closing(open_database()) as connection:
        rows = connection.execute(
            '''SELECT role, content FROM messages
               ORDER BY julianday(created_at) DESC, id DESC LIMIT ?''',
            (limit,),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]
