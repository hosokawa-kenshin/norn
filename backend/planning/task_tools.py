import uuid
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from backend.planning.task_allocation import (
    find_task_slots,
    plan_task_allocations,
    plan_week_allocations,
)
from backend.planning.task_models import TaskAllocationPayload, TaskPayload, TaskUpdate
from backend.planning.tasks import (
    create_task_allocation_record,
    create_task_record,
    delete_task_record,
    query_tasks,
    schedule_task_record,
    task_allocation_ids,
    unschedule_task_record,
    update_task_record,
)


TASK_TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'list_tasks',
            'description': 'NORNのタスクを検索する。状態、期限、プロジェクトで絞り込める。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'status': {'type': 'string', 'enum': ['open', 'in_progress', 'done', 'cancelled']},
                    'due_before': {'type': 'string', 'format': 'date-time'},
                    'project_id': {'type': 'string'},
                },
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'create_task',
            'description': 'ユーザーの明確な依頼、または本人の「しなきゃ」「する必要がある」など具体的な未完了作業の実行意思からタスクを追加する。作成前にlist_tasksで重複を確認する。期限、見積時間、優先度は明示された場合だけ指定し、時間未定でも登録する。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string', 'minLength': 1, 'maxLength': 160},
                    'project_id': {'type': 'string'},
                    'description': {'type': 'string', 'maxLength': 4000},
                    'due_at': {'type': 'string', 'format': 'date-time'},
                    'estimated_minutes': {'type': 'integer', 'minimum': 1, 'maximum': 1440},
                    'priority': {'type': 'string', 'enum': ['low', 'normal', 'high']},
                },
                'required': ['title'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'update_task',
            'description': '特定済みのNORNタスクをユーザー依頼に従って更新する。自動登録済みの作業が後の会話で具体化した場合も、重複作成せず更新する。task_idは検索結果のidを使う。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'project_id': {'type': 'string'},
                    'title': {'type': 'string', 'minLength': 1, 'maxLength': 160},
                    'description': {'type': 'string', 'maxLength': 4000},
                    'due_at': {'type': 'string', 'format': 'date-time'},
                    'estimated_minutes': {'type': 'integer', 'minimum': 1, 'maximum': 1440},
                    'priority': {'type': 'string', 'enum': ['low', 'normal', 'high']},
                    'status': {'type': 'string', 'enum': ['open', 'in_progress', 'done', 'cancelled']},
                },
                'required': ['task_id'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'complete_task',
            'description': '特定済みのNORNタスクを完了にする。task_idは検索結果のidを使う。',
            'parameters': {
                'type': 'object',
                'properties': {'task_id': {'type': 'string'}},
                'required': ['task_id'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'delete_task',
            'description': 'ユーザーが依頼した特定のNORNタスクを削除する。task_idは検索結果のidを使う。',
            'parameters': {
                'type': 'object',
                'properties': {'task_id': {'type': 'string'}},
                'required': ['task_id'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'find_task_slots',
            'description': '指定期間からタスクに合う空き時間を検索する。予定や他のタスク時間枠との重複を避け、作業時間内の候補だけを返す。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'from_at': {'type': 'string', 'format': 'date-time'},
                    'through_at': {'type': 'string', 'format': 'date-time'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10},
                },
                'required': ['task_id', 'from_at', 'through_at'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'plan_task_allocations',
            'description': '指定期間におけるタスクの複数作業枠案を読み取り専用で計算する。空き時間・作業時間・期限・分割条件を守る。保存は行わない。「N日に分けて」ならdistinct_daysにNを渡す。同名タスクが複数ある場合は期限切れでないものを選ぶ。複数枠を配置する場合は各枠をcreate_task_allocationの操作としてapply_scheduleへ渡す（承認なしで保存される）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'from_at': {'type': 'string', 'format': 'date-time'},
                    'through_at': {'type': 'string', 'format': 'date-time'},
                    'distinct_days': {'type': 'integer', 'minimum': 1, 'maximum': 8, 'description': '「N日に分けて」と頼まれたときのN。1日1枠ずつ、合計をN日へ均等に配分する。'},
                },
                'required': ['task_id', 'from_at', 'through_at'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'plan_week_allocations',
            'description': '週間など指定期間で、未完了の複数タスクを優先度順（期限30%・目標貢献30%・緊急性20%・依存10%・停滞10%）に、1日の利用可能時間の85%以内・作業間の休憩10分込みで配置する案を読み取り専用で計算する。保存は行わない。週間の配置案を内容確認だけしたいときに使う。ユーザーが配置を求めたら、操作を自分で組み立てずschedule_week_planを使う（承認なしで保存される）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'from_at': {'type': 'string', 'format': 'date-time'},
                    'through_at': {'type': 'string', 'format': 'date-time'},
                },
                'required': ['from_at', 'through_at'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'schedule_task',
            'description': '空き時間検索結果から選んだ開始時刻にタスクを1枠だけ割り当てる。所要時間はタスクの見積時間を使う。「N日に分けて」「振り分けて」「複数日に」「次の三日」など複数枠への分割を頼まれたときは使わず、plan_task_allocations（distinct_days=N）の結果をapply_scheduleで保存する。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'start_at': {'type': 'string', 'format': 'date-time'},
                },
                'required': ['task_id', 'start_at'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'unschedule_task',
            'description': 'タスクに割り当てた時間枠を解除する。タスク本体は削除しない。',
            'parameters': {
                'type': 'object',
                'properties': {'task_id': {'type': 'string'}},
                'required': ['task_id'],
                'additionalProperties': False,
            },
        },
    },
]


def execute_task_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == 'list_tasks':
            if not set(arguments) <= {'status', 'due_before', 'project_id'}:
                raise ValueError('許可されていない検索条件です。')
            due_before = datetime.fromisoformat(arguments['due_before']) if arguments.get('due_before') else None
            return {
                'ok': True,
                'tasks': query_tasks(arguments.get('status'), due_before, arguments.get('project_id')),
            }

        if name == 'create_task':
            if not set(arguments) <= {
                'title', 'project_id', 'description', 'due_at', 'estimated_minutes', 'priority'
            }:
                raise ValueError('許可されていないタスク項目が含まれています。')
            task = create_task_record(TaskPayload(**arguments))
            due_text = f'、期限は{task["due_at"]}' if task['due_at'] else ''
            return {
                'ok': True,
                'task': task,
                'summary': f'タスク「{task["title"]}」を追加しました{due_text}。',
            }

        if name == 'find_task_slots':
            if not set(arguments) <= {'task_id', 'from_at', 'through_at', 'limit'}:
                raise ValueError('許可されていない検索条件です。')
            if not {'task_id', 'from_at', 'through_at'} <= set(arguments):
                raise ValueError('タスクIDと検索期間を指定してください。')
            slots = find_task_slots(
                arguments['task_id'],
                datetime.fromisoformat(arguments['from_at']),
                datetime.fromisoformat(arguments['through_at']),
                int(arguments.get('limit', 5)),
            )
            slots['ok'] = True
            return slots

        if name == 'plan_task_allocations':
            if not {'task_id', 'from_at', 'through_at'} <= set(arguments) <= {'task_id', 'from_at', 'through_at', 'distinct_days'}:
                raise ValueError('タスクIDと検索期間を指定してください。')
            plan = plan_task_allocations(
                arguments['task_id'],
                datetime.fromisoformat(arguments['from_at']),
                datetime.fromisoformat(arguments['through_at']),
                int(arguments['distinct_days']) if arguments.get('distinct_days') is not None else None,
            )
            plan['ok'] = True
            return plan

        if name == 'plan_week_allocations':
            if set(arguments) != {'from_at', 'through_at'}:
                raise ValueError('計画期間を指定してください。')
            plan = plan_week_allocations(
                datetime.fromisoformat(arguments['from_at']),
                datetime.fromisoformat(arguments['through_at']),
            )
            plan['ok'] = True
            return plan

        if name == 'create_task_allocation':
            if set(arguments) != {'task_id', 'start_at', 'end_at'}:
                raise ValueError('タスクIDと作業枠の開始・終了時刻を指定してください。')
            allocation = create_task_allocation_record(
                arguments['task_id'],
                TaskAllocationPayload(
                    start_at=datetime.fromisoformat(arguments['start_at']),
                    end_at=datetime.fromisoformat(arguments['end_at']),
                ),
            )
            return {
                'ok': True,
                'allocation': allocation,
                'summary': f'タスク「{allocation["title"]}」の作業枠を{allocation["start_at"]}〜{allocation["end_at"]}に追加しました。',
            }

        if name == 'schedule_task':
            if set(arguments) != {'task_id', 'start_at'}:
                raise ValueError('タスクIDと開始時刻を指定してください。')
            allocation = schedule_task_record(arguments['task_id'], datetime.fromisoformat(arguments['start_at']))
            return {
                'ok': True,
                'allocation': allocation,
                'summary': f'タスク「{allocation["title"]}」を{allocation["start_at"]}に割り当てました。',
            }

        if name == 'unschedule_task':
            if set(arguments) != {'task_id'}:
                raise ValueError('タスクIDのみ指定してください。')
            removed_ids = task_allocation_ids(str(uuid.UUID(arguments['task_id'])))
            removed = unschedule_task_record(arguments['task_id'])
            return {
                'ok': True,
                'removed_allocation_ids': removed_ids,
                'summary': f'タスクの時間枠{len(removed_ids)}件を解除しました。' if removed else 'このタスクに時間枠は設定されていません。',
            }

        if name in {'update_task', 'complete_task', 'delete_task'}:
            task_id = str(uuid.UUID(arguments.get('task_id', '')))
            if name == 'complete_task':
                if set(arguments) != {'task_id'}:
                    raise ValueError('タスクIDのみ指定してください。')
                task = update_task_record(task_id, TaskUpdate(status='done'))
                return {'ok': True, 'task': task, 'summary': f'タスク「{task["title"]}」を完了にしました。'}
            if name == 'delete_task':
                if set(arguments) != {'task_id'}:
                    raise ValueError('タスクIDのみ指定してください。')
                removed_ids = task_allocation_ids(task_id)
                title = delete_task_record(task_id)
                return {'ok': True, 'removed_allocation_ids': removed_ids, 'summary': f'タスク「{title}」を削除しました。'}

            changes = set(arguments) - {'task_id'}
            allowed = {
                'title', 'project_id', 'description', 'due_at', 'estimated_minutes', 'priority', 'status'
            }
            if not changes or not changes <= allowed:
                raise ValueError('更新するタスク項目を指定してください。')
            task = update_task_record(task_id, TaskUpdate(**{key: value for key, value in arguments.items() if key != 'task_id'}))
            return {'ok': True, 'task': task, 'summary': f'タスク「{task["title"]}」を更新しました。'}

        return {'ok': False, 'error': '許可されていないタスク操作です。'}
    except HTTPException as error:
        return {'ok': False, 'error': error.detail}
    except (ValueError, TypeError, KeyError) as error:
        return {'ok': False, 'error': f'タスク操作の引数が不正です: {error}'}
