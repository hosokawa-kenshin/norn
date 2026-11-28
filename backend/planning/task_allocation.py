import uuid
from contextlib import closing
from datetime import date, datetime, time, timedelta
from typing import Any

from fastapi import HTTPException

from backend.core.database import open_database
from backend.core.settings import PLANNING_DAY_END, PLANNING_DAY_START, PLANNING_WORKDAYS
from backend.planning.task_models import LOCAL_TIMEZONE, task_datetime_iso
from backend.schedule.events import query_events
from backend.schedule.work_calendar import load_day_overrides, working_hours_for_day


def configured_time(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError as error:
        raise RuntimeError('作業時間の設定はHH:MM形式で指定してください。') from error


def ceil_to_five_minutes(value: datetime) -> datetime:
    if value.second or value.microsecond:
        value = value.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return value.replace(minute=value.minute, second=0, microsecond=0) + timedelta(minutes=-value.minute % 5)


def ceil_to_quarter_hour(value: datetime) -> datetime:
    if value.second or value.microsecond:
        value += timedelta(minutes=1)
    rounded_minute = ((value.minute + 14) // 15) * 15
    if rounded_minute == 60:
        return (value + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return value.replace(minute=rounded_minute, second=0, microsecond=0)


def available_work_periods(
    start: datetime,
    end: datetime,
    busy_periods: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    work_start = configured_time(PLANNING_DAY_START)
    work_end = configured_time(PLANNING_DAY_END)
    if work_end <= work_start or not PLANNING_WORKDAYS or any(day < 0 or day > 6 for day in PLANNING_WORKDAYS):
        raise HTTPException(status_code=500, detail='作業時間・曜日の設定が正しくありません。')

    periods: list[tuple[datetime, datetime]] = []
    overrides = load_day_overrides(start.date(), end.date())
    current_day = start.date()
    while current_day <= end.date():
        hours = working_hours_for_day(current_day, work_start, work_end, PLANNING_WORKDAYS, overrides)
        if hours is not None:
            day_start = datetime.combine(current_day, hours[0], LOCAL_TIMEZONE)
            day_end = datetime.combine(current_day, hours[1], LOCAL_TIMEZONE)
            cursor = max(day_start, start)
            day_limit = min(day_end, end)
            for busy_start, busy_end in busy_periods:
                if busy_end <= cursor or busy_start >= day_limit:
                    continue
                if busy_start > cursor:
                    periods.append((cursor, min(busy_start, day_limit)))
                cursor = max(cursor, busy_end)
                if cursor >= day_limit:
                    break
            if cursor < day_limit:
                periods.append((cursor, day_limit))
        current_day += timedelta(days=1)
    return periods


def planning_hours_for_day(day: date) -> tuple[time, time] | None:
    return working_hours_for_day(
        day, configured_time(PLANNING_DAY_START), configured_time(PLANNING_DAY_END),
        PLANNING_WORKDAYS,
    )


def is_planning_workday(day: date) -> bool:
    return planning_hours_for_day(day) is not None


def find_task_slots(
    task_id: str,
    from_at: datetime,
    through_at: datetime,
    limit: int = 5,
) -> dict[str, Any]:
    task_id = str(uuid.UUID(task_id))
    range_start = task_datetime_iso(from_at)
    range_end = task_datetime_iso(through_at)
    if range_start is None or range_end is None or range_end <= range_start:
        raise HTTPException(status_code=422, detail='検索期間が正しくありません。')
    local_start = datetime.fromisoformat(range_start)
    local_end = datetime.fromisoformat(range_end)
    local_start = max(local_start, datetime.now(LOCAL_TIMEZONE))
    if local_end - local_start > timedelta(days=31):
        raise HTTPException(status_code=422, detail='空き時間の検索期間は31日以内にしてください。')

    with closing(open_database()) as connection:
        task = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if task is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        if task['status'] in {'done', 'cancelled'}:
            raise HTTPException(status_code=409, detail='完了または中止したタスクには時間枠を割り当てられません。')
        if task['estimated_minutes'] is None:
            raise HTTPException(status_code=409, detail='時間枠の検索には見積時間が必要です。')
        if task['due_at']:
            local_end = min(local_end, datetime.fromisoformat(task['due_at']))
        if local_end <= local_start:
            return {'task_id': task_id, 'title': task['title'], 'slots': []}

        busy_events = [event for event in query_events(local_start, local_end) if not event.get('is_cancelled')]
        busy_tasks = connection.execute(
            '''
            SELECT start_at, end_at FROM task_allocations
            WHERE task_id != ? AND start_at < ? AND end_at > ?
            ''',
            (task_id, task_datetime_iso(local_end), task_datetime_iso(local_start)),
        ).fetchall()

    busy_periods = sorted(
        [(datetime.fromisoformat(row['start_at']), datetime.fromisoformat(row['end_at']))
         for row in [*busy_events, *busy_tasks]],
        key=lambda period: period[0],
    )

    duration = timedelta(minutes=task['estimated_minutes'])
    maximum = max(1, min(limit, 10))
    slots: list[dict[str, str]] = []
    for period_start, period_end in available_work_periods(local_start, local_end, busy_periods):
        candidate = ceil_to_quarter_hour(period_start)
        while candidate + duration <= period_end and len(slots) < maximum:
            slots.append({
                'start_at': task_datetime_iso(candidate) or '',
                'end_at': task_datetime_iso(candidate + duration) or '',
            })
            candidate += timedelta(minutes=15)
        if len(slots) >= maximum:
            break

    return {
        'task_id': task_id,
        'title': task['title'],
        'estimated_minutes': task['estimated_minutes'],
        'slots': slots,
    }


def plan_task_allocations(
    task_id: str, from_at: datetime, through_at: datetime, distinct_days: int | None = None,
) -> dict[str, Any]:
    task_id = str(uuid.UUID(task_id))
    if distinct_days is not None and not 1 <= distinct_days <= 8:
        raise HTTPException(status_code=422, detail='分ける日数は1〜8日で指定してください。')
    range_start = task_datetime_iso(from_at)
    range_end = task_datetime_iso(through_at)
    if range_start is None or range_end is None or range_end <= range_start:
        raise HTTPException(status_code=422, detail='検索期間が正しくありません。')
    local_start = max(datetime.fromisoformat(range_start), datetime.now(LOCAL_TIMEZONE))
    local_end = datetime.fromisoformat(range_end)
    if local_end - local_start > timedelta(days=31):
        raise HTTPException(status_code=422, detail='空き時間の検索期間は31日以内にしてください。')

    with closing(open_database()) as connection:
        task = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if task is None:
            raise HTTPException(status_code=404, detail='タスクが見つかりません。')
        if task['status'] in {'done', 'cancelled'}:
            raise HTTPException(status_code=409, detail='完了または中止したタスクには時間枠を割り当てられません。')
        if task['estimated_minutes'] is None:
            raise HTTPException(status_code=409, detail='時間枠の計画には見積時間が必要です。')
        if task['due_at']:
            deadline_passed = datetime.fromisoformat(task['due_at']) <= local_start
            local_end = min(local_end, datetime.fromisoformat(task['due_at']))
        else:
            deadline_passed = False
        existing_minutes = sum(
            int((datetime.fromisoformat(row['end_at']) - datetime.fromisoformat(row['start_at'])).total_seconds() // 60)
            for row in connection.execute(
                'SELECT start_at, end_at FROM task_allocations WHERE task_id = ?', (task_id,),
            ).fetchall()
        )
        budget = task['remaining_minutes'] if task['remaining_minutes'] is not None else task['estimated_minutes']
        remaining = max(0, budget - existing_minutes)
        if local_end <= local_start:
            periods: list[tuple[datetime, datetime]] = []
        else:
            busy_events = [event for event in query_events(local_start, local_end) if not event.get('is_cancelled')]
            busy_tasks = connection.execute(
                '''SELECT start_at, end_at FROM task_allocations
                   WHERE start_at < ? AND end_at > ?''',
                (task_datetime_iso(local_end), task_datetime_iso(local_start)),
            ).fetchall()
            busy_periods = sorted(
                [(datetime.fromisoformat(row['start_at']), datetime.fromisoformat(row['end_at']))
                 for row in [*busy_events, *busy_tasks]],
                key=lambda period: period[0],
            )
            periods = available_work_periods(local_start, local_end, busy_periods)

    min_session = task['min_session_minutes'] or 1
    max_session = task['max_session_minutes'] or remaining
    if not task['splittable']:
        exceeds_maximum = (
            task['max_session_minutes'] is not None
            and remaining > task['max_session_minutes']
        )
        if remaining < min_session or exceeds_maximum:
            max_session = 0
        else:
            min_session = max_session = remaining
    allocations: list[dict[str, str | int]] = []
    block_limit = distinct_days or 8
    used_dates: set[Any] = set()
    if distinct_days and task['splittable'] and max_session:
        per_day = -(-remaining // distinct_days)
        max_session = min(max_session, max(per_day + (-per_day % 5), min_session))
    for period_start, period_end in periods:
        if len(allocations) >= block_limit:
            break
        cursor = ceil_to_five_minutes(period_start)
        while remaining > 0 and cursor < period_end and len(allocations) < block_limit:
            if distinct_days and cursor.date() in used_dates:
                break
            capacity = int((period_end - cursor).total_seconds() // 60)
            duration = min(remaining, max_session, capacity)
            leftover = remaining - duration
            if 0 < leftover < min_session:
                duration = remaining - min_session
            if duration < min_session or duration > capacity:
                break
            allocation_end = cursor + timedelta(minutes=duration)
            allocations.append({
                'start_at': task_datetime_iso(cursor) or '',
                'end_at': task_datetime_iso(allocation_end) or '',
                'duration_minutes': duration,
            })
            remaining -= duration
            used_dates.add(cursor.date())
            cursor = ceil_to_five_minutes(allocation_end)
            if not task['splittable'] or max_session == 0:
                break

    result: dict[str, Any] = {
        'task_id': task_id,
        'title': task['title'],
        'estimated_minutes': task['estimated_minutes'],
        'allocated_minutes': sum(int(slot['duration_minutes']) for slot in allocations),
        'unallocated_minutes': remaining,
        'complete': remaining == 0,
        'allocations': allocations,
    }
    if deadline_passed:
        result['reason'] = 'deadline_passed'
        result['message'] = f'このタスクの期限（{task["due_at"]}）は過ぎています。同名の別タスクが無いか確認してください。'
    return result


TARGET_SCHEDULE_RATIO = 0.85


BREAK_MINUTES = 10


DEFAULT_MAX_SESSION_MINUTES = 90


PRIORITY_WEIGHTS = {'deadline': 0.30, 'goal': 0.30, 'urgency': 0.20, 'dependency': 0.10, 'stagnation': 0.10}


def adaptive_break_minutes(focus_level: int | None, duration_minutes: int) -> int:
    # 基本10分を下回らせない。高集中または長時間の作業の後は15分に延ばす。
    if (focus_level or 0) >= 4 or duration_minutes >= 90:
        return BREAK_MINUTES + 5
    return BREAK_MINUTES


def task_priority_score(task: Any, goal_status: str | None, now: datetime, blocks_others: bool = False) -> dict[str, Any]:
    if task['due_at']:
        days_left = (datetime.fromisoformat(task['due_at']) - now).total_seconds() / 86400
        deadline = 100.0 if days_left <= 0 else max(0.0, 100.0 * (1 - days_left / 14))
    else:
        deadline = 0.0
    if goal_status == 'active':
        goal = 100.0
    elif task['project_id']:
        goal = 50.0
    else:
        goal = 0.0
    urgency = {'high': 100.0, 'normal': 50.0, 'low': 0.0}[task['priority']]
    idle_days = (now - datetime.fromisoformat(task['updated_at'])).total_seconds() / 86400
    stagnation = min(100.0, max(0.0, idle_days) / 14 * 100)
    components = {'deadline': deadline, 'goal': goal, 'urgency': urgency, 'dependency': 100.0 if blocks_others else 0.0, 'stagnation': stagnation}
    score = sum(components[name] * weight for name, weight in PRIORITY_WEIGHTS.items())
    return {'score': round(score, 1), 'components': {name: round(value, 1) for name, value in components.items()}}


def plan_week_allocations(from_at: datetime, through_at: datetime) -> dict[str, Any]:
    range_start = task_datetime_iso(from_at)
    range_end = task_datetime_iso(through_at)
    if range_start is None or range_end is None or range_end <= range_start:
        raise HTTPException(status_code=422, detail='検索期間が正しくありません。')
    now = datetime.now(LOCAL_TIMEZONE)
    local_start = max(datetime.fromisoformat(range_start), now)
    local_end = datetime.fromisoformat(range_end)
    if local_end - local_start > timedelta(days=31):
        raise HTTPException(status_code=422, detail='計画期間は31日以内にしてください。')

    with closing(open_database()) as connection:
        rows = connection.execute(
            '''SELECT tasks.*, goals.status AS goal_status FROM tasks
               LEFT JOIN projects ON projects.id = tasks.project_id
               LEFT JOIN goals ON goals.id = projects.goal_id
               WHERE tasks.status IN ('open', 'in_progress')''',
        ).fetchall()
        allocated = {
            row['task_id']: int(row['minutes'])
            for row in connection.execute(
                '''SELECT task_id, SUM((julianday(end_at) - julianday(start_at)) * 1440 + 0.5) AS minutes
                   FROM task_allocations GROUP BY task_id''',
            ).fetchall()
        }
        last_end = {
            row['task_id']: datetime.fromisoformat(row['last_end'])
            for row in connection.execute(
                'SELECT task_id, MAX(end_at) AS last_end FROM task_allocations GROUP BY task_id',
            ).fetchall()
        }
        open_ids = {row['id'] for row in rows}
        prerequisites: dict[str, set[str]] = {}
        for row in connection.execute('SELECT task_id, depends_on_task_id FROM task_dependencies').fetchall():
            if row['task_id'] in open_ids and row['depends_on_task_id'] in open_ids:
                prerequisites.setdefault(row['task_id'], set()).add(row['depends_on_task_id'])
        blocking = {dependency for dependencies in prerequisites.values() for dependency in dependencies}
        free: list[tuple[datetime, datetime]] = []
        if local_end > local_start:
            busy_events = [event for event in query_events(local_start, local_end) if not event.get('is_cancelled')]
            busy_tasks = connection.execute(
                'SELECT start_at, end_at FROM task_allocations WHERE start_at < ? AND end_at > ?',
                (task_datetime_iso(local_end), task_datetime_iso(local_start)),
            ).fetchall()
            busy_periods = sorted(
                [(datetime.fromisoformat(row['start_at']), datetime.fromisoformat(row['end_at']))
                 for row in [*busy_events, *busy_tasks]],
                key=lambda period: period[0],
            )
            free = available_work_periods(local_start, local_end, busy_periods)

    day_available: dict[Any, int] = {}
    for period_start, period_end in free:
        day_available[period_start.date()] = day_available.get(period_start.date(), 0) + int((period_end - period_start).total_seconds() // 60)
    day_cap = {day: int(minutes * TARGET_SCHEDULE_RATIO) // 5 * 5 for day, minutes in day_available.items()}
    day_used = {day: 0 for day in day_available}

    candidates: dict[str, tuple[Any, int, dict[str, Any]]] = {}
    skipped = []
    skipped_ids: set[str] = set()
    for task in rows:
        if task['estimated_minutes'] is None:
            skipped.append({'task_id': task['id'], 'title': task['title'], 'reason': 'missing_estimate'})
            skipped_ids.add(task['id'])
            continue
        budget = task['remaining_minutes'] if task['remaining_minutes'] is not None else task['estimated_minutes']
        remaining = budget - allocated.get(task['id'], 0)
        if remaining <= 0:
            continue
        if task['due_at'] and datetime.fromisoformat(task['due_at']) <= now:
            skipped.append({'task_id': task['id'], 'title': task['title'], 'reason': 'deadline_passed'})
            skipped_ids.add(task['id'])
            continue
        candidates[task['id']] = (task, remaining, task_priority_score(task, task['goal_status'], now, task['id'] in blocking))
    pending = sorted(
        candidates,
        key=lambda task_id: (-candidates[task_id][2]['score'], candidates[task_id][0]['due_at'] is None,
                             candidates[task_id][0]['due_at'] or '', candidates[task_id][0]['created_at']),
    )

    results = []
    incomplete: set[str] = set()
    processed: set[str] = set()
    planned_end = dict(last_end)
    while pending:
        # 前提タスクの配置が済んだものから、優先度の高い順に処理する。
        ready = next((task_id for task_id in pending if all(
            dependency in processed or (dependency not in candidates and dependency not in skipped_ids)
            for dependency in prerequisites.get(task_id, ())
        )), None)
        task_id = ready or pending[0]
        pending.remove(task_id)
        task, remaining, score = candidates[task_id]
        processed.add(task_id)
        blocked_by = [
            dependency for dependency in prerequisites.get(task_id, ())
            if dependency in skipped_ids or dependency in incomplete or (ready is None and dependency not in processed)
        ]
        if blocked_by:
            skipped.append({'task_id': task['id'], 'title': task['title'], 'reason': 'prerequisite_unplanned'})
            incomplete.add(task_id)
            continue
        earliest = max((planned_end[dependency] for dependency in prerequisites.get(task_id, ()) if dependency in planned_end), default=None)
        due = datetime.fromisoformat(task['due_at']) if task['due_at'] else None
        min_session = task['min_session_minutes'] or 5
        max_session = task['max_session_minutes'] or (DEFAULT_MAX_SESSION_MINUTES if task['splittable'] else remaining)
        if not task['splittable']:
            max_session = remaining if remaining <= max_session else 0
            min_session = remaining
        total = remaining
        allocations: list[dict[str, str | int]] = []
        while remaining > 0 and max_session:
            placed = False
            for index, (period_start, period_end) in enumerate(free):
                cursor = ceil_to_five_minutes(max(period_start, earliest) if earliest else period_start)
                limit = min(period_end, due) if due else period_end
                day = period_start.date()
                capacity = int((limit - cursor).total_seconds() // 60)
                duration = min(remaining, max_session, capacity, day_cap.get(day, 0) - day_used.get(day, 0))
                if duration < remaining:
                    duration = duration // 5 * 5
                leftover = remaining - duration
                if 0 < leftover < min_session:
                    duration = (remaining - min_session) // 5 * 5
                if duration < min_session or duration <= 0 or not task['splittable'] and duration != remaining:
                    continue
                block_end = cursor + timedelta(minutes=duration)
                break_minutes = adaptive_break_minutes(task['focus_level'], duration)
                allocations.append({
                    'start_at': task_datetime_iso(cursor) or '',
                    'end_at': task_datetime_iso(block_end) or '',
                    'duration_minutes': duration,
                    'break_after_minutes': break_minutes,
                })
                replacement = []
                if cursor > period_start:
                    replacement.append((period_start, cursor))
                resume = ceil_to_five_minutes(block_end + timedelta(minutes=break_minutes))
                if resume < period_end:
                    replacement.append((resume, period_end))
                free[index:index + 1] = replacement
                day_used[day] = day_used.get(day, 0) + duration
                remaining -= duration
                placed = True
                break
            if not placed:
                break
        if remaining > 0:
            incomplete.add(task_id)
        if allocations:
            planned_end[task_id] = max(datetime.fromisoformat(str(slot['end_at'])) for slot in allocations)
        results.append({
            'task_id': task['id'],
            'title': task['title'],
            'priority_score': score['score'],
            'score_components': score['components'],
            'depends_on': sorted(prerequisites.get(task_id, ())),
            'estimated_minutes': task['estimated_minutes'],
            'allocated_minutes': total - remaining,
            'unallocated_minutes': remaining,
            'complete': remaining == 0,
            'allocations': allocations,
        })
    results.sort(key=lambda item: -item['priority_score'])

    days = [
        {
            'date': day.isoformat(),
            'available_minutes': day_available[day],
            'planned_minutes': day_used[day],
            'ratio': round(day_used[day] / day_available[day], 2) if day_available[day] else 0,
        }
        for day in sorted(day_available)
    ]
    return {
        'from_at': task_datetime_iso(local_start),
        'through_at': task_datetime_iso(local_end),
        'target_schedule_ratio': TARGET_SCHEDULE_RATIO,
        'break_minutes': BREAK_MINUTES,
        'tasks': results,
        'skipped': skipped,
        'days': days,
    }
