import asyncio
import json
import re
from datetime import date, datetime, time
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
    estimated_minutes: int | None = Field(default=None, ge=1, le=1440)
    estimate_evidence: str = ''
    continue_dialogue: bool = False


AUTOMATIC_TASK_PROMPT = (
    '会話から現実のユーザー本人がこれから行う具体的な未完了作業を判定する。会話を演じずJSONだけを返す。'
    '「しなきゃ」「する必要がある」「しないといけない」など必要性・実行意思が明確なら登録依頼なしでも対象とする。'
    '最新のuser発言を判断対象とし、直近の会話は指示語や作業対象の補完だけに使う。assistantの提案だけから作業を作らない。'
    '否定、登録拒否、単なる質問、仮定、引用、他人の作業、完了済み、願望だけの雑談、架空の演技はactionsを空にする。'
    'タスクの登録依頼を対象とする。ただし実施日時を指定した予定の登録は通常の会話処理に任せる。タスクの時間枠は作成しない。'
    '予定・目標・プロジェクトの登録や、削除・完了などの操作はこの判定では扱わず、通常の会話処理へ任せる。'
    '食事・会議等の時間を確保する出来事は通常の予定であり、自動タスクとして登録しない。'
    '直前に登録したタスクの所要時間への返答は対象が一意なら既存task_idに紐付ける。'
    '既存タスクと同じ目的・対象ならそのtask_idを使う。単に同じ作業を言い直しただけならactionsは空。'
    '会話中の登録済み作業について曲名・対象が後で具体化した場合は既存task_idと具体化したtitleを返す。'
    '追加の場合のみtask_idをnullにする。最大3件。タイトルは実作業を短く表す。'
    'evidenceには必ず最新user発言から根拠をそのまま引用する。'
    '期限や所要時間は本人が明示した場合だけ設定し、未指定はnull。'
    '「今日やりたい」「今日がいい」は締切ではない。due_dateは「今日中に終える」「明日まで」等、締切が明示された場合だけ設定する。'
    'due_evidenceとestimate_evidenceにはそれぞれ最新発言中の日付・時間の根拠をそのまま入れる。'
    '優先度、プロジェクト、説明、架空の予定は補わない。形式は'
    '{"actions":[{"title":"作業名","task_id":null,"evidence":"最新発言の根拠",'
    '"due_date":null,"due_evidence":"","estimated_minutes":null,"estimate_evidence":"","continue_dialogue":false}]}。'
    '同じ最新発言に食事等の予定追加や複数対象の再調整など他の操作が含まれる場合はcontinue_dialogueをtrueにし、タスク保存だけで返答を終了させない。'
    '複数予定の再調整への了承、assistant提案だけからの時間の補完はこの判定では扱わず、actionsを空にして通常のツール経路へ任せる。'
    '名前の訂正だけなら過去の所要時間を再設定しない。'
)


automatic_task_lock = asyncio.Lock()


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
            'existing_tasks': [{key: task[key] for key in ('id', 'title', 'due_at', 'estimated_minutes')}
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
            results.append(result)
            if intent.continue_dialogue:
                results[-1]['continue_dialogue'] = True
        return results
