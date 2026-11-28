import asyncio
import json
import re
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, Field

from backend.conversation.llm_client import post_llm_request
from backend.conversation.llm_limits import check_llm_available, check_llm_response
from backend.core import settings
from backend.core.settings import LLM_API_KEY, LLM_BASE_URL, logger
from backend.core.settings import LOCAL_TIMEZONE
from backend.planning.task_tools import execute_task_tool


class AutomaticTaskIntent(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    evidence: str = Field(min_length=1, max_length=4000)
    task_id: str | None = None
    due_date: date | None = None
    due_evidence: str = ''
    preferred_date: date | None = None
    preferred_date_evidence: str = ''
    estimated_minutes: int | None = Field(default=None, ge=1, le=1440)
    estimate_evidence: str = ''
    start_at: datetime | None = None
    start_evidence: str = ''
    defer_scheduling: bool = False
    defer_evidence: str = ''
    continue_dialogue: bool = False


AUTOMATIC_TASK_PROMPT = (
    '会話から現実のユーザー本人がこれから行う具体的な未完了作業を判定する。会話を演じずJSONだけを返す。'
    '「しなきゃ」「する必要がある」「しないといけない」など必要性・実行意思が明確なら登録依頼なしでも対象とする。'
    '最新のuser発言を判断対象とし、直近の会話は指示語や作業対象の補完だけに使う。assistantの提案だけから作業を作らない。'
    '否定、登録拒否、単なる質問、仮定、引用、他人の作業、完了済み、願望だけの雑談、架空の演技はactionsを空にする。'
    'タスクの登録依頼や、希望日時に続く「作業名を追加して」も対象とし、先に話した希望日時を引き継いで保存する。'
    '予定・目標・プロジェクトの登録や、削除・完了などの操作はこの判定では扱わず、通常の会話処理へ任せる。'
    '食事・会議等の時間を確保する出来事は通常の予定であり、自動タスクとして登録しない。'
    'ただし直前に登録したタスクの所要時間・希望日時への返答や、既存タスクへの時間割当の依頼は、この判定で既存task_idに紐付ける。'
    '「30分」「明日の14時から」「空いている時間で」のような短い返答でも、会話から対象タスクが一意なら扱う。対象が曖昧ならactionsを空にして確認を会話側に任せる。'
    '既存タスクと同じ目的・対象ならそのtask_idを使う。単に同じ作業を言い直しただけならactionsは空。'
    '会話中の登録済み作業について曲名・対象が後で具体化した場合は既存task_idと具体化したtitleを返す。'
    '追加の場合のみtask_idをnullにする。最大3件。タイトルは実作業を短く表す。'
    'evidenceには必ず最新user発言から根拠をそのまま引用する。'
    '期限や所要時間は本人が明示した場合だけ設定し、未指定はnull。'
    '「今日やりたい」「今日がいい」は締切ではなく実施希望日。preferred_dateをYYYY-MM-DDにしpreferred_date_evidenceにuserの根拠を引用する。'
    'due_dateは「今日中に終える」「明日まで」等、締切が明示された場合だけ設定する。実施希望日は同じ依頼の直近user発言から引き継げる。'
    'due_evidenceとestimate_evidenceにはそれぞれ最新発言中の日付・時間の根拠をそのまま入れる。'
    '開始日時が明示されていればstart_atをタイムゾーン付きISO8601にし、start_evidenceに根拠を引用する。未指定の開始時刻は補わない。'
    '作業名や所要時間を後から答えた場合、直前の日時だけの発言を含め、同じ依頼について直近のuser発言で指定済みの希望日時も引き継ぐ。その根拠は該当user発言から引用する。最新の日時指定を優先する。'
    '時間割当は後で・不要と本人が述べた場合はdefer_schedulingをtrueにしdefer_evidenceへ最新発言の根拠を引用する。'
    '優先度、プロジェクト、説明、架空の予定は補わない。形式は'
    '{"actions":[{"title":"作業名","task_id":null,"evidence":"最新発言の根拠",'
    '"due_date":null,"due_evidence":"","preferred_date":null,"preferred_date_evidence":"","estimated_minutes":null,"estimate_evidence":"",'
    '"start_at":null,"start_evidence":"","defer_scheduling":false,"defer_evidence":"","continue_dialogue":false}]}。'
    '同じ最新発言に食事等の予定追加や複数対象の再調整など他の操作が含まれる場合はcontinue_dialogueをtrueにし、タスク保存だけで返答を終了させない。'
    '複数予定の再調整への了承、assistant提案だけからの時間の補完はこの判定では扱わず、actionsを空にして通常のツール経路へ任せる。'
    '名前の訂正だけなら過去の開始日時や所要時間を再設定しない。開始日時を変える明示的な依頼がある場合だけstart_atを設定する。'
)


automatic_task_lock = asyncio.Lock()


def allocate_automatic_task(result, intent, latest, user_messages):
    if not result.get('ok') or not result.get('task'):
        return result
    task = result['task']
    if intent.defer_scheduling and intent.defer_evidence.strip() and intent.defer_evidence in latest:
        result['scheduling'] = {'state': 'deferred'}
        return result
    preferred = intent.start_at if (
        intent.start_at is not None and intent.start_evidence.strip()
        and any(intent.start_evidence in text for text in user_messages)
    ) else None
    if preferred is not None and preferred.tzinfo is None:
        preferred = preferred.replace(tzinfo=LOCAL_TIMEZONE)
    preferred_day = intent.preferred_date if intent.preferred_date_evidence.strip() and any(intent.preferred_date_evidence in text for text in user_messages) else None
    if task['estimated_minutes'] is None:
        result['scheduling'] = {'state': 'needs_estimate', 'preferred_start': preferred.isoformat() if preferred else None,
                                'preferred_date': preferred_day.isoformat() if preferred_day else None}
        return result
    if task.get('scheduled_start') and preferred is None and preferred_day is None:
        result['scheduling'] = {'state': 'scheduled', 'start_at': task['scheduled_start'], 'end_at': task['scheduled_end'], 'unchanged': True}
        return result
    if preferred is not None:
        start = preferred.isoformat()
    else:
        now = datetime.now(LOCAL_TIMEZONE)
        search_from = max(now, datetime.combine(preferred_day, time.min, LOCAL_TIMEZONE)) if preferred_day else now
        through = datetime.fromisoformat(task['due_at']) if task.get('due_at') else now
        if preferred_day:
            through = datetime.combine(preferred_day, time(23, 59, 59), LOCAL_TIMEZONE)
            if task.get('due_at'):
                through = min(through, datetime.fromisoformat(task['due_at']))
        elif not task.get('due_at'):
            business_days = 0
            while business_days < 5:
                through += timedelta(days=1)
                if through.weekday() < 5:
                    business_days += 1
            through = through.replace(hour=23, minute=59, second=59, microsecond=0)
        through = min(through, now + timedelta(days=31))
        if through <= search_from:
            result['scheduling'] = {'state': 'unavailable', 'error': '期限を過ぎているため時間枠を割り当てられません。'}
            return result
        available = execute_task_tool('find_task_slots', {
            'task_id': task['id'], 'from_at': search_from.isoformat(), 'through_at': through.isoformat(), 'limit': 1,
        })
        if not available.get('ok') or not available.get('slots'):
            result['scheduling'] = {'state': 'unavailable', 'error': available.get('error', '期限内に割り当てられる空き時間がありません。')}
            return result
        start = available['slots'][0]['start_at']
    scheduled = execute_task_tool('schedule_task', {'task_id': task['id'], 'start_at': start})
    if scheduled.get('ok'):
        allocation = scheduled['allocation']
        result['scheduling'] = {'state': 'scheduled', 'start_at': allocation['start_at'], 'end_at': allocation['end_at']}
        result['summary'] = result.get('summary', '') + scheduled['summary']
    else:
        result['scheduling'] = {'state': 'unavailable', 'error': scheduled.get('error'), 'preferred_start': start}
        search_start = max(datetime.fromisoformat(start), datetime.now(LOCAL_TIMEZONE))
        search_end = search_start + timedelta(days=7)
        if task.get('due_at'):
            search_end = min(search_end, datetime.fromisoformat(task['due_at']))
        if search_end > search_start:
            available = execute_task_tool('find_task_slots', {
                'task_id': task['id'], 'from_at': search_start.isoformat(),
                'through_at': search_end.isoformat(), 'limit': 3,
            })
            result['scheduling']['alternatives'] = available.get('slots', []) if available.get('ok') else []
    return result


async def prepare_automatic_tasks(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    check_llm_available()
    latest = next((message['content'] for message in reversed(messages) if message['role'] == 'user'), '')
    if not latest.strip():
        return []
    if re.search(r'提案|案(?:を|が|に)|組み直|組みなお|組み替|再調整|再計画|スケジュール|ずら|移動|その後|ご飯の後|食事の後|動か', latest):
        return []
    async with automatic_task_lock:
        existing = execute_task_tool('list_tasks', {}).get('tasks', [])
        existing = [task for task in existing if task['status'] in {'open', 'in_progress'}]
        context = {
            'now': datetime.now(LOCAL_TIMEZONE).isoformat(timespec='minutes'),
            'conversation': [message for message in messages if message['role'] in {'user', 'assistant'}][-8:],
            'existing_tasks': [{key: task[key] for key in ('id', 'title', 'due_at', 'estimated_minutes', 'scheduled_start', 'scheduled_end')}
                               for task in existing],
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=10)) as client:
                check_llm_available()
                response = await post_llm_request(
                    client,
                    f'{LLM_BASE_URL}/chat/completions',
                    headers={'Authorization': f'Bearer {LLM_API_KEY}'} if LLM_API_KEY else {},
                    json={
                        'model': settings.LLM_MODEL, 'temperature': 0,
                        'response_format': {'type': 'json_object'},
                        'messages': [
                            {'role': 'system', 'content': AUTOMATIC_TASK_PROMPT},
                            {'role': 'user', 'content': json.dumps(context, ensure_ascii=False)},
                        ],
                    },
                )
            check_llm_response(response)
            response.raise_for_status()
            data = json.loads(response.json()['choices'][0]['message']['content'])
            actions = data['actions']
            if not isinstance(actions, list) or len(actions) > 3:
                raise ValueError('Invalid automatic task actions')
            intents = [AutomaticTaskIntent.model_validate(action) for action in actions]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
            logger.warning('Automatic task detection failed; continuing conversation without automatic changes')
            return [{'ok': False, 'error': '自動タスク判定に失敗したため自動保存は行っていません。'}]
        results = []
        by_id = {task['id']: task for task in existing}
        for intent in intents:
            if not intent.evidence.strip() or intent.evidence not in latest:
                continue
            if intent.task_id and intent.task_id not in by_id:
                continue
            arguments: dict[str, Any] = {'title': intent.title}
            if intent.due_date is not None and intent.due_evidence.strip() and intent.due_evidence in latest:
                arguments['due_at'] = datetime.combine(intent.due_date, time(23, 59, 59), LOCAL_TIMEZONE).isoformat()
            if intent.estimated_minutes is not None and intent.estimate_evidence.strip() and intent.estimate_evidence in latest:
                arguments['estimated_minutes'] = intent.estimated_minutes
            if intent.task_id:
                task = by_id[intent.task_id]
                changes = {key: value for key, value in arguments.items() if task.get(key) != value}
                result = execute_task_tool('update_task', {'task_id': intent.task_id, **changes}) if changes else {'ok': True, 'task': task}
            else:
                normalized = re.sub(r'\s+', '', intent.title).casefold()
                if any(re.sub(r'\s+', '', task['title']).casefold() == normalized for task in by_id.values()):
                    continue
                result = execute_task_tool('create_task', arguments)
            if result.get('ok') and result.get('task'):
                by_id[result['task']['id']] = result['task']
            user_messages = [message['content'] for message in messages if message['role'] == 'user'][-8:]
            if intent.task_id and set(changes) <= {'title'} and intent.start_at is None and intent.preferred_date is None and result.get('task', {}).get('scheduled_start'):
                result['scheduling'] = {'state': 'scheduled', 'start_at': result['task']['scheduled_start'], 'end_at': result['task']['scheduled_end'], 'unchanged': True}
                results.append(result)
            else:
                results.append(allocate_automatic_task(result, intent, latest, user_messages))
            if intent.continue_dialogue:
                results[-1]['continue_dialogue'] = True
        return results
