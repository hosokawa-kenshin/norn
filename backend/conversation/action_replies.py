import json
import re
from datetime import datetime
from typing import Any

from backend.core.settings import LOCAL_TIMEZONE
from backend.schedule.actions import schedule_snapshot


ACTION_COMPLETION_PATTERN = re.compile(
    r'(?:登録|追加|保存|変更|移動|更新|削除|解除|割り当て|割当|確保|延長|反映|設定|入れ|組み直|組みなお|組ん)'
    r'[^。！？\n]{0,28}(?:しました|ました|したよ|したから|ておいた|ておきました|ておくね|ておくよ|できた|できました|完了|済み|たよ|でおいた|でおきました|めた)'
)


def has_action_completion(text: str) -> bool:
    clauses = re.split(r'[。！？\n]|けど|ですが|ものの', text)
    return any(ACTION_COMPLETION_PATTERN.search(clause) and not re.search(r'失敗|できな|できません|していません|未登録|未反映|未確定', clause) for clause in clauses)


def split_allocation_applied_reply(proposal: dict[str, Any]) -> str | None:
    if proposal.get('state') != 'applied' or not proposal.get('ok'):
        return None
    actions = proposal.get('actions') or []
    if not actions or any(action.get('name') != 'create_task_allocation' for action in actions):
        return None
    try:
        slots = [json.loads(action['arguments_json']) for action in actions]
        task_ids = {slot['task_id'] for slot in slots}
        if len(task_ids) == 1 and len(actions) < 2:
            return None
        titles = {task['id']: task['title'] for task in         schedule_snapshot(include_inactive=True)['tasks']}
        if not task_ids <= set(titles):
            return None
        weekdays = '月火水木金土日'

        def describe(slot: dict[str, Any]) -> str:
            start = datetime.fromisoformat(slot['start_at']).astimezone(LOCAL_TIMEZONE)
            end = datetime.fromisoformat(slot['end_at']).astimezone(LOCAL_TIMEZONE)
            minutes = int((end - start).total_seconds() // 60)
            return f'{start.month}/{start.day}({weekdays[start.weekday()]}) {start:%H:%M}〜{end:%H:%M}（{minutes}分）'

        if len(task_ids) == 1:
            title = titles[next(iter(task_ids))]
            lines = [f'・{describe(slot)}' for slot in sorted(slots, key=lambda item: item['start_at'])]
            return f'「{title}」を{len(lines)}回に分けて配置したよ。\n' + '\n'.join(lines)
        sections = []
        for task_id in sorted(task_ids, key=lambda value: min(slot['start_at'] for slot in slots if slot['task_id'] == value)):
            lines = [f'  ・{describe(slot)}' for slot in sorted((slot for slot in slots if slot['task_id'] == task_id), key=lambda item: item['start_at'])]
            sections.append(f'「{titles[task_id]}」\n' + '\n'.join(lines))
        notes = ''.join(f'\n※{note}' for note in proposal.get('plan_notes') or [])
        return f'{len(task_ids)}件のタスクを優先度順に配置したよ。作業の合間に休憩も入れてあるよ。\n' + '\n'.join(sections) + notes
    except (KeyError, ValueError, TypeError):
        return None


def deterministic_action_reply(results: list[dict[str, Any]]) -> str | None:
    read_only_tools = {'list_events', 'list_tasks', 'find_task_slots', 'plan_task_allocations', 'plan_week_allocations'}
    supported_tools = {'create_event', 'update_event', 'create_task', 'update_task', 'schedule_task'}
    actions = []
    for result in results:
        tool = result.get('tool')
        if tool in read_only_tools:
            if not result.get('ok'):
                return None
            continue
        if not result.get('ok') or result.get('continue_dialogue') :
            return None
        if tool in supported_tools or tool is None and result.get('task'):
            actions.append(result)
        else:
            return None
    if len(actions) != 1:
        return None

    action = actions[0]
    tool = action.get('tool')
    summary = action.get('summary')
    if not isinstance(summary, str) or not summary.strip():
        return None
    if tool == 'update_task':
        changed_fields = set(action.get('arguments') or {}) - {'task_id'}
        if not changed_fields or not changed_fields <= {'title', 'description', 'priority', 'project_id'}:
            return None
    if tool == 'create_task' and not action.get('scheduling'):
        return None
    if tool == 'update_event' and 'recurrence' in (action.get('arguments') or {}):
        return None

    snapshot = schedule_snapshot(include_inactive=True)
    tasks_by_id = {task['id']: task for task in snapshot['tasks']}
    events_by_id = {event['id']: event for event in snapshot['events']}
    task = action.get('task')
    allocation = action.get('allocation')
    event = action.get('event')
    if tool in {'create_event', 'update_event'}:
        if not isinstance(event, dict):
            return None
        persisted = events_by_id.get(event.get('id'))
        if not persisted or persisted['title'] != event.get('title') or persisted['start_at'] != event.get('start_at') or persisted['end_at'] != event.get('end_at'):
            return None
        if persisted.get('recurrence_json') != '[]' or persisted.get('recurring_event_id'):
            return None
    elif tool == 'schedule_task':
        if not isinstance(allocation, dict):
            return None
        persisted = tasks_by_id.get(allocation.get('task_id'))
        if not persisted or any(persisted.get(key) != allocation.get(value) for key, value in (
            ('title', 'title'), ('scheduled_start', 'start_at'), ('scheduled_end', 'end_at')
        )):
            return None
    else:
        if not isinstance(task, dict):
            return None
        persisted = tasks_by_id.get(task.get('id'))
        task_fields = ('title', 'status', 'estimated_minutes', 'due_at')
        if tool is not None:
            task_fields += ('scheduled_start', 'scheduled_end')
        if not persisted or any(key not in task or persisted.get(key) != task[key] for key in task_fields):
            return None

    reply = summary.strip()
    scheduling = action.get('scheduling') or {}
    if scheduling.get('state') == 'unavailable':
        return None
    if scheduling.get('state') == 'needs_estimate':
        if (task.get('estimated_minutes') is not None
                or persisted.get('scheduled_start') is not None
                or persisted.get('scheduled_end') is not None):
            return None
        reply += ' 所要時間は何分くらいにしますか？'
        preferred_start = scheduling.get('preferred_start')
        preferred_date = scheduling.get('preferred_date')
        if preferred_start:
            reply += f' 開始希望は{preferred_start}ですね。'
        elif preferred_date:
            reply += f' 希望日は{preferred_date}ですね。'
    elif scheduling.get('state') == 'scheduled':
        start_at = scheduling.get('start_at')
        end_at = scheduling.get('end_at')
        if (not isinstance(start_at, str) or not isinstance(end_at, str)
                or persisted.get('scheduled_start') != start_at
                or persisted.get('scheduled_end') != end_at):
            return None
        if start_at not in reply:
            reply += f' 作業枠は{start_at}〜{end_at}です。'
    elif scheduling.get('state') == 'deferred':
        reply += ' 時間枠の設定は保留しています。'
    elif scheduling:
        return None
    if tool is None and not scheduling:
        return None
    return reply
