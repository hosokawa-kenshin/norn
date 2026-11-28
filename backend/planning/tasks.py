import uuid
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException

from backend.core.database import now_iso, open_database
from backend.planning.task_allocation import planning_hours_for_day
from backend.planning.task_models import (
    LOCAL_TIMEZONE,
    TaskAllocationPayload,
    TaskPayload,
    TaskStatus,
    TaskUpdate,
    task_datetime_iso,
)
from backend.schedule.events import find_event_conflicts


def schedule_task_record(task_id: str, start_at: datetime) -> dict[str, Any]:
    task_id = str(uuid.UUID(task_id))
    start = datetime.fromisoformat(task_datetime_iso(start_at) or '')
    timestamp = now_iso()
    with closing(open_database()) as connection:
        task = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if task is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        if task['status'] in {'done', 'cancelled'}:
            raise HTTPException(status_code=409, detail='完了または中止したタスクには時間枠を割り当てられません。')
        if task['estimated_minutes'] is None:
            raise HTTPException(status_code=409, detail='時間枠の割り当てには見積時間が必要です。')

        end = start + timedelta(minutes=task['estimated_minutes'])
        if start.minute % 5 != 0 or start.second or start.microsecond:
            raise HTTPException(status_code=409, detail='時間枠の開始時刻は5分刻みにしてください。')
        if start < datetime.now(LOCAL_TIMEZONE):
            raise HTTPException(status_code=409, detail='過去の時間にはタスクを割り当てられません。')
        work_hours = planning_hours_for_day(start.date())
        if work_hours is None:
            raise HTTPException(status_code=409, detail='設定された休日または作業曜日以外には割り当てられません。')
        if start.time() < work_hours[0] or end.date() != start.date() or end.time() > work_hours[1]:
            raise HTTPException(status_code=409, detail='設定された作業時間内に収まりません。')
        if task['due_at'] and end > datetime.fromisoformat(task['due_at']):
            raise HTTPException(status_code=409, detail='タスクの期限を過ぎる時間枠です。')

        start_iso = task_datetime_iso(start)
        end_iso = task_datetime_iso(end)
        conflicts = find_event_conflicts(connection, start_iso, end_iso)
        conflicts += connection.execute(
            '''
            SELECT tasks.title FROM task_allocations
            JOIN tasks ON tasks.id = task_allocations.task_id
            WHERE task_allocations.task_id != ?
                AND task_allocations.start_at < ? AND task_allocations.end_at > ?
            ''',
            (task_id, end_iso, start_iso),
        ).fetchall()
        if conflicts:
            titles = '、'.join(row['title'] for row in conflicts[:3])
            raise HTTPException(status_code=409, detail=f'時間が重複する予定またはタスクがあります: {titles}')

        connection.execute('DELETE FROM task_allocations WHERE task_id = ?', (task_id,))
        allocation_id = str(uuid.uuid4())
        connection.execute(
            '''INSERT INTO task_allocations (id, task_id, start_at, end_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (allocation_id, task_id, start_iso, end_iso, timestamp, timestamp),
        )
        connection.commit()
        allocation = connection.execute(
            '''
            SELECT task_allocations.*, tasks.title, tasks.estimated_minutes
            FROM task_allocations JOIN tasks ON tasks.id = task_allocations.task_id
            WHERE task_allocations.id = ?
            ''',
            (allocation_id,),
        ).fetchone()
    return dict(allocation)


def unschedule_task_record(task_id: str) -> bool:
    task_id = str(uuid.UUID(task_id))
    with closing(open_database()) as connection:
        exists = connection.execute('SELECT id FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        result = connection.execute('DELETE FROM task_allocations WHERE task_id = ?', (task_id,))
        connection.commit()
    return result.rowcount > 0


def create_task_allocation_record(task_id: str, payload: TaskAllocationPayload) -> dict[str, Any]:
    task_id = str(uuid.UUID(task_id))
    start = payload.start_at
    end = payload.end_at
    duration = int((end - start).total_seconds() // 60)
    if duration <= 0 or (end - start).total_seconds() != duration * 60:
        raise HTTPException(status_code=422, detail='作業枠は1分以上の整数分で指定してください。')
    if start.minute % 5 != 0 or start.second or start.microsecond:
        raise HTTPException(status_code=409, detail='時間枠の開始時刻は5分刻みにしてください。')
    if start.date() != end.date():
        raise HTTPException(status_code=409, detail='作業枠は同じ日の中に収めてください。')
    if start < datetime.now(LOCAL_TIMEZONE):
        raise HTTPException(status_code=409, detail='過去の時間にはタスクを割り当てられません。')
    work_hours = planning_hours_for_day(start.date())
    if work_hours is None:
        raise HTTPException(status_code=409, detail='設定された休日または作業曜日以外には割り当てられません。')
    if start.time() < work_hours[0] or end.time() > work_hours[1]:
        raise HTTPException(status_code=409, detail='設定された作業時間内に収まりません。')

    start_iso = task_datetime_iso(start)
    end_iso = task_datetime_iso(end)
    timestamp = now_iso()
    with closing(open_database()) as connection:
        task = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if task is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        if task['status'] in {'done', 'cancelled'}:
            raise HTTPException(status_code=409, detail='完了または中止したタスクには時間枠を割り当てられません。')
        remaining = task['remaining_minutes'] if task['remaining_minutes'] is not None else task['estimated_minutes']
        if remaining is None:
            raise HTTPException(status_code=409, detail='時間枠の割り当てには見積時間が必要です。')
        allocated = connection.execute(
            'SELECT COALESCE(SUM((julianday(end_at) - julianday(start_at)) * 1440), 0) FROM task_allocations WHERE task_id = ?',
            (task_id,),
        ).fetchone()[0]
        available = remaining - int(allocated)
        if duration > available:
            raise HTTPException(status_code=409, detail='作業枠の合計が残り見積時間を超えます。')
        if duration < available and not task['splittable']:
            raise HTTPException(status_code=409, detail='このタスクは分割不可です。')
        if task['min_session_minutes'] and duration < task['min_session_minutes']:
            raise HTTPException(status_code=409, detail='作業枠が最低作業時間を下回っています。')
        if task['max_session_minutes'] and duration > task['max_session_minutes']:
            raise HTTPException(status_code=409, detail='作業枠が最大作業時間を超えています。')
        if task['due_at'] and end > datetime.fromisoformat(task['due_at']):
            raise HTTPException(status_code=409, detail='タスクの期限を過ぎる時間枠です。')

        conflicts = find_event_conflicts(connection, start_iso, end_iso)
        conflicts += connection.execute(
            '''SELECT tasks.title FROM task_allocations
               JOIN tasks ON tasks.id = task_allocations.task_id
               WHERE task_allocations.start_at < ? AND task_allocations.end_at > ?''',
            (end_iso, start_iso),
        ).fetchall()
        if conflicts:
            titles = '、'.join(row['title'] for row in conflicts[:3])
            raise HTTPException(status_code=409, detail=f'時間が重複する予定またはタスクがあります: {titles}')
        allocation_id = str(uuid.uuid4())
        connection.execute(
            '''INSERT INTO task_allocations (id, task_id, start_at, end_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (allocation_id, task_id, start_iso, end_iso, timestamp, timestamp),
        )
        connection.commit()
        row = connection.execute(
            '''SELECT a.*, t.title, t.estimated_minutes, t.status
               FROM task_allocations a JOIN tasks t ON t.id = a.task_id WHERE a.id = ?''',
            (allocation_id,),
        ).fetchone()
    return dict(row)


def delete_task_allocation_record(task_id: str, allocation_id: str) -> None:
    task_id = str(uuid.UUID(task_id))
    allocation_id = str(uuid.UUID(allocation_id))
    with closing(open_database()) as connection:
        result = connection.execute(
            'DELETE FROM task_allocations WHERE id = ? AND task_id = ?',
            (allocation_id, task_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail='タスクの作業枠が見つかりません。')
        connection.commit()


def query_tasks(
    status: TaskStatus | None = None,
    due_before: datetime | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    parameters: list[str] = []
    if status is not None:
        conditions.append('tasks.status = ?')
        parameters.append(status)
    if due_before is not None:
        conditions.append('tasks.due_at IS NOT NULL AND tasks.due_at <= ?')
        parameters.append(task_datetime_iso(due_before) or '')
    if project_id is not None:
        project_id = str(uuid.UUID(project_id))
        conditions.append('tasks.project_id = ?')
        parameters.append(project_id)
    query = '''
        SELECT tasks.*, projects.title AS project_title,
            (SELECT a.start_at FROM task_allocations a
             WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_start,
            (SELECT a.end_at FROM task_allocations a
             WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_end,
            task_occurrence_links.source_task_id AS routine_source_task_id,
            task_occurrence_links.occurrence_date AS routine_date
        FROM tasks
        LEFT JOIN projects ON projects.id = tasks.project_id
        LEFT JOIN task_occurrence_links ON task_occurrence_links.task_id = tasks.id
    '''
    if conditions:
        query += ' WHERE ' + ' AND '.join(conditions)
    query += ' ORDER BY CASE tasks.priority WHEN \'high\' THEN 0 WHEN \'normal\' THEN 1 ELSE 2 END, tasks.due_at IS NULL, tasks.due_at, tasks.created_at DESC'
    with closing(open_database()) as connection:
        rows = connection.execute(query, parameters).fetchall()
        dependencies: dict[str, list[str]] = {}
        for row in connection.execute('SELECT task_id, depends_on_task_id FROM task_dependencies ORDER BY depends_on_task_id').fetchall():
            dependencies.setdefault(row['task_id'], []).append(row['depends_on_task_id'])
    return [{**dict(row), 'depends_on': dependencies.get(row['id'], [])} for row in rows]


def create_task_record(payload: TaskPayload) -> dict[str, Any]:
    task_id = str(uuid.uuid4())
    timestamp = now_iso()
    with closing(open_database()) as connection:
        if payload.project_id and not connection.execute(
            'SELECT id FROM projects WHERE id = ?', (payload.project_id,)
        ).fetchone():
            raise HTTPException(status_code=404, detail='関連付けるプロジェクトが見つかりません。')
        connection.execute(
            '''
            INSERT INTO tasks (
                id, project_id, title, description, due_at, estimated_minutes, remaining_minutes, priority,
                status, focus_level, preferred_period, splittable, min_session_minutes, max_session_minutes,
                context, flexibility, created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ''',
            (
                task_id,
                payload.project_id,
                payload.title,
                payload.description.strip(),
                task_datetime_iso(payload.due_at),
                payload.estimated_minutes,
                payload.remaining_minutes if payload.remaining_minutes is not None else payload.estimated_minutes,
                payload.priority,
                payload.focus_level,
                payload.preferred_period.strip() if payload.preferred_period else None,
                int(payload.splittable),
                payload.min_session_minutes,
                payload.max_session_minutes,
                payload.context.strip(),
                payload.flexibility,
                timestamp,
                timestamp,
            ),
        )
        connection.commit()
        row = connection.execute(
            '''
            SELECT tasks.*,
                (SELECT a.start_at FROM task_allocations a
                 WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_start,
                (SELECT a.end_at FROM task_allocations a
                 WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_end,
                projects.title AS project_title
            FROM tasks
            LEFT JOIN projects ON projects.id = tasks.project_id
            WHERE tasks.id = ?
            ''',
            (task_id,),
        ).fetchone()
    return dict(row)


def update_task_record(task_id: str, payload: TaskUpdate) -> dict[str, Any]:
    with closing(open_database()) as connection:
        row = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        values: dict[str, Any] = dict(row)
        for field in payload.model_fields_set:
            value = getattr(payload, field)
            values[field] = task_datetime_iso(value) if field == 'due_at' else value
        if (
            values['min_session_minutes'] is not None and values['max_session_minutes'] is not None
            and values['min_session_minutes'] > values['max_session_minutes']
        ):
            raise HTTPException(status_code=422, detail='最低作業時間は最大作業時間以下にしてください。')
        if 'project_id' in payload.model_fields_set and values['project_id'] and not connection.execute(
            'SELECT id FROM projects WHERE id = ?', (values['project_id'],)
        ).fetchone():
            raise HTTPException(status_code=404, detail='関連付けるプロジェクトが見つかりません。')
        if 'description' in payload.model_fields_set:
            values['description'] = (values['description'] or '').strip()
        timestamp = now_iso()
        completed_at = timestamp if values['status'] == 'done' else None
        if values['status'] in {'done', 'cancelled'}:
            connection.execute('DELETE FROM task_allocations WHERE task_id = ?', (task_id,))
        elif {'due_at', 'estimated_minutes'} & payload.model_fields_set:
            connection.execute('DELETE FROM task_allocations WHERE task_id = ?', (task_id,))
        connection.execute(
            '''
            UPDATE tasks SET title = ?, project_id = ?, description = ?, due_at = ?, estimated_minutes = ?,
                remaining_minutes = ?, priority = ?, status = ?, focus_level = ?, preferred_period = ?,
                splittable = ?, min_session_minutes = ?, max_session_minutes = ?, context = ?, flexibility = ?,
                updated_at = ?, completed_at = ?
            WHERE id = ?
            ''',
            (
                values['title'], values['project_id'], values['description'], values['due_at'],
                values['estimated_minutes'], values['remaining_minutes'], values['priority'], values['status'],
                values['focus_level'], values['preferred_period'], int(values['splittable']),
                values['min_session_minutes'], values['max_session_minutes'], values['context'],
                values['flexibility'], timestamp, completed_at, task_id,
            ),
        )
        connection.commit()
        updated = connection.execute(
            '''
            SELECT tasks.*,
                (SELECT a.start_at FROM task_allocations a
                 WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_start,
                (SELECT a.end_at FROM task_allocations a
                 WHERE a.task_id = tasks.id ORDER BY a.start_at LIMIT 1) AS scheduled_end,
                projects.title AS project_title
            FROM tasks
            LEFT JOIN projects ON projects.id = tasks.project_id
            WHERE tasks.id = ?
            ''',
            (task_id,),
        ).fetchone()
    return dict(updated)


def task_allocation_ids(task_id: str) -> list[str]:
    with closing(open_database()) as connection:
        return [row['id'] for row in connection.execute(
            'SELECT id FROM task_allocations WHERE task_id = ? ORDER BY start_at', (task_id,),
        ).fetchall()]


def delete_task_record(task_id: str) -> str:
    with closing(open_database()) as connection:
        row = connection.execute('SELECT title FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        connection.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
        connection.commit()
    return row['title']


def query_task_allocations(start: datetime, end: datetime) -> list[dict[str, Any]]:
    range_start = task_datetime_iso(start)
    range_end = task_datetime_iso(end)
    if not range_start or not range_end or range_start >= range_end:
        raise HTTPException(status_code=422, detail='期間の開始と終了を正しく指定してください。')
    with closing(open_database()) as connection:
        rows = connection.execute(
            '''
            SELECT task_allocations.*, tasks.title, tasks.estimated_minutes, tasks.status
            FROM task_allocations JOIN tasks ON tasks.id = task_allocations.task_id
            WHERE task_allocations.start_at < ? AND task_allocations.end_at > ?
            ORDER BY task_allocations.start_at
            ''',
            (range_end, range_start),
        ).fetchall()
    return [dict(row) for row in rows]


def set_task_dependencies(task_id: str, depends_on: list[str]) -> list[str]:
    task_id = str(uuid.UUID(task_id))
    depends_on = sorted({str(uuid.UUID(item)) for item in depends_on})
    if task_id in depends_on:
        raise HTTPException(status_code=422, detail='タスクは自分自身に依存できません。')
    with closing(open_database()) as connection:
        if connection.execute('SELECT 1 FROM tasks WHERE id = ?', (task_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        for dependency in depends_on:
            if connection.execute('SELECT 1 FROM tasks WHERE id = ?', (dependency,)).fetchone() is None:
                raise HTTPException(status_code=404, detail='依存先のタスクが見つかりません。')
        edges: dict[str, set[str]] = {}
        for row in connection.execute('SELECT task_id, depends_on_task_id FROM task_dependencies WHERE task_id != ?', (task_id,)).fetchall():
            edges.setdefault(row['task_id'], set()).add(row['depends_on_task_id'])
        edges[task_id] = set(depends_on)
        stack, seen = list(depends_on), set()
        while stack:
            current = stack.pop()
            if current == task_id:
                raise HTTPException(status_code=409, detail='依存関係が循環します。')
            if current not in seen:
                seen.add(current)
                stack.extend(edges.get(current, ()))
        connection.execute('DELETE FROM task_dependencies WHERE task_id = ?', (task_id,))
        timestamp = now_iso()
        connection.executemany(
            'INSERT INTO task_dependencies (task_id, depends_on_task_id, created_at) VALUES (?, ?, ?)',
            [(task_id, dependency, timestamp) for dependency in depends_on],
        )
        connection.commit()
    return depends_on
