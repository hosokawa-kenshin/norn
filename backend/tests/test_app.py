import asyncio
import base64
import json
import sqlite3
import stat
import struct
import uuid
from contextlib import closing
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import httpx
import pytest

from backend import main as norn_app
from backend.conversation import chat as chat_module
from backend.conversation import prompts as chat_prompts
from backend.memory import consolidation
from backend.core import database as database_module
from backend.schedule import events as events_module
from backend.integrations import google_calendar as google_calendar_module
from backend.memory import service as memory_module
from backend.memory import storage as memory_files
from backend.planning import goals as planning_module
from backend.core import settings as settings_module
from backend.planning import task_allocation as allocation_module
from backend.planning import task_tools
from backend.schedule import reminders as reminders_module
from backend.schedule import actions as actions_module
from backend.planning import routines as routines_module
from backend.planning import routine_planning as routine_planning_module
from backend.activity import tools as execution_tools_module
from backend.conversation import llm_limits as llm_limits_module
from backend.voice import stt as voice_module
from backend.voice import tts as tts_module
from backend.voice import wake as wake_module
from backend.schedule import work_calendar as work_calendar_module
from starlette.websockets import WebSocketDisconnect


@pytest.fixture(autouse=True)
def isolated_llm_limits(monkeypatch):
    monkeypatch.setattr(llm_limits_module, 'blocked_until', 0.0)


@pytest.fixture(autouse=True)
def isolated_memory_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(memory_files, 'MEMORY_DIR', tmp_path / 'memory')

    async def idle_worker():
        await asyncio.Event().wait()

    monkeypatch.setattr(norn_app, 'memory_worker', idle_worker)


@pytest.fixture(autouse=True)
def isolate_google_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(google_calendar_module, 'GOOGLE_TOKEN_PATH', tmp_path / 'google-token.json')


@pytest.fixture(autouse=True)
def isolated_planning_hours(monkeypatch):
    for module in (allocation_module, actions_module):
        monkeypatch.setattr(module, 'PLANNING_DAY_START', '09:00')
        monkeypatch.setattr(module, 'PLANNING_DAY_END', '18:00')
        monkeypatch.setattr(module, 'PLANNING_WORKDAYS', frozenset(range(5)))


@pytest.fixture(autouse=True)
def disable_real_speech_worker(monkeypatch, tmp_path):
    monkeypatch.setenv('NORN_TTS_ENABLED', '0')
    monkeypatch.setattr(wake_module, 'PROFILE_PATH', tmp_path / 'wake-profile.npz')
    monkeypatch.setattr(settings_module, 'CHARACTER_PATH', tmp_path / 'character.json')
    original = chat_module.prepare_automatic_tasks
    monkeypatch.setattr(chat_module, 'prepare_automatic_tasks', no_op_automatic_tasks)
    return original


@pytest.fixture(autouse=True)
def mock_notice_generation(monkeypatch):
    original = reminders_module.generate_notice_text

    def fake_notice(item, boundary, following):
        return f'「{item["title"]}」の' + ('開始時刻です。' if boundary == 'start_at' else '終了時刻です。延長しますか？')

    monkeypatch.setattr(reminders_module, 'generate_notice_text', fake_notice)
    return original


@pytest.fixture(autouse=True)
def mock_schedule_grounding(monkeypatch):
    original = actions_module.verify_schedule_reply

    async def accept_mock_reply(*args, **kwargs):
        return True

    return original


@pytest.mark.parametrize(('text', 'expected'), [
    ('予定に入れました。', True),
    ('作業枠を移動しておいたよ。', True),
    ('保存に失敗しました。', False),
    ('予定はまだ未確定だよ。', False),
    ('タスクは保存しましたけど、作業枠の登録には失敗しました。', True),
])
def test_schedule_completion_detection_distinguishes_failure(text, expected):
    assert chat_module.has_action_completion(text) == expected


def configure_automatic_task_test(monkeypatch, tmp_path, original, actions):
    payloads = []
    encode_json = json.dumps

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            if 'response_format' in json:
                content = actions if isinstance(actions, str) else encode_json({'actions': actions})
            else:
                content = '確認しました。'
            return SimpleNamespace(
                is_error=False, raise_for_status=lambda: None,
                json=lambda: {'choices': [{'message': {'content': content}}]},
            )

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module, 'prepare_automatic_tasks', original)
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    return payloads


def test_automatic_task_saves_intent_without_scheduling(monkeypatch, tmp_path, disable_real_speech_worker):
    actions = [{
        'title': '楽器を練習する', 'evidence': '今日は楽器を練習しなきゃ',
        'due_date': '2026-11-02', 'due_evidence': '今日',
    }]
    payloads = configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '今日は楽器を練習しなきゃ'})
        tasks = client.get('/api/tasks').json()
        with closing(database_module.open_database()) as connection:
            assert connection.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0
    assert response.status_code == 200
    assert len(tasks) == 1
    assert tasks[0]['title'] == '楽器を練習する'
    assert tasks[0]['due_at'] == '2026-11-02T23:59:59+09:00'
    assert tasks[0]['estimated_minutes'] is None
    assert 'scheduled_start' not in tasks[0]
    assert len(payloads) == 1
    assert '追加しました' in response.json()['assistant_message']['content']
    timings = response.json()['timings_ms']
    assert {'server_ms', 'llm_ms', 'processing_ms'} == set(timings)
    assert timings['server_ms'] >= timings['llm_ms'] >= 0
    assert timings['processing_ms'] >= 0


@pytest.fixture
def future_task_start():
    start = datetime.now(ZoneInfo('Asia/Tokyo')) + timedelta(days=1)
    while start.weekday() not in allocation_module.PLANNING_WORKDAYS:
        start += timedelta(days=1)
    return start.replace(hour=14, minute=0, second=0, microsecond=0)


def test_chat_rate_limit_is_429_and_blocks_repeated_calls(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'rate-limit.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    calls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            calls.append(json)
            return httpx.Response(429, headers={'Retry-After': '120'}, request=httpx.Request('POST', url))

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        first = client.post('/api/chat', json={'content': '毎日のルーティンを組んで'})
        assert first.status_code == 429 and first.headers['retry-after'] == '120'
        assert 'Geminiの利用制限' in first.json()['detail']
        second = client.post('/api/chat', json={'content': 'お願いします'})
        assert second.status_code == 429 and len(calls) == 1
        assert client.get('/api/tasks').json() == []


def test_action_reply_rate_limit_stays_429(monkeypatch):
    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            return httpx.Response(429, request=httpx.Request('POST', url))

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with pytest.raises(chat_module.HTTPException) as error:
        asyncio.run(chat_module.generate_action_reply('test', [], []))
    assert error.value.status_code == 429


def test_llm_cooldown_stops_other_generation_paths(monkeypatch, disable_real_speech_worker, mock_notice_generation, mock_schedule_grounding):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError('クールダウン中はGeminiへ送信してはいけません。')

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', forbidden)
    monkeypatch.setattr(reminders_module.httpx, 'Client', forbidden)
    with pytest.raises(llm_limits_module.HTTPException):
        llm_limits_module.check_llm_response(httpx.Response(429, request=httpx.Request('POST', 'https://example.invalid')))
    with pytest.raises(llm_limits_module.HTTPException):
        asyncio.run(disable_real_speech_worker([{'role': 'user', 'content': '練習したい'}]))
    with pytest.raises(llm_limits_module.HTTPException):
        asyncio.run(mock_schedule_grounding('返答', []))
    with pytest.raises(llm_limits_module.HTTPException):
        mock_notice_generation({}, 'start_at', None)
    asyncio.run(consolidation.extract_due_memories())
    assert calls == []


@pytest.mark.parametrize(('retry_after', 'expected'), [('120', 120), ('', 60), ('invalid', 60), ('0', 1)])
def test_llm_cooldown_honors_retry_after_and_expires(monkeypatch, retry_after, expected):
    clock = [1000.0]
    monkeypatch.setattr(llm_limits_module.time, 'monotonic', lambda: clock[0])
    with pytest.raises(llm_limits_module.HTTPException) as error:
        llm_limits_module.check_llm_response(httpx.Response(429, headers={'Retry-After': retry_after}))
    assert error.value.headers['Retry-After'] == str(expected)
    with pytest.raises(llm_limits_module.HTTPException):
        llm_limits_module.check_llm_available()
    clock[0] += expected
    llm_limits_module.check_llm_available()


def test_chat_rejects_success_text_without_saved_operation(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'ungrounded.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(is_error=False, raise_for_status=lambda: None,
                                   json=lambda: {'choices': [{'message': {'content': '17時から19時に予定を入れました。'}}]})

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '練習を17時から19時に移動して'})
        assert response.status_code == 502
        assert client.get('/api/tasks').json() == []
        with closing(database_module.open_database()) as connection:
            assert connection.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0
    assert payloads[1]['tool_choice'] == 'required'
    assert len(payloads) == 3


def test_chat_invalid_tool_json_does_not_create_records(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'invalid-tool-json.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    calls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            calls.append(json)
            message = {'content': '日時をもう一度教えて。'} if len(calls) > 1 else {
                'content': None, 'tool_calls': [{'id': 'invalid', 'type': 'function', 'function': {'name': 'create_event', 'arguments': '{invalid'}}],
            }
            return SimpleNamespace(is_error=False, json=lambda: {'choices': [{'message': message}]})

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '予定を追加して'})
        assert response.status_code == 200
        with closing(database_module.open_database()) as connection:
            assert connection.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0


def test_init_database_drops_legacy_schedule_proposals_table(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'legacy.sqlite3')
    with TestClient(norn_app.app):
        pass
    with closing(database_module.open_database()) as connection:
        connection.execute('CREATE TABLE schedule_proposals (id TEXT)')
        connection.commit()
    with TestClient(norn_app.app):
        pass
    with closing(database_module.open_database()) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='schedule_proposals'").fetchone() is None


def test_automatic_task_preferred_date_is_not_deadline(monkeypatch, tmp_path, disable_real_speech_worker, future_task_start):
    actions = [{'title': '練習', 'evidence': '練習を30分したい', 'estimated_minutes': 30, 'estimate_evidence': '30分',
                'preferred_date': future_task_start.date().isoformat(), 'preferred_date_evidence': '明日'}]
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '明日、練習を30分したい'})
        assert response.status_code == 200
        saved = client.get('/api/tasks').json()[0]
        assert saved['due_at'] is None
        assert 'scheduled_start' not in saved


def test_automatic_task_does_not_skip_other_event_operation(monkeypatch, tmp_path, disable_real_speech_worker, future_task_start):
    actions = []
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    encode_json = json.dumps
    google_calls = []

    def create_google_event(name, arguments):
        google_calls.append((name, arguments))
        return {'ok': True, 'summary': '予定を追加しました。'}

    monkeypatch.setattr(chat_module, 'execute_schedule_tool', create_google_event)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            if 'response_format' in json:
                message = {'content': encode_json({'actions': actions})}
            elif 'tools' in json and not any(item['role'] == 'tool' for item in json['messages']):
                message = {'content': None, 'tool_calls': [{'id': 'meal', 'type': 'function', 'function': {'name': 'create_event', 'arguments': encode_json({'title': '食事', 'start_at': future_task_start.replace(hour=12).isoformat(), 'end_at': future_task_start.replace(hour=13).isoformat()})}}]}
            else:
                message = {'content': '練習名と食事の予定を確認したよ。'}
            return SimpleNamespace(is_error=False, raise_for_status=lambda: None, json=lambda: {'choices': [{'message': message}]})

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={'title': '元の練習名', 'estimated_minutes': 30}).json()
        actions[:] = [{'title': '正しい練習名', 'task_id': task['id'], 'evidence': '正しい練習名', 'continue_dialogue': True}]
        response = client.post('/api/chat', json={'content': '正しい練習名に直して、明日12時から13時の食事も追加して'})
        assert response.status_code == 200
        assert client.get('/api/tasks').json()[0]['title'] == '正しい練習名'
        assert google_calls == [('create_event', {
            'title': '食事', 'start_at': future_task_start.replace(hour=12).isoformat(),
            'end_at': future_task_start.replace(hour=13).isoformat(),
        })]


@pytest.mark.parametrize('failure', ['empty', 'timeout', 'duplicate'])
def test_chat_reports_saved_action_without_repeating_it(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'final-reply.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    payloads = []
    encode_json = json.dumps

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            if len(payloads) == 1 or failure == 'duplicate' and 'tools' in json:
                message = {'content': None, 'tool_calls': [{'id': f'call-{len(payloads)}', 'type': 'function', 'function': {
                    'name': 'create_task', 'arguments': encode_json({'title': '架空の作業'}),
                }}]}
            elif failure == 'timeout':
                raise httpx.ReadTimeout('test timeout')
            else:
                message = {'content': 'タスク「架空の作業」を追加しました。' if 'tools' not in json else ''}
            return SimpleNamespace(is_error=False, raise_for_status=lambda: None, json=lambda: {'choices': [{'message': message}]})

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '架空の作業を追加して'})
        assert response.status_code == 200
        assert '架空の作業' in response.json()['assistant_message']['content']
        assert len(client.get('/api/tasks').json()) == 1
    assert len(payloads) == (3 if failure == 'duplicate' else 2)


def test_automatic_task_refines_existing_work(monkeypatch, tmp_path, disable_real_speech_worker):
    actions = []
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={'title': '楽器を練習する'}).json()
        actions.append({'task_id': task['id'], 'title': '練習曲Aを楽器で練習する', 'evidence': '練習曲A'})
        response = client.post('/api/chat', json={'content': '新しい曲だね、練習曲Aってやつ'})
        tasks = client.get('/api/tasks').json()
    assert response.status_code == 200
    assert len(tasks) == 1
    assert tasks[0]['id'] == task['id']
    assert tasks[0]['title'] == '練習曲Aを楽器で練習する'


def test_automatic_task_does_not_duplicate_repeated_intent(monkeypatch, tmp_path, disable_real_speech_worker):
    actions = [{'title': '楽器を練習する', 'evidence': '練習しなきゃ'}]
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    with TestClient(norn_app.app) as client:
        for _ in range(2):
            assert client.post('/api/chat', json={'content': '楽器を練習しなきゃ'}).status_code == 200
        assert len(client.get('/api/tasks').json()) == 1


@pytest.mark.parametrize('action', [
    {'title': '練習する', 'evidence': '発言にない根拠'},
    {'title': '練習する', 'evidence': '練習しなきゃ', 'task_id': str(uuid.uuid4())},
    {'title': '練習する', 'evidence': '練習しなきゃ', 'estimated_minutes': 0},
])
def test_automatic_task_rejects_invalid_actions(monkeypatch, tmp_path, disable_real_speech_worker, action):
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, [action])
    with TestClient(norn_app.app) as client:
        assert client.post('/api/chat', json={'content': '練習しなきゃ'}).status_code == 200
        assert client.get('/api/tasks').json() == []


def test_automatic_task_ignores_unsupported_time_values(monkeypatch, tmp_path, disable_real_speech_worker):
    actions = [{'title': '楽器を練習する', 'evidence': '練習しなきゃ',
                'estimated_minutes': 30, 'due_date': '2026-11-02'}]
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, actions)
    with TestClient(norn_app.app) as client:
        assert client.post('/api/chat', json={'content': '楽器を練習しなきゃ'}).status_code == 200
        task = client.get('/api/tasks').json()[0]
    assert task['estimated_minutes'] is None
    assert task['due_at'] is None


@pytest.mark.parametrize('content', [
    '今日は練習する必要はない', '練習しなきゃいけないの？', 'もし発表会に出るなら練習しなきゃね',
    '友達が練習しなきゃって言ってた', '今日はもう練習を終えた', 'いつか楽器を吹けたらいいな',
    '練習しなきゃと思ったけど、タスクには登録しないで',
])
def test_automatic_task_empty_decision_preserves_chat(monkeypatch, tmp_path, disable_real_speech_worker, content):
    configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, [])
    with TestClient(norn_app.app) as client:
        assert client.post('/api/chat', json={'content': content}).status_code == 200
        assert client.get('/api/tasks').json() == []


def test_automatic_task_invalid_model_output_preserves_chat(monkeypatch, tmp_path, disable_real_speech_worker):
    payloads = configure_automatic_task_test(monkeypatch, tmp_path, disable_real_speech_worker, 'not JSON')
    with TestClient(norn_app.app) as client:
        assert client.post('/api/chat', json={'content': '練習しなきゃ'}).status_code == 200
        assert client.get('/api/tasks').json() == []
    assert '自動保存は行っていません' in payloads[1]['messages'][0]['content']


def test_missing_character_profile_uses_default_persona():
    prompt = chat_prompts.build_system_prompt()
    assert chat_prompts.DEFAULT_PERSONA in prompt
    assert chat_prompts.SYSTEM_PROMPT in prompt


def test_character_profile_controls_speech_style():
    settings_module.CHARACTER_PATH.write_text(
        json.dumps({'名前': 'テスト', '話し方': '友人のようなため口'}, ensure_ascii=False), encoding='utf-8',
    )
    prompt = chat_prompts.build_system_prompt()
    assert '友人のようなため口' in prompt
    assert 'ため口は使わないでください' not in prompt
    assert 'キャラクター設定の名前・口調・性格・会話スタイルで応答' in prompt


def test_current_character_takes_priority_without_dropping_history(monkeypatch):
    settings_module.CHARACTER_PATH.write_text(
        json.dumps({'話し方': '丁寧な口調'}, ensure_ascii=False), encoding='utf-8',
    )
    payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(is_error=False, status_code=200, json=lambda: {
                'choices': [{'message': {'content': 'こんにちは。'}}],
            })

    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(chat_module.memory_files, 'read_summary', lambda: '以前の口調についての参考情報')
    monkeypatch.setattr(chat_module, 'reminder_context', lambda _: '')
    history = [
        {'role': 'user', 'content': '昨日は晴れだったよ。'},
        {'role': 'assistant', 'content': 'そうだったんだね。'},
        {'role': 'user', 'content': '昨日の天気は？'},
    ]
    assert asyncio.run(chat_module.generate_llm_reply(history)) == 'こんにちは。'
    messages = payloads[0]['messages']
    assert messages[1:] == history
    assert '丁寧な口調' in messages[0]['content']
    assert '以前の口調についての参考情報' in messages[0]['content']
    assert '現在のキャラクター設定と異なる場合は、現在の設定を優先' in messages[0]['content']


@pytest.mark.parametrize('successful', [True, False])
def test_chat_uses_search_results_and_reports_failures(monkeypatch, successful):
    payloads = []
    search_calls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            if len(payloads) == 1:
                message = {'content': None, 'tool_calls': [{
                    'id': 'search', 'type': 'function',
                    'function': {'name': 'search_web', 'arguments': '{"query":"最新情報"}'},
                }]}
            else:
                message = {'content': '確認しました。'}
            return SimpleNamespace(is_error=False, status_code=200, json=lambda: {'choices': [{'message': message}]})

    async def fake_search(arguments):
        search_calls.append(arguments)
        if successful:
            return {'ok': True, 'results': [{'title': '参考', 'url': 'https://example.com', 'content': '情報'}]}
        return {'ok': False, 'error': '無料枠に達しました。'}

    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(chat_module, 'search_web', fake_search)
    monkeypatch.setattr(chat_module, 'reminder_context', lambda _: '')
    result = asyncio.run(chat_module.generate_llm_reply([{'role': 'user', 'content': '最新情報を教えて'}]))
    assert search_calls == [{'query': '最新情報'}]
    assert any(tool['function']['name'] == 'search_web' for tool in payloads[0]['tools'])
    if successful:
        assert '[NORN_SEARCH_SOURCES]' in result
        assert 'https://example.com' in result
    else:
        assert '無料枠に達しました' in result
        assert '確認しました。' not in result
        assert '[NORN_SEARCH_SOURCES]' not in result


def test_chat_limits_searches_per_turn(monkeypatch):
    searches = []
    requests = 0

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            nonlocal requests
            requests += 1
            if requests == 1:
                message = {'content': None, 'tool_calls': [{
                    'id': str(index), 'type': 'function',
                    'function': {'name': 'search_web', 'arguments': '{"query":"最新情報"}'},
                } for index in range(3)]}
            else:
                message = {'content': '確認しました。'}
            return SimpleNamespace(is_error=False, status_code=200, json=lambda: {'choices': [{'message': message}]})

    async def fake_search(arguments):
        searches.append(arguments)
        return {'ok': True, 'results': [{'title': '参考', 'url': 'https://example.com', 'content': '情報'}]}

    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(chat_module, 'search_web', fake_search)
    monkeypatch.setattr(chat_module, 'reminder_context', lambda _: '')
    result = asyncio.run(chat_module.generate_llm_reply([{'role': 'user', 'content': '最新情報を教えて'}]))
    assert len(searches) == 2
    assert '検索できる回数の上限' in result
    assert result.count('https://example.com') == 1


def test_notice_generation_uses_character_speech_style(monkeypatch, mock_notice_generation):
    payloads = []
    settings_module.CHARACTER_PATH.write_text(
        json.dumps({'話し方': 'テスト用の独自の口調'}, ensure_ascii=False), encoding='utf-8',
    )

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {'choices': [{'message': {'content': '予定の開始時刻です。'}}]},
            )

    monkeypatch.setattr(reminders_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(reminders_module.httpx, 'Client', FakeClient)
    item = {'title': '予定', 'kind': 'event', 'start_at': '2030-01-01T10:00:00+09:00',
            'end_at': '2030-01-01T11:00:00+09:00'}
    assert mock_notice_generation(item, 'start_at', None) == '予定の開始時刻です。'
    assert 'テスト用の独自の口調' in payloads[0]['messages'][0]['content']
    assert '上記のキャラクターの口調を保ち' in payloads[0]['messages'][0]['content']


def test_wake_status_uses_japanese_norn(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(wake_module, 'model_available', lambda: True)
    with TestClient(norn_app.app) as client:
        status = client.get('/api/wake/status').json()
    assert status['phrase'] == 'ねぇノルン'
    assert status['engine'] == 'vosk-ja-keyword-grammar'
    assert status['processing'] == 'local'


def calibration_audio():
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(bytes(32000))
    return buffer.getvalue()


def test_initial_calibration_persists_and_skips_future_startups(monkeypatch, tmp_path):
    import numpy as np

    calls = []

    def fake_enroll(recording, destination):
        assert recording.is_file()
        calls.append(recording)
        np.savez(destination, threshold=np.array(0.04),
                 **{f'template_{index}': np.eye(13, 20) for index in range(3)})
        return {'examples': 3}

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(wake_module, 'enroll', fake_enroll)
    with TestClient(norn_app.app) as client:
        assert client.get('/api/wake/status').json()['calibration_required'] is True
        response = client.post('/api/wake/calibration', data={'consent': 'true'},
                               files={'audio': ('sample.wav', calibration_audio(), 'audio/wav')})
        assert response.status_code == 200 and response.json()['calibrated'] is True
        assert client.get('/api/wake/status').json()['calibration_required'] is False
    with TestClient(norn_app.app) as client:
        assert client.get('/api/wake/status').json()['calibration_required'] is False
        assert client.post('/api/wake/calibration', data={'consent': 'true'},
                           files={'audio': ('sample.wav', calibration_audio(), 'audio/wav')}).status_code == 409
    assert len(calls) == 1
    assert not calls[0].exists()


def test_initial_calibration_failure_remains_required(monkeypatch, tmp_path):
    def failed_enroll(*args, **kwargs):
        raise ValueError('Not enough examples')

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(wake_module, 'enroll', failed_enroll)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/wake/calibration', data={'consent': 'true'},
                               files={'audio': ('sample.wav', calibration_audio(), 'audio/wav')})
        assert response.status_code == 422
        assert client.get('/api/wake/status').json()['calibration_required'] is True
    assert not list((tmp_path / 'wake-calibration').glob('*.wav'))


def test_personal_wake_enrollment_keeps_prefix_and_name_together(monkeypatch, tmp_path):
    import numpy as np
    from backend.voice import personal_wake

    intervals = np.array([[base, base + length] for offset in (0, 32000, 64000, 96000)
                          for base, length in ((offset, 3200), (offset + 6400, 4800))])
    monkeypatch.setattr(personal_wake.sf, 'read', lambda path: (np.ones(112000, dtype=np.float32), 16000))
    monkeypatch.setattr(personal_wake.librosa.effects, 'split', lambda *args, **kwargs: intervals)
    lengths = []

    def fake_features(audio):
        lengths.append(len(audio))
        return np.eye(13, 30)

    monkeypatch.setattr(personal_wake, 'features', fake_features)
    monkeypatch.setattr(personal_wake, 'distance', lambda *args: 0.02)
    result = personal_wake.enroll(tmp_path / 'synthetic.wav', destination=tmp_path / 'profile.npz')
    assert result['examples'] == 4
    assert lengths == [11200] * 4


@pytest.mark.parametrize(('consent', 'mime', 'origin', 'expected'), [
    ('false', 'audio/wav', None, 400),
    ('true', 'text/plain', None, 415),
    ('true', 'audio/wav', 'https://example.invalid', 403),
])
def test_initial_calibration_requires_consent_and_local_audio(monkeypatch, tmp_path, consent, mime, origin, expected):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/wake/calibration', data={'consent': consent},
                               headers={'origin': origin} if origin else {},
                               files={'audio': ('sample.wav', calibration_audio(), mime)})
    assert response.status_code == expected
    assert not wake_module.PROFILE_PATH.exists()


def test_invalid_profile_does_not_skip_initial_calibration(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    wake_module.PROFILE_PATH.write_bytes(b'broken profile')
    with TestClient(norn_app.app) as client:
        assert client.get('/api/wake/status').json()['calibration_required'] is True


@pytest.mark.parametrize(('contents', 'expected'), [(b'not encoded audio', 422), (bytes(6 * 1024 * 1024 + 1), 413)])
def test_initial_calibration_rejects_bad_recording(monkeypatch, tmp_path, contents, expected):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/wake/calibration', data={'consent': 'true'},
                               files={'audio': ('sample.webm', contents, 'audio/webm')})
        assert response.status_code == expected
        assert client.get('/api/wake/status').json()['calibration_required'] is True


def test_wake_waiting_audio_does_not_transcribe_or_chat(monkeypatch, tmp_path):
    calls = []

    class FakeDetector:
        def reset(self):
            calls.append('reset')

        def predict(self, frame):
            calls.append(frame)
            return frame == b'norn-frame'

    def forbidden(*args, **kwargs):
        raise AssertionError('Waiting audio must not reach STT or Gemini')

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(wake_module, 'model_available', lambda: True)
    monkeypatch.setattr(wake_module, 'KeywordDetector', FakeDetector)
    monkeypatch.setattr(voice_module, 'transcribe_file', forbidden)
    monkeypatch.setattr(chat_module, 'generate_llm_reply', forbidden)
    with TestClient(norn_app.app) as client:
        with client.websocket_connect('/api/wake/listen', headers={'origin': settings_module.NORN_FRONTEND_URL}) as socket:
            assert socket.receive_json()['phrase'] == 'ねぇノルン'
            socket.send_bytes(b'silence')
            socket.send_text('reset')
            socket.send_bytes(b'norn-frame')
            assert socket.receive_json() == {'wake': True}
    assert calls == [b'silence', 'reset', b'norn-frame']


def test_wake_rejects_foreign_origin(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        with pytest.raises(WebSocketDisconnect) as error:
            with client.websocket_connect('/api/wake/listen', headers={'origin': 'https://example.invalid'}):
                pass
    assert error.value.code == 1008


def test_wake_missing_model_stops_before_audio(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(wake_module, 'model_available', lambda: False)
    with TestClient(norn_app.app) as client:
        with client.websocket_connect('/api/wake/listen', headers={'origin': settings_module.NORN_FRONTEND_URL}) as socket:
            assert 'error' in socket.receive_json()
            with pytest.raises(WebSocketDisconnect) as error:
                socket.receive_json()
    assert error.value.code == 1013


@pytest.mark.parametrize('frame', [b'', b'abc', bytes(32772), struct.pack('<f', float('nan')), struct.pack('<f', 2.0)])
def test_wake_rejects_invalid_frames(frame):
    detector = object.__new__(wake_module.KeywordDetector)
    with pytest.raises(ValueError):
        detector.predict(frame)


@pytest.mark.parametrize(('words', 'expected'), [
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': 'ノルン', 'conf': 1.0, 'start': 0.25, 'end': 0.6}], True),
    ([{'word': '[unk]', 'conf': 1.0, 'start': 0.0, 'end': 0.03}, {'word': 'ねえ', 'conf': 1.0, 'start': 0.1, 'end': 0.3}, {'word': 'ノルン', 'conf': 1.0, 'start': 0.35, 'end': 0.7}], True),
    ([{'word': 'ノルン', 'conf': 1.0, 'start': 0.1, 'end': 0.5}], False),
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.1, 'end': 0.5}], False),
    ([{'word': 'ねえ', 'conf': 0.5, 'start': 0.0, 'end': 0.2}, {'word': 'ノルン', 'conf': 1.0, 'start': 0.25, 'end': 0.6}], False),
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': 'ノルン', 'conf': 0.5, 'start': 0.25, 'end': 0.6}], False),
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': 'ノルン', 'conf': 1.0, 'start': 0.25, 'end': 0.3}], False),
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': 'ノルン', 'conf': 1.0, 'start': 1.5, 'end': 1.9}], False),
    ([{'word': 'ノルン', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': 'ねえ', 'conf': 1.0, 'start': 0.25, 'end': 0.6}], False),
    ([{'word': 'ねえ', 'conf': 1.0, 'start': 0.0, 'end': 0.2}, {'word': '[unk]', 'conf': 1.0, 'start': 0.2, 'end': 0.3}, {'word': 'ノルン', 'conf': 1.0, 'start': 0.35, 'end': 0.7}], False),
    ([{'word': '[unk]', 'conf': 1.0, 'start': 0.1, 'end': 0.5}], False),
    ([{'word': 'Hey Emma', 'conf': 1.0, 'start': 0.1, 'end': 0.5}], False),
    ([{'word': 'ノルン', 'conf': 0.5, 'start': 0.1, 'end': 0.5}], False),
    ([{'word': 'ノルン', 'conf': 1.0, 'start': 0.1, 'end': 0.12}], False),
])
def test_wake_requires_complete_confident_nee_norn_phrase(monkeypatch, words, expected):
    detector = object.__new__(wake_module.KeywordDetector)
    detector.recognizer = SimpleNamespace(
        AcceptWaveform=lambda frame: True,
        Result=lambda: json.dumps({'result': words}),
    )
    monkeypatch.setattr(detector, 'reset', lambda: None)
    assert detector.predict(struct.pack('<f', 0.1)) is expected


@pytest.mark.parametrize('matches', [True, False])
def test_personal_wake_checks_template_after_270_ms_of_silence(monkeypatch, matches):
    from backend.voice.personal_wake import PersonalWakeDetector

    detector = object.__new__(PersonalWakeDetector)
    detector.reset()
    speech = struct.pack('<h', 300) * 480
    silence = bytes(960)
    detector.vad = SimpleNamespace(is_speech=lambda frame, rate: frame == speech)
    scored = []

    def score(audio):
        scored.append(len(audio))
        return matches

    monkeypatch.setattr(detector, 'matches', score)
    assert detector.predict(speech * 20 + silence * 8) is False
    assert not scored
    assert detector.predict(silence) is matches
    assert scored == [480 * 29]


@pytest.mark.parametrize(('fields', 'expected_vad'), [({}, None), ({'hands_free': 'true'}, {'threshold': 0.35})])
def test_transcribe_uses_sensitive_vad_only_for_hands_free(monkeypatch, tmp_path, fields, expected_vad):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')

    def transcribe(path, **options):
        assert options['vad_filter'] is True
        assert options['vad_parameters'] == expected_vad
        return [SimpleNamespace(text='今日の予定は？')], SimpleNamespace(language='ja', duration=1.2)

    monkeypatch.setattr(voice_module, 'get_transcription_model', lambda: SimpleNamespace(transcribe=transcribe))
    with TestClient(norn_app.app) as client:
        response = client.post('/api/transcribe', data=fields, files={'audio': ('speech.wav', b'fake-wav', 'audio/wav')})
    assert response.status_code == 200
    assert response.json() == {'text': '今日の予定は？', 'language': 'ja', 'duration': 1.2}


def test_streaming_transcription_keeps_words_in_chunk_interval(monkeypatch, tmp_path):
    import numpy as np
    import faster_whisper.vad as whisper_vad

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    words = [
        SimpleNamespace(start=0.1, end=0.3, word='前'),
        SimpleNamespace(start=0.4, end=0.8, word='今日'),
        SimpleNamespace(start=0.8, end=1.2, word='です'),
        SimpleNamespace(start=1.3, end=1.5, word='後'),
    ]

    def transcribe(audio, **options):
        assert options['word_timestamps'] is True
        assert len(audio) == 32000
        return [SimpleNamespace(words=words)], SimpleNamespace()

    monkeypatch.setattr(voice_module, 'get_streaming_model', lambda: SimpleNamespace(transcribe=transcribe))
    monkeypatch.setattr(whisper_vad, 'get_speech_timestamps', lambda samples, options: [{'start': 0, 'end': len(samples)}])
    with TestClient(norn_app.app) as client:
        response = client.post('/api/transcribe/chunk', headers={'origin': settings_module.NORN_FRONTEND_URL}, data={'start': '0.4', 'end': '1.2'},
                               files={'audio': ('chunk.pcm', np.zeros(32000, dtype='<f4').tobytes(), 'application/octet-stream')})
    assert response.status_code == 200
    assert response.json() == {'text': '今日です'}


def test_streaming_transcription_skips_chunk_without_speech_in_commit_interval(monkeypatch):
    import faster_whisper.vad as whisper_vad
    import numpy as np

    monkeypatch.setattr(whisper_vad, 'get_speech_timestamps', lambda samples, options: [{'start': 0, 'end': 4000}])
    monkeypatch.setattr(voice_module, 'get_streaming_model', lambda: pytest.fail('Silent tail must not be transcribed'))
    assert voice_module.transcribe_chunk(np.zeros(16000, dtype=np.float32), 0.4, 1.0) == ''


@pytest.mark.parametrize(('audio', 'start', 'end'), [
    (b'', '0', '1'),
    (b'abc', '0', '1'),
    (struct.pack('<f', float('nan')), '0', '0.0000625'),
    (struct.pack('<f', 2.0), '0', '0.0000625'),
    (struct.pack('<f', 0.1), 'nan', '0.0000625'),
    (struct.pack('<f', 0.1), '0', '2'),
])
def test_streaming_transcription_rejects_invalid_chunks(monkeypatch, tmp_path, audio, start, end):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/transcribe/chunk', headers={'origin': settings_module.NORN_FRONTEND_URL}, data={'start': start, 'end': end},
                               files={'audio': ('chunk.pcm', audio, 'application/octet-stream')})
    assert response.status_code == 400


def test_streaming_transcription_rejects_foreign_origin(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/transcribe/prepare', headers={'origin': 'https://example.invalid'})
        chunk = client.post('/api/transcribe/chunk', headers={'origin': 'https://example.invalid'},
                            data={'start': '0', 'end': '1'},
                            files={'audio': ('chunk.pcm', b'fake', 'application/octet-stream')})
    assert response.status_code == 403
    assert chunk.status_code == 403


def test_streaming_status_uses_batch_recognition_without_gpu(monkeypatch):
    import ctranslate2

    monkeypatch.setattr(ctranslate2, 'get_cuda_device_count', lambda: 0)
    monkeypatch.setattr(voice_module, 'cuda_library_paths', lambda: pytest.fail('No GPU libraries needed without GPU'))
    assert voice_module.streaming_status() == {'enabled': False}


def test_streaming_status_reports_missing_gpu_library(monkeypatch):
    import ctranslate2

    monkeypatch.setattr(ctranslate2, 'get_cuda_device_count', lambda: 1)

    def missing():
        raise RuntimeError('GPU音声認識に必要なライブラリがありません。')

    monkeypatch.setattr(voice_module, 'cuda_library_paths', missing)
    with pytest.raises(voice_module.HTTPException) as error:
        voice_module.streaming_status()
    assert error.value.status_code == 503


def test_streaming_status_enables_gpu_when_libraries_are_available(monkeypatch):
    import ctranslate2

    monkeypatch.setattr(ctranslate2, 'get_cuda_device_count', lambda: 1)
    monkeypatch.setattr(voice_module, 'cuda_library_paths', lambda: [])
    assert voice_module.streaming_status() == {'enabled': True}


@pytest.mark.parametrize('matched', [True, False])
def test_personal_wake_result_combines_with_standard_detector(monkeypatch, matched):
    detector = object.__new__(wake_module.KeywordDetector)
    detector.personal = SimpleNamespace(predict=lambda frame: matched)
    detector.recognizer = SimpleNamespace(AcceptWaveform=lambda frame: True,
                                         Result=lambda: json.dumps({'result': []}))
    resets = []
    monkeypatch.setattr(detector, 'reset', lambda: resets.append(True))
    assert detector.predict(struct.pack('<f', 0.1)) is matched
    assert len(resets) == int(matched)


@pytest.mark.parametrize(('threshold', 'rows', 'count'), [(0.5, 13, 3), (0.05, 12, 3), (0.05, 13, 2)])
def test_personal_wake_rejects_invalid_profile(tmp_path, threshold, rows, count):
    import numpy as np
    from backend.voice.personal_wake import PersonalWakeDetector

    path = tmp_path / 'profile.npz'
    np.savez(path, threshold=np.array(threshold),
             **{f'template_{index}': np.zeros((rows, 20)) for index in range(count)})
    with pytest.raises(ValueError):
        PersonalWakeDetector(path)


def test_personal_wake_enrollment_rejects_insufficient_examples(tmp_path):
    import numpy as np
    import soundfile as sf
    from backend.voice.personal_wake import enroll

    recording = tmp_path / 'empty.wav'
    sf.write(recording, np.zeros(16000), 16000)
    with pytest.raises(ValueError):
        enroll(recording, tmp_path / 'profile.npz')
    assert not (tmp_path / 'profile.npz').exists()


@pytest.mark.parametrize('contents', ['{', '[]', '{}', '{"name":22}', 'あ' * 32769])
def test_invalid_character_profile_is_not_silently_ignored(contents):
    settings_module.CHARACTER_PATH.write_text(contents, encoding='utf-8')
    with pytest.raises(chat_module.HTTPException) as error:
        chat_prompts.build_system_prompt()
    assert error.value.status_code == 503


def test_character_profile_reloads_between_chat_requests(monkeypatch, tmp_path):
    payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: {
                'choices': [{'message': {'content': 'こんにちは。'}}],
            })

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        for name, style in [('設定テスト一号', '丁寧な口調'), ('設定テスト二号', '元気な口調')]:
            settings_module.CHARACTER_PATH.write_text(
                json.dumps({'名前': name, '話し方': style}, ensure_ascii=False), encoding='utf-8',
            )
            response = client.post('/api/chat', json={'content': 'こんにちは'})
            assert response.status_code == 200
    assert '設定テスト一号' in payloads[0]['messages'][0]['content']
    assert '設定テスト二号' in payloads[1]['messages'][0]['content']
    assert '設定テスト一号' not in payloads[1]['messages'][0]['content']
    assert '丁寧な口調' in payloads[0]['messages'][0]['content']
    assert '元気な口調' in payloads[1]['messages'][0]['content']
    for payload in payloads:
        assert chat_prompts.SYSTEM_PROMPT in payload['messages'][0]['content']
        assert 'ため口は使わないでください' not in payload['messages'][0]['content']
        assert chat_prompts.DEFAULT_PERSONA not in payload['messages'][0]['content']
        assert payload['tools']


@pytest.fixture
def speech_configuration_files(tmp_path):
    root = tmp_path / 'engine'
    model = tmp_path / 'voice-assets/custom-voice.safetensors'
    files = [root / '.venv/bin/python', root / '.venv/Scripts/python.exe', model,
             model.parent / 'config.json', model.parent / 'style_vectors.npy']
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b'test asset')
    return {'NORN_TTS_ROOT': 'engine', 'NORN_TTS_MODEL': 'voice-assets/custom-voice.safetensors'}


@pytest.mark.parametrize(('platform', 'python_path'), [('linux', '.venv/bin/python'), ('darwin', '.venv/bin/python'), ('win32', '.venv/Scripts/python.exe')])
def test_speech_configuration_is_not_tied_to_private_model(speech_configuration_files, tmp_path, platform, python_path):
    config = tts_module.speech_configuration(speech_configuration_files, base=tmp_path, platform=platform)
    assert config.root == tmp_path / 'engine'
    assert config.model == tmp_path / 'voice-assets/custom-voice.safetensors'
    assert config.python == config.root / python_path
    assert config.device == 'auto'


def test_speech_configuration_preserves_virtual_environment_python_symlink(speech_configuration_files, tmp_path, monkeypatch):
    runtime = tmp_path / 'runtime with spaces'
    runtime.mkdir()
    executable = runtime / 'python'
    executable.symlink_to(tmp_path / 'engine/.venv/bin/python')
    speech_configuration_files['NORN_TTS_PYTHON'] = 'runtime with spaces/python'
    monkeypatch.chdir(tmp_path.parent)
    config = tts_module.speech_configuration(speech_configuration_files, base=tmp_path)
    assert config.python == executable
    assert config.python != executable.resolve()


def test_speech_configuration_accepts_explicit_asset_paths(speech_configuration_files, tmp_path):
    env = speech_configuration_files
    for key, name in [('NORN_TTS_PYTHON', 'python-custom'), ('NORN_TTS_CONFIG', 'voice-settings.json'), ('NORN_TTS_STYLE_VECTORS', 'styles.npy')]:
        (tmp_path / name).write_bytes(b'test')
        env[key] = name
    env['NORN_TTS_DEVICE'] = 'cpu'
    env['NORN_TTS_SPEAKER_ID'] = '2'
    env['NORN_TTS_STYLE'] = 'Happy'
    config = tts_module.speech_configuration(env, base=tmp_path)
    assert config.python == tmp_path / 'python-custom'
    assert config.config == tmp_path / 'voice-settings.json'
    assert config.style_vectors == tmp_path / 'styles.npy'
    assert (config.device, config.speaker_id, config.style) == ('cpu', 2, 'Happy')


@pytest.mark.parametrize(('key', 'value'), [('NORN_TTS_DEVICE', 'invalid'), ('NORN_TTS_SPEAKER_ID', '-1'), ('NORN_TTS_CONFIG', 'missing.json'), ('NORN_TTS_MODEL', 'missing.safetensors')])
def test_speech_configuration_rejects_bad_settings(speech_configuration_files, tmp_path, key, value):
    speech_configuration_files[key] = value
    with pytest.raises(ValueError):
        tts_module.speech_configuration(speech_configuration_files, base=tmp_path)


def test_speech_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv('NORN_TTS_ENABLED', raising=False)
    service = tts_module.SpeechService()
    service.start()
    assert service.state['state'] == 'disabled'
    assert service.process is None


def test_speech_enabled_without_configuration_keeps_text_api_available(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setenv('NORN_TTS_ENABLED', '1')
    monkeypatch.delenv('NORN_TTS_ROOT', raising=False)
    monkeypatch.delenv('NORN_TTS_MODEL', raising=False)
    with TestClient(norn_app.app) as client:
        assert client.get('/api/speech/status').json()['state'] == 'unconfigured'
        assert client.get('/api/status').status_code == 200
        assert client.post('/api/speech', json={'text': 'テスト'}).status_code == 503
        assert tts_module.speech.process is None


@pytest.mark.parametrize(('requested', 'available', 'expected'), [('auto', False, 'cpu'), ('auto', True, 'cuda'), ('cpu', True, 'cpu'), ('cuda:0', True, 'cuda:0')])
def test_speech_worker_device_selection(requested, available, expected):
    from backend.voice.tts_worker import select_device

    torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: available, device_count=lambda: 1))
    assert select_device(requested, torch) == expected


@pytest.mark.parametrize('requested', ['cuda', 'cuda:0'])
def test_speech_worker_rejects_explicit_cuda_without_gpu(requested):
    from backend.voice.tts_worker import select_device

    torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    with pytest.raises(RuntimeError):
        select_device(requested, torch)


def test_speech_returns_wav_without_saving_reply_audio(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        calls = []

        def fake_synthesize(text):
            calls.append(text)
            return b'RIFFtest-wave', 0.56

        monkeypatch.setattr(tts_module.speech, 'synthesize', fake_synthesize)
        response = client.post('/api/speech', json={'text': 'こんにちは。'})
    assert response.status_code == 200
    assert response.content == b'RIFFtest-wave'
    assert response.headers['content-type'] == 'audio/wav'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-synthesis-seconds'] == '0.56'
    assert calls == ['こんにちは。']


def test_speech_status_loading_and_unavailable_do_not_block_chat(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        tts_module.speech.state = {'state': 'loading', 'device': 'cuda'}
        assert client.get('/api/speech/status').json()['state'] == 'loading'
        assert client.post('/api/speech', json={'text': 'テスト'}).status_code == 503
        assert client.get('/api/status').status_code == 200
        assert client.post('/api/speech', json={'text': '   '}).status_code == 422
        assert client.post('/api/speech', json={'text': 'あ' * 4001}).status_code == 422


def test_speech_worker_reuses_process_and_rejects_concurrent_requests():
    from unittest.mock import MagicMock
    import base64

    service = tts_module.SpeechService()
    service.state = {'state': 'ready'}
    service.process = MagicMock()
    service.process.poll.return_value = None
    for _ in range(2):
        service.responses.put(json.dumps({'audio': base64.b64encode(b'RIFF').decode(), 'seconds': 0.5}))
        assert service.synthesize('テスト') == (b'RIFF', 0.5)
    assert service.process.stdin.write.call_count == 2
    service.lock.acquire()
    try:
        with pytest.raises(tts_module.HTTPException) as error:
            service.synthesize('テスト')
        assert error.value.status_code == 429
    finally:
        service.lock.release()


def test_speech_worker_failure_keeps_text_api_available(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        service = tts_module.speech
        service.state = {'state': 'ready'}
        service.process = MagicMock()
        service.process.poll.return_value = None
        service.responses.put(json.dumps({'error': 'synthetic failure'}))
        assert client.post('/api/speech', json={'text': 'テスト'}).status_code == 502
        assert client.get('/api/status').status_code == 200
        service.responses.put(None)
        assert client.post('/api/speech', json={'text': 'テスト'}).status_code == 503
        assert service.state['state'] == 'failed'


async def no_op_memory_extraction(*args, **kwargs):
    return None


async def no_op_automatic_tasks(*args, **kwargs):
    return []


def test_automatic_task_reply_uses_database_checked_template_without_gemini(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'automatic-deterministic-reply.sqlite3')

    def forbidden_client(*args, **kwargs):
        pytest.fail('Geminiを呼び出してはいけません。')

    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', forbidden_client)
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={'title': '譜面を確認'}).json()
        result = {
            'ok': True,
            'task': task,
            'summary': 'タスク「譜面を確認」を追加しました。',
            'scheduling': {'state': 'needs_estimate'},
        }

        reply = asyncio.run(chat_module.generate_action_reply('test', [], [result]))

    assert reply == 'タスク「譜面を確認」を追加しました。'


def fake_memory_embeddings(texts):
    vectors = []
    for text in texts:
        normalized = text.casefold()
        vector = [0.0] * 10
        if any(term in normalized for term in ('祖母', 'おばあちゃん', 'ばあちゃん')):
            vector[0] = 1.0
        if any(term in normalized for term in ('祖父', 'じいちゃん', 'おじいちゃん')):
            vector[1] = 1.0
        if '風車' in normalized:
            vector[2] = 1.0
        if '温泉' in normalized or '長野' in normalized:
            vector[3] = 1.0
        if '姉' in normalized or '兄' in normalized or '楽器' in normalized:
            vector[4] = 1.0
        if '上司' in normalized or '設計' in normalized:
            vector[5] = 1.0
        if 'コーヒー' in normalized or '浅煎り' in normalized:
            vector[6] = 1.0
        if '青い' in normalized or '青色' in normalized:
            vector[8] = 1.0
        if '旅行' in normalized or '出かけ' in normalized:
            vector[9] = 1.0
        if not any(vector):
            vector[7] = 1.0
        vectors.append(struct.pack('10f', *vector))
    return vectors


def test_status_reports_local_stt_and_unconfigured_llm():
    settings_module.LLM_MODEL = ''
    with TestClient(norn_app.app) as client:
        response = client.get('/api/status')

    assert response.status_code == 200
    assert response.json()['stt']['engine'] == 'faster-whisper'
    assert response.json()['llm']['configured'] is False


def test_transcription_uses_model_and_returns_text(monkeypatch, tmp_path):
    class FakeModel:
        def transcribe(self, path, **kwargs):
            assert path
            assert kwargs['language'] == 'ja'
            segments = iter([SimpleNamespace(text=' 今日は予定を確認します。')])
            return segments, SimpleNamespace(language='ja', duration=1.25)

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(voice_module, 'get_transcription_model', lambda: FakeModel())
    with TestClient(norn_app.app) as client:
        response = client.post(
            '/api/transcribe',
            files={'audio': ('sample.webm', b'fake audio', 'audio/webm')},
        )

    assert response.status_code == 200
    assert response.json() == {
        'text': '今日は予定を確認します。',
        'language': 'ja',
        'duration': 1.25,
    }


def test_chat_saves_messages_and_returns_reply(monkeypatch, tmp_path):
    async def fake_reply(messages, conversation_id=None):
        assert messages[-1] == {'role': 'user', 'content': '明日の予定を教えて'}
        return '明日の予定を確認します。'

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module, 'generate_llm_reply', fake_reply)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '明日の予定を教えて'})
        conversation_id = response.json()['conversation_id']
        history = client.get(f'/api/conversations/{conversation_id}/messages')

    assert response.status_code == 200
    assert response.json()['assistant_message']['content'] == '明日の予定を確認します。'
    assert [message['role'] for message in history.json()] == ['user', 'assistant']


def test_unified_conversation_preserves_history_and_paginates_chronologically(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'unified.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    received = []

    async def fake_reply(messages, conversation_id=None):
        received.append(messages)
        assert conversation_id == database_module.UNIFIED_CONVERSATION_ID
        return '続きの返答'

    monkeypatch.setattr(chat_module, 'generate_llm_reply', fake_reply)
    conversation_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    with TestClient(norn_app.app) as client:
        start = datetime.now(ZoneInfo('UTC')) - timedelta(days=1)
        with closing(database_module.open_database()) as connection:
            for conversation_id in conversation_ids:
                connection.execute(
                    'INSERT INTO conversations VALUES (?, ?, ?, ?)',
                    (conversation_id, '古い会話', start.isoformat(), start.isoformat()),
                )
            for index in reversed(range(110)):
                instant = start + timedelta(minutes=index)
                if index % 2:
                    instant = instant.astimezone(ZoneInfo('Asia/Tokyo'))
                connection.execute(
                    'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
                    (conversation_ids[index % 2], 'user', f'架空の発言{index}', instant.isoformat()),
                )
            connection.commit()
        opened = client.post('/api/unified-conversation/open')
        repeated = client.post('/api/unified-conversation/open')
        page = opened.json()
        assert opened.status_code == 200
        assert repeated.json()['conversation_id'] == page['conversation_id']
        assert page['conversation_id'] == database_module.UNIFIED_CONVERSATION_ID
        assert [message['content'] for message in page['messages']] == [
            f'架空の発言{index}' for index in range(10, 110)
        ]
        older = client.get('/api/unified-conversation/messages', params={'before': page['next_before']}).json()
        assert [message['content'] for message in older['messages']] == [
            f'架空の発言{index}' for index in range(10)
        ]
        assert older['next_before'] is None
        assert client.get('/api/unified-conversation/messages', params={'before': 999999}).status_code == 404
        response = client.post('/api/chat', json={'conversation_id': page['conversation_id'], 'content': '新しい発言'})
        assert response.status_code == 200
        assert [message['content'] for message in received[0]] == [
            *(f'架空の発言{index}' for index in range(90, 110)), '新しい発言'
        ]
        with closing(database_module.open_database()) as connection:
            assert connection.execute('SELECT count(*) FROM conversations').fetchone()[0] == 3
            assert connection.execute(
                'SELECT count(*) FROM messages WHERE conversation_id IN (?, ?)', conversation_ids,
            ).fetchone()[0] == 110
        assert client.get(f'/api/conversations/{conversation_ids[0]}/messages').status_code == 200
        assert [message['content'] for message in client.post('/api/unified-conversation/open').json()['messages'][-2:]] == [
            '新しい発言', '続きの返答',
        ]


def test_unified_conversation_recognizes_last_legacy_notice(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'unified-notice.sqlite3')
    database_module.initialize_database()
    legacy_id = str(uuid.uuid4())
    timestamp = '2026-11-27T09:00:00+00:00'
    with closing(database_module.open_database()) as connection:
        connection.execute('INSERT INTO conversations VALUES (?, ?, ?, ?)', (legacy_id, '古い会話', timestamp, timestamp))
        connection.execute(
            'INSERT INTO schedule_notices VALUES (?, ?, ?, ?, ?, ?)',
            ('notice', legacy_id, 'event', str(uuid.uuid4()), timestamp, timestamp),
        )
        connection.execute(
            'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
            (legacy_id, 'assistant', '予定のお知らせ', timestamp),
        )
        connection.commit()
    assert reminders_module.is_notice_reply(database_module.UNIFIED_CONVERSATION_ID)
    assert reminders_module.reminder_context(database_module.UNIFIED_CONVERSATION_ID) == ''
    with closing(database_module.open_database()) as connection:
        connection.execute(
            'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
            (legacy_id, 'user', '新しい発言', '2026-11-27T09:01:00+00:00'),
        )
        connection.commit()
    assert not reminders_module.is_notice_reply(database_module.UNIFIED_CONVERSATION_ID)


def test_unified_history_pagination_keeps_equal_timestamp_messages(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'unified-ties.sqlite3')
    with TestClient(norn_app.app) as client:
        conversation_id = str(uuid.uuid4())
        timestamp = '2026-11-27T09:00:00+00:00'
        with closing(database_module.open_database()) as connection:
            connection.execute('INSERT INTO conversations VALUES (?, ?, ?, ?)',
                               (conversation_id, '会話', timestamp, timestamp))
            connection.executemany(
                'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
                [(conversation_id, 'user', f'項目{index}', timestamp) for index in range(5)],
            )
            connection.commit()
        pages = []
        cursor = None
        while True:
            params = {'limit': 2}
            if cursor is not None:
                params['before'] = cursor
            page = client.get('/api/unified-conversation/messages', params=params).json()
            pages[:0] = page['messages']
            cursor = page['next_before']
            if cursor is None:
                break
        assert [message['content'] for message in pages] == [f'項目{index}' for index in range(5)]
        assert len({message['id'] for message in pages}) == 5


def test_chat_requires_llm_configuration(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', '')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': 'こんにちは'})

    assert response.status_code == 503


def test_schedule_tools_reject_unregistered_operations():
    result = events_module.execute_schedule_tool('delete_database', {})

    assert result['ok'] is False


def test_event_requires_end_after_start(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/events', json={
            'title': '時刻不正',
            'start_at': '2026-11-02T11:00:00+09:00',
            'end_at': '2026-11-02T10:00:00+09:00',
        })

    assert response.status_code == 422


def test_task_crud_status_and_japan_timezone(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        created = client.post('/api/tasks', json={
            'title': 'レポートを書く',
            'description': '結果をまとめる',
            'due_at': '2026-11-05T17:00',
            'estimated_minutes': 45,
            'priority': 'high',
        })
        task_id = created.json()['id']
        in_progress = client.patch(f'/api/tasks/{task_id}', json={'status': 'in_progress'})
        completed = task_tools.execute_task_tool('complete_task', {'task_id': task_id})
        listed = client.get('/api/tasks', params={'status': 'done'})
        deleted = client.delete(f'/api/tasks/{task_id}')
        remaining = client.get('/api/tasks')

    assert created.status_code == 201
    assert created.json()['due_at'].endswith('+09:00')
    assert created.json()['estimated_minutes'] == 45
    assert in_progress.json()['status'] == 'in_progress'
    assert completed['ok'] is True
    assert listed.json()[0]['status'] == 'done'
    assert listed.json()[0]['completed_at'] is not None
    assert deleted.status_code == 204
    assert remaining.json() == []


def test_tasks_filter_by_status_and_due_date(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        client.post('/api/tasks', json={
            'title': '今週の作業',
            'due_at': '2026-11-03T17:00:00+09:00',
        })
        client.post('/api/tasks', json={
            'title': '来週の作業',
            'due_at': '2026-11-10T17:00:00+09:00',
        })
        response = client.get('/api/tasks', params={
            'status': 'open',
            'due_before': '2026-11-05T00:00:00+09:00',
        })

    assert response.status_code == 200
    assert [task['title'] for task in response.json()] == ['今週の作業']


def test_task_rejects_invalid_estimate_and_unknown_status(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        invalid_estimate = client.post('/api/tasks', json={
            'title': '不正な見積もり',
            'estimated_minutes': 0,
        })
        created = client.post('/api/tasks', json={'title': '状態テスト'})
        invalid_status = client.patch(
            f"/api/tasks/{created.json()['id']}",
            json={'status': 'sleeping'},
        )

    assert invalid_estimate.status_code == 422
    assert invalid_status.status_code == 422


def test_chat_registers_public_topic(monkeypatch, tmp_path):
    tool_response = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [{
        'id': 'topic-interest', 'type': 'function', 'function': {
            'name': 'set_topic_interest',
            'arguments': json.dumps({'topic': 'ボカコレ', 'enabled': True}, ensure_ascii=False),
        },
    }]}}]}
    responses = iter([tool_response, {'choices': [{'message': {'role': 'assistant', 'content': 'トピックを登録しました。'}}]}])
    payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: next(responses))

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'topic-interest-chat.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': 'ボカコレを話題に登録して'})
        interests = client.get('/api/topic-interests').json()
    assert response.status_code == 200
    assert next(item for item in interests if item['topic'] == 'ボカコレ')['enabled']
    assert 'set_topic_interest' in {tool['function']['name'] for tool in payloads[0]['tools']}


def test_chat_registers_weekly_topic_job(monkeypatch, tmp_path):
    tool_response = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [{
        'id': 'topic-job', 'type': 'function', 'function': {
            'name': 'create_topic_job',
            'arguments': json.dumps({'time': '08:30', 'weekdays': [0, 2]}),
        },
    }]}}]}
    responses = iter([tool_response, {'choices': [{'message': {'role': 'assistant', 'content': '話題紹介を登録しました。'}}]}])
    payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: next(responses))

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'topic-chat.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '月曜と水曜の8時半に話題を紹介して'})
        jobs = client.get('/api/topic-jobs').json()
    assert response.status_code == 200
    assert any(job['time'] == '08:30' and job['weekdays'] == [0, 2] for job in jobs)
    assert 'create_topic_job' in {tool['function']['name'] for tool in payloads[0]['tools']}


def test_chat_executes_gemini_task_tool_without_approval(monkeypatch, tmp_path):
    tool_response = {
        'choices': [{
            'message': {
                'role': 'assistant',
                'content': None,
                'tool_calls': [{
                    'id': 'call-create-task',
                    'type': 'function',
                    'function': {
                        'name': 'create_task',
                        'arguments': json.dumps({
                            'title': 'Geminiタスクテスト',
                            'due_at': '2026-11-06T17:00:00+09:00',
                            'estimated_minutes': 30,
                            'priority': 'high',
                        }),
                    },
                }],
            },
        }],
    }
    final_response = {
        'choices': [{'message': {'role': 'assistant', 'content': 'タスクを追加しました。'}}],
    }
    responses = iter([tool_response, final_response])
    request_payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: next(responses))

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={'content': '金曜までに30分の高優先度タスクを追加して'})
        tasks = client.get('/api/tasks').json()

    assert response.status_code == 200
    assert 'タスクを追加しました' in response.json()['assistant_message']['content']
    assert len(tasks) == 1
    assert tasks[0]['title'] == 'Geminiタスクテスト'
    tool_names = {tool['function']['name'] for tool in request_payloads[0]['tools']}
    assert {
        'create_task', 'update_task', 'complete_task', 'delete_task', 'list_tasks',
    } <= tool_names
    assert any(message.get('role') == 'tool' for message in request_payloads[1]['messages'])


def test_gemini_saves_and_recalls_memory_across_conversations(monkeypatch, tmp_path):
    def tool_response(call_id, name, arguments):
        return {'choices': [{'message': {
            'role': 'assistant',
            'content': None,
            'tool_calls': [{
                'id': call_id,
                'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)},
            }],
        }}]}

    responses = iter([
        tool_response('call-save-memory', 'save_memory', {
            'category': 'episode',
            'content': '子どもの頃、祖父と長野の温泉へ行った思い出がある。',
            'source_type': 'explicit',
        }),
        {'choices': [{'message': {'role': 'assistant', 'content': 'その思い出を覚えておくね。'}}]},
        tool_response('call-search-memory', 'search_memories', {
            'query': '祖父 長野 温泉',
            'category': 'episode',
        }),
        {'choices': [{'message': {'role': 'assistant', 'content': 'おじいさまと長野の温泉へ行った思い出だね。'}}]},
    ])
    request_payloads = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: next(responses))

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(memory_module, 'embed_texts', fake_memory_embeddings)
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        remembered = client.post('/api/chat', json={'content': '子どもの頃の大切な思い出を話す。'})
        recalled = client.post('/api/chat', json={'content': '昔、祖父と行った場所を覚えてる？'})
        memories = client.get('/api/memories').json()

    assert remembered.status_code == 200
    assert recalled.status_code == 200
    assert 'おじいさまと長野の温泉' in recalled.json()['assistant_message']['content']
    assert len(memories) == 1
    assert memories[0]['source_conversation_id'] == remembered.json()['conversation_id']
    memory_tool_result = next(
        message for message in request_payloads[3]['messages']
        if message.get('role') == 'tool' and message.get('tool_call_id') == 'call-search-memory'
    )
    assert '長野の温泉' in memory_tool_result['content']


def test_memory_can_be_corrected_and_forgotten_without_a_gui(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(memory_module, 'embed_texts', fake_memory_embeddings)
    with TestClient(norn_app.app) as client:
        created = memory_module.execute_memory_tool('save_memory', {
            'category': 'preference',
            'content': 'コーヒーが好き。',
            'source_type': 'inferred',
        }, 'first-thread')
        memory_id = created['memory']['id']
        corrected = memory_module.execute_memory_tool('update_memory', {
            'memory_id': memory_id,
            'content': '紅茶が好き。',
        }, 'second-thread')
        listed = client.get('/api/memories').json()
        forgotten = memory_module.execute_memory_tool('forget_memory', {'memory_id': memory_id})
        remaining = client.get('/api/memories').json()

    assert created['ok'] is True
    assert corrected['memory']['content'] == '紅茶が好き。'
    assert corrected['memory']['source_type'] == 'explicit'
    assert len(listed) == 1
    assert '日次ノートには残ります' in forgotten['summary']
    assert remaining == []


def test_chat_automatically_extracts_memory_without_explicit_request(monkeypatch, tmp_path):
    chat_response = {'choices': [{'message': {'role': 'assistant', 'content': 'それは素敵な思い出だね。'}}]}
    request_payloads = []
    extraction_batches = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            return SimpleNamespace(is_error=False, json=lambda: chat_response)

    async def memory_request(prompt, data):
        if prompt == consolidation.MEMORY_EXTRACTION_PROMPT:
            extraction_batches.append(data)
            if len(extraction_batches) > 1:
                return {'memories': []}
            source = next(message for message in data if message['role'] == 'user')
            return {'memories': [{
                'category': 'episode',
                'content': '子どもの頃、祖母と青い風車を見に行った思い出がある。',
                'source_type': 'explicit',
                'source_conversation_id': source['conversation_id'],
                'source_message_id': source['id'],
            }]}
        source = data['daily_records'][0]
        return {'operations': [{
            'action': 'add', 'memory_id': None, 'source_id': source['id'],
            'category': source['category'], 'content': source['content'], 'source_type': source['source_type'],
        }]}

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(memory_module, 'embed_texts', fake_memory_embeddings)
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    with TestClient(norn_app.app) as client:
        first = client.post('/api/chat', json={
            'content': '小学生のころ祖母と青い風車を見に行ったのが、今でも好きな思い出なんだ。',
        })
        second = client.post('/api/chat', json={'content': '今日は別の話をしよう。'})
        assert client.get('/api/memories').json() == []
        asyncio.run(consolidation.extract_due_memories())
        third = client.post('/api/chat', json={'content': '最近の出来事について話したい。'})
        asyncio.run(consolidation.extract_due_memories())
        memories = client.get('/api/memories').json()
        memory_files.put_daily('2026-11-27', {
            'id': str(uuid.uuid4()), 'category': 'fact', 'content': '日次ノートだけの合言葉',
            'source_type': 'explicit', 'source_conversation_id': None,
            'created_at': database_module.now_iso(), 'updated_at': database_module.now_iso(),
        })
        fourth = client.post('/api/chat', json={'content': 'こんにちは。'})

    assert first.status_code == second.status_code == third.status_code == fourth.status_code == 200
    assert len(extraction_batches) == 2
    batched_user_content = {
        message['content'] for message in extraction_batches[1] if message['role'] == 'user'
    }
    assert '最近の出来事について話したい。' in batched_user_content
    assert len(memories) == 1
    assert memories[0]['content'] == '子どもの頃、祖母と青い風車を見に行った思い出がある。'
    assert memories[0]['source_conversation_id'] == first.json()['conversation_id']
    assert '青い風車' in request_payloads[-1]['messages'][0]['content']
    assert '日次ノートだけの合言葉' not in request_payloads[-1]['messages'][0]['content']
    assert '青い風車' in next(memory_files.MEMORY_DIR.glob('????-??-??.md')).read_text(encoding='utf-8')


def test_memory_rejects_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        result = memory_module.execute_memory_tool('save_memory', {
            'category': 'fact',
            'content': 'API key: sk-test-credential-value',
            'source_type': 'explicit',
        })
        memories = client.get('/api/memories').json()

    assert result['ok'] is False
    assert '認証情報' in result['error']
    assert memories == []


def test_memory_change_requests_are_excluded_from_automatic_extraction():
    assert consolidation.MEMORY_CHANGE_PATTERN.search('この話は保存しないで。')
    assert not consolidation.MEMORY_CHANGE_PATTERN.search('祖父じゃなく叔父だよ。')
    assert consolidation.MEMORY_CHANGE_PATTERN.search('このことは覚えておいて。')
    assert consolidation.MEMORY_NON_ASSERTION_PATTERN.search('祖父と青い風車に行った話、覚えてる？')


def test_memory_extraction_skips_questions_and_their_replies(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app):
        connection = database_module.open_database()
        timestamp = database_module.now_iso()
        conversation_id = 'synthetic-memory-question'
        connection.execute(
            'INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)',
            (conversation_id, '架空質問', timestamp, timestamp),
        )
        connection.executemany(
            'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
            [
                (conversation_id, 'user', '祖父と青い風車に行った話、覚えてる？', timestamp),
                (conversation_id, 'assistant', '祖父との思い出を確認するね。', timestamp),
            ],
        )
        connection.commit()
        connection.close()

        batch = consolidation.claim_memory_extraction_batch()
        asyncio.run(consolidation._extract_memory_batch(*batch))
        state = memory_files.read_state()

    assert batch == ([], 2)
    assert state['last_processed_message_id'] == 2


def test_memory_worker_catches_up_after_excluded_batches(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'catchup.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(consolidation, 'MEMORY_EXTRACTION_MAX_MESSAGES', 1)
    database_module.initialize_database()
    timestamp = database_module.now_iso()
    with closing(database_module.open_database()) as connection:
        connection.execute(
            'INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)',
            ('catchup', 'test', timestamp, timestamp),
        )
        connection.executemany(
            'INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)',
            [('catchup', role, content, timestamp) for role, content in [
                ('user', '覚えてる？'), ('assistant', '覚えているよ。'),
                ('user', '祖父じゃなく叔父だよ。'),
            ]],
        )
        connection.commit()
    batches = []

    async def memory_request(prompt, data):
        batches.append(data)
        return {'memories': []}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    asyncio.run(consolidation.extract_due_memories())
    assert [[message['content'] for message in batch] for batch in batches] == [['祖父じゃなく叔父だよ。']]
    assert memory_files.read_state()['last_processed_message_id'] == 3


def test_memory_search_matches_paraphrases_and_rejects_unrelated_queries(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(memory_module, 'embed_texts', fake_memory_embeddings)
    with TestClient(norn_app.app):
        grandmother = memory_module.save_memory_record(
            'episode', '子どもの頃、祖母と青い風車を見に行った。', 'explicit'
        )
        grandfather = memory_module.save_memory_record(
            'episode', '子どもの頃、祖父と長野の温泉に出かけた。', 'explicit'
        )
        work = memory_module.save_memory_record(
            'episode', '仕事で会った上司と風車の設計を話し合った。', 'explicit'
        )
        paraphrase = memory_module.search_memory_records(
            'おばあちゃんと昔見に行ったものは何？',
            query_variants=['祖母と青い風車を見に行った思い出'],
        )
        wrong_grandfather = memory_module.search_memory_records('祖父と昔見に行った青いものは何？')
        wrong_grandmother = memory_module.search_memory_records('祖母と長野で入った温泉はどこ？')
        variant_search = memory_module.execute_memory_tool('search_memories', {
            'query': '昔の家族旅行について',
            'query_variants': ['じいちゃんと旅行した場所'],
        })
        unrelated = memory_module.search_memory_records('今日の夕飯は何にする？')

    assert [memory['id'] for memory in paraphrase] == [grandmother['id']]
    assert wrong_grandfather == []
    assert wrong_grandmother == []
    assert paraphrase[0]['similarity'] >= memory_module.MIN_MEMORY_SIMILARITY
    assert variant_search['memories'][0]['id'] == grandfather['id']
    assert work['id'] not in {memory['id'] for memory in paraphrase}
    assert unrelated == []

    memory_module.update_memory_record(
        grandmother['id'], '祖父と青い風車を見に行った。', source_type='explicit'
    )
    corrected_search = memory_module.search_memory_records('おばあちゃんと昔見に行ったものは何？')
    assert grandmother['id'] not in {memory['id'] for memory in corrected_search}


def test_memory_search_falls_back_to_lexical_matching(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(memory_module, 'embed_texts', lambda texts: None)
    with TestClient(norn_app.app):
        saved = memory_module.save_memory_record(
            'episode', '祖母と温泉に行った。', 'explicit'
        )
        results = memory_module.search_memory_records('祖母と温泉に行った')

    assert [memory['id'] for memory in results] == [saved['id']]


def test_legacy_memory_migration_is_verified_and_retryable(monkeypatch, tmp_path):
    database_path = tmp_path / 'legacy.sqlite3'
    monkeypatch.setattr(database_module, 'DB_PATH', database_path)
    database_module.initialize_database()
    memory_id = str(uuid.uuid4())
    with closing(database_module.open_database()) as connection:
        connection.executescript('''
            CREATE TABLE memories (
                id TEXT PRIMARY KEY, category TEXT, content TEXT, source_type TEXT,
                source_conversation_id TEXT, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, vector BLOB);
            CREATE TABLE memory_extraction_state (id INTEGER PRIMARY KEY, last_processed_message_id INTEGER);
            INSERT INTO memory_extraction_state VALUES (1, 42);
        ''')
        connection.execute(
            'INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)',
            (memory_id, 'fact', '以前の記憶', 'explicit', 'thread', '2026-01-01', '2026-01-02'),
        )
        connection.execute('INSERT INTO memory_embeddings VALUES (?, ?)', (memory_id, b'vector'))
        connection.commit()

    original_write = memory_files._write

    def fail_state(path, text, previous):
        if path.name == '.state.json':
            raise OSError('simulated failure')
        return original_write(path, text, previous)

    monkeypatch.setattr(memory_files, '_write', fail_state)
    with pytest.raises(OSError):
        memory_files.migrate_legacy_memories()
    with closing(database_module.open_database()) as connection:
        assert connection.execute('SELECT count(*) FROM memories').fetchone()[0] == 1
        assert connection.execute('SELECT count(*) FROM memory_embeddings').fetchone()[0] == 1

    monkeypatch.setattr(memory_files, '_write', original_write)
    memory_files.migrate_legacy_memories()
    memory_files.migrate_legacy_memories()
    records = memory_files.summary_records()
    assert len(records) == 1
    assert records[0]['id'] == memory_id
    assert records[0]['content'] == '以前の記憶'
    assert records[0]['source_conversation_id'] == 'thread'
    assert records[0]['created_at'] == '2026-01-01'
    assert memory_files.read_state()['last_processed_message_id'] == 42
    with closing(database_module.open_database()) as connection:
        tables = {row['name'] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not {'memories', 'memory_embeddings', 'memory_extraction_state'} & tables
    assert {'conversations', 'messages', 'events', 'tasks'} <= tables


def test_legacy_memory_migration_rejects_conflicting_markdown(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'legacy-conflict.sqlite3')
    database_module.initialize_database()
    memory_id = str(uuid.uuid4())
    with closing(database_module.open_database()) as connection:
        connection.execute('''
            CREATE TABLE memories (
                id TEXT PRIMARY KEY, category TEXT, content TEXT, source_type TEXT,
                source_conversation_id TEXT, created_at TEXT, updated_at TEXT
            )
        ''')
        connection.execute('INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (memory_id, 'fact', 'SQLite側', 'explicit', None, '2026-01-01', '2026-01-01'))
        connection.commit()
    memory_files.put_summary({
        'id': memory_id, 'category': 'fact', 'content': 'Markdown側', 'source_type': 'explicit',
        'source_conversation_id': None, 'created_at': '2026-01-01', 'updated_at': '2026-01-01',
    })
    with pytest.raises(ValueError, match='conflicts'):
        memory_files.migrate_legacy_memories()
    with closing(database_module.open_database()) as connection:
        assert connection.execute('SELECT content FROM memories').fetchone()[0] == 'SQLite側'
    assert memory_files.summary_records()[0]['content'] == 'Markdown側'


def test_readable_memory_preserves_metadata_and_handles_manual_edits():
    first = memory_module.save_memory_record('fact', 'カレンダーは青空。', 'explicit', 'source-a')
    second = memory_module.save_memory_record('preference', '麦茶が好き。', 'explicit', 'source-b')
    path = memory_files.MEMORY_DIR / 'MEMORY.md'
    original = path.read_text(encoding='utf-8')
    assert '## 基本情報' in original and '## 好み' in original
    assert '<!-- norn:' not in original
    assert 'source-a' not in original

    path.write_text(original.replace('カレンダーは青空。', 'カレンダーは星空。'), encoding='utf-8')
    records = {record['content']: record for record in memory_files.summary_records()}
    assert records['カレンダーは星空。']['id'] != first['id']
    assert records['カレンダーは星空。']['source_conversation_id'] is None
    assert records['麦茶が好き。']['id'] == second['id']
    assert records['麦茶が好き。']['source_conversation_id'] == 'source-b'
    memory_module.update_memory_record(second['id'], '緑茶が好き。')
    records = {record['content']: record for record in memory_files.summary_records()}
    assert records['緑茶が好き。']['id'] == second['id']
    assert records['カレンダーは星空。']['source_conversation_id'] is None
    memory_module.update_memory_record(second['id'], '緑茶が好き。', category='fact')
    text = path.read_text(encoding='utf-8')
    assert text.index('- 緑茶が好き。') < text.index('## 好み')


def test_markdown_migration_preserves_inline_metadata_and_plain_text():
    memory_files.MEMORY_DIR.mkdir(parents=True)
    record = {
        'id': str(uuid.uuid4()), 'category': 'episode', 'source_type': 'explicit',
        'source_conversation_id': 'source', 'created_at': '2026-01-01', 'updated_at': '2026-01-01',
    }
    encoded = base64.urlsafe_b64encode(json.dumps(record).encode()).decode().rstrip('=')
    summary = memory_files.MEMORY_DIR / 'MEMORY.md'
    summary.write_text(f'# 長期記憶\n手書きの記録\n- 以前の記録 <!-- norn:{encoded} -->\n', encoding='utf-8')
    note = memory_files.MEMORY_DIR / '2026-11-02.md'
    note.write_text(f'# 2026-11-02\n- 以前の記録 <!-- norn:{encoded} -->\n', encoding='utf-8')
    memory_files.migrate_markdown_documents()
    memory_files.migrate_markdown_documents()
    assert summary.read_text(encoding='utf-8') == '# 長期記憶\n## 未分類\n- 手書きの記録\n- 以前の記録\n'
    assert note.read_text(encoding='utf-8') == '# 2026-11-02\n- 以前の記録\n'
    assert memory_files.summary_records()[1]['id'] == record['id']
    assert memory_files.note_records()[0]['source_conversation_id'] == 'source'


def test_markdown_migration_preserves_sections_and_processed_note_status():
    memory_files.MEMORY_DIR.mkdir(parents=True)
    summary = memory_files.MEMORY_DIR / 'MEMORY.md'
    summary.write_text(
        '# 長期記憶\nFacts\n基本の記録\nPreferences\n好みの記録\nCommitments\n予定の記録\n',
        encoding='utf-8',
    )
    note = memory_files.MEMORY_DIR / '2026-11-02.md'
    note.write_text('# 2026-11-02\n日次の記録\n', encoding='utf-8')
    old_digest = memory_files._fingerprint(note.read_text(encoding='utf-8'))
    memory_files.write_state({'last_processed_message_id': 3, 'processed_notes': {note.name: old_digest}})
    memory_files.migrate_markdown_documents()
    text = summary.read_text(encoding='utf-8')
    assert '## 基本情報\n- 基本の記録' in text
    assert '## 好み\n- 好みの記録' in text
    assert '## 予定・管理\n- 予定の記録' in text
    assert memory_files.changed_notes(memory_files.read_state()['processed_notes']) == []
    assert [record['content'] for record in memory_files.summary_records()] == ['基本の記録', '好みの記録', '予定の記録']


def test_identical_legacy_records_keep_their_ids_until_document_is_edited():
    memory_files.MEMORY_DIR.mkdir(parents=True)
    path = memory_files.MEMORY_DIR / 'MEMORY.md'
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    lines = []
    for memory_id in ids:
        metadata = {'id': memory_id, 'category': 'fact', 'source_type': 'explicit',
                    'source_conversation_id': memory_id, 'created_at': '', 'updated_at': ''}
        encoded = base64.urlsafe_b64encode(json.dumps(metadata).encode()).decode().rstrip('=')
        lines.append(f'- 同じ内容 <!-- norn:{encoded} -->')
    path.write_text('# 長期記憶\n' + '\n'.join(lines) + '\n', encoding='utf-8')
    memory_files.migrate_markdown_documents()
    assert [record['id'] for record in memory_files.summary_records()] == ids
    path.write_text(path.read_text(encoding='utf-8') + '\n追加の記録\n', encoding='utf-8')
    records = memory_files.summary_records()
    assert not set(ids) & {record['id'] for record in records[:2]}
    assert all(record['source_conversation_id'] is None for record in records[:2])


def test_memory_metadata_write_is_recovered_after_interruption(monkeypatch):
    saved = memory_module.save_memory_record('fact', '以前の名前。', 'explicit', 'source')
    original_write = memory_files._write

    def fail_metadata(path, text, previous):
        if path.name == '.MEMORY.md.metadata.json':
            raise OSError('simulated interruption')
        return original_write(path, text, previous)

    monkeypatch.setattr(memory_files, '_write', fail_metadata)
    with pytest.raises(OSError):
        memory_module.update_memory_record(saved['id'], '新しい名前。')
    monkeypatch.setattr(memory_files, '_write', original_write)
    records = memory_files.summary_records()
    assert len(records) == 1
    assert records[0]['content'] == '新しい名前。'
    assert records[0]['id'] == saved['id']
    assert records[0]['source_conversation_id'] == 'source'
    assert not (memory_files.MEMORY_DIR / '.MEMORY.md.journal.json').exists()


def test_note_migration_recovers_processing_state_after_interruption(monkeypatch):
    memory_files.MEMORY_DIR.mkdir(parents=True)
    note = memory_files.MEMORY_DIR / '2026-11-02.md'
    note.write_text('# 2026-11-02\n日次の記録\n', encoding='utf-8')
    digest = memory_files._fingerprint(note.read_text(encoding='utf-8'))
    memory_files.write_state({'last_processed_message_id': 3, 'processed_notes': {note.name: digest}})
    original_write = memory_files._write

    def fail_state(path, text, previous):
        if path.name == '.state.json':
            raise OSError('simulated interruption')
        return original_write(path, text, previous)

    monkeypatch.setattr(memory_files, '_write', fail_state)
    with pytest.raises(OSError):
        memory_files.migrate_markdown_documents()
    monkeypatch.setattr(memory_files, '_write', original_write)
    memory_files.migrate_markdown_documents()
    assert memory_files.changed_notes(memory_files.read_state()['processed_notes']) == []
    assert len(memory_files.note_records()) == 1


def test_memory_extraction_retries_partial_daily_write_without_duplicates(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'retry.sqlite3')
    database_module.initialize_database()
    timestamp = '2026-11-27T09:00:00+09:00'
    message = {'id': 1, 'conversation_id': 'synthetic', 'role': 'user', 'content': '音楽が好き。', 'created_at': timestamp}

    async def memory_request(prompt, data):
        return {'memories': [{
            'category': 'preference', 'content': '音楽が好き。', 'source_type': 'explicit',
            'source_conversation_id': 'synthetic', 'source_message_id': 1,
        }]}

    original_put = memory_files.put_daily

    def fail_after_write(date, record):
        original_put(date, record)
        raise OSError('simulated interruption')

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    monkeypatch.setattr(memory_files, 'put_daily', fail_after_write)
    with pytest.raises(OSError):
        asyncio.run(consolidation._extract_memory_batch([message], 1))
    assert memory_files.read_state()['last_processed_message_id'] == 0
    monkeypatch.setattr(memory_files, 'put_daily', original_put)
    asyncio.run(consolidation._extract_memory_batch([message], 1))
    assert len(memory_files.note_records()) == 1
    assert memory_files.read_state()['last_processed_message_id'] == 1


def test_daily_note_consolidation_updates_existing_memory(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'consolidation.sqlite3')
    database_module.initialize_database()
    saved = memory_module.save_memory_record('fact', 'カレンダー名は旧名。', 'explicit', 'old')
    note = {
        'id': str(uuid.uuid4()), 'category': 'fact', 'content': 'カレンダー名は音楽系。',
        'source_type': 'explicit', 'source_conversation_id': 'new',
        'created_at': '2026-11-27T09:00:00+09:00', 'updated_at': '2026-11-27T09:00:00+09:00',
    }
    memory_files.put_daily('2026-11-27', note)
    calls = []

    async def memory_request(prompt, data):
        if prompt == consolidation.TOPIC_BACKFILL_PROMPT:
            return {'public_topics': []}
        calls.append(data)
        assert prompt == consolidation.MEMORY_CONSOLIDATION_PROMPT
        return {'operations': [{
            'action': 'update', 'memory_id': saved['id'], 'source_id': note['id'],
            'category': 'fact', 'content': note['content'], 'source_type': 'explicit',
        }]}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    asyncio.run(consolidation.extract_due_memories())
    asyncio.run(consolidation.extract_due_memories())
    records = memory_files.summary_records()
    assert len(calls) == 1
    assert len(records) == 1
    assert records[0]['id'] == saved['id']
    assert records[0]['content'] == note['content']
    assert records[0]['created_at'] == saved['created_at']
    assert records[0]['source_conversation_id'] == 'new'
    assert '旧名' not in memory_files.read_summary()


def test_daily_note_consolidation_only_processes_new_or_edited_records(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'incremental.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    database_module.initialize_database()
    note = {
        'id': str(uuid.uuid4()), 'category': 'fact', 'content': '整理済みの古い詳細。',
        'source_type': 'explicit', 'source_conversation_id': None,
        'created_at': '2026-11-27T09:00:00+09:00', 'updated_at': '2026-11-27T09:00:00+09:00',
    }
    memory_files.put_daily('2026-11-27', note)
    calls = []

    async def memory_request(prompt, data):
        if prompt == consolidation.TOPIC_BACKFILL_PROMPT:
            return {'public_topics': []}
        assert prompt == consolidation.MEMORY_CONSOLIDATION_PROMPT
        calls.append(data)
        return {'operations': []}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    asyncio.run(consolidation.extract_due_memories())
    new_note = {**note, 'id': str(uuid.uuid4()), 'content': '新しい出来事。'}
    memory_files.put_daily('2026-11-27', new_note)
    asyncio.run(consolidation.extract_due_memories())
    assert [record['content'] for record in calls[1]['daily_records']] == ['新しい出来事。']
    assert '整理済みの古い詳細。' not in calls[1]['daily_note']
    path = memory_files.MEMORY_DIR / '2026-11-27.md'
    path.write_text(path.read_text(encoding='utf-8').replace('整理済みの古い詳細。', '編集された詳細。'), encoding='utf-8')
    asyncio.run(consolidation.extract_due_memories())
    assert [record['content'] for record in calls[2]['daily_records']] == ['編集された詳細。']
    assert '新しい出来事。' not in calls[2]['daily_note']


def test_consolidation_deduplicates_against_result_after_deletions():
    saved = memory_module.save_memory_record('fact', '同じ内容。', 'explicit')
    replacement = {**saved, 'id': str(uuid.uuid4())}
    memory_files.apply_summary_operations(memory_files.read_summary(), [
        {'action': 'delete', 'memory_id': saved['id']},
        {'action': 'add', 'record': replacement},
        {'action': 'add', 'record': {**replacement, 'id': str(uuid.uuid4())}},
    ])
    assert [record['id'] for record in memory_files.summary_records()] == [replacement['id']]


def test_consolidation_does_not_overwrite_concurrent_manual_edit(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'concurrent.sqlite3')
    database_module.initialize_database()
    saved = memory_module.save_memory_record('fact', '旧名。', 'explicit')
    note = {
        'id': str(uuid.uuid4()), 'category': 'fact', 'content': '新しい名前。',
        'source_type': 'explicit', 'source_conversation_id': None,
        'created_at': '2026-11-27T09:00:00+09:00', 'updated_at': '2026-11-27T09:00:00+09:00',
    }
    memory_files.put_daily('2026-11-27', note)

    async def memory_request(prompt, data):
        path = memory_files.MEMORY_DIR / 'MEMORY.md'
        path.write_text(path.read_text(encoding='utf-8') + '\n手書きの追記\n', encoding='utf-8')
        return {'operations': [{
            'action': 'update', 'memory_id': saved['id'], 'source_id': note['id'],
            'category': 'fact', 'content': note['content'], 'source_type': 'explicit',
        }]}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    asyncio.run(consolidation.extract_due_memories())
    assert '手書きの追記' in memory_files.read_summary()
    assert memory_files.summary_records()[0]['content'] == '旧名。'
    assert not memory_files.read_state().get('processed_notes')


def test_forgetting_summary_preserves_searchable_daily_note(monkeypatch):
    monkeypatch.setattr(memory_module, 'embed_texts', lambda texts: None)
    saved = memory_module.save_memory_record('episode', '祖母と温泉に行った。', 'explicit')
    note = {**saved, 'id': str(uuid.uuid4())}
    memory_files.put_daily('2026-11-27', note)
    assert memory_module.forget_memory_record(saved['id'])
    results = memory_module.search_memory_records('祖母と温泉に行った')
    assert len(results) == 1
    assert results[0]['storage'] == 'daily'
    assert results[0]['note_date'] == '2026-11-27'
    assert memory_files.summary_records() == []


def test_goals_projects_and_task_progress_api(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    with TestClient(norn_app.app) as client:
        goal_response = client.post('/api/goals', json={
            'title': '自作曲を完成させる',
            'description': '来年までに公開する',
            'target_date': '2027-12-31',
        })
        goal = goal_response.json()
        project_response = client.post('/api/projects', json={
            'goal_id': goal['id'],
            'title': 'アルバム制作',
            'next_action': '歌詞の下書きを作る',
        })
        project = project_response.json()
        first_task = client.post('/api/tasks', json={
            'title': 'Aメロを書く',
            'project_id': project['id'],
        }).json()
        second_task = client.post('/api/tasks', json={
            'title': 'コード進行を決める',
            'project_id': project['id'],
        }).json()
        completed = client.patch(f"/api/tasks/{first_task['id']}", json={'status': 'done'})
        projects = client.get('/api/projects', params={'goal_id': goal['id']})
        goals = client.get('/api/goals')
        updated_project = client.patch(f"/api/projects/{project['id']}", json={
            'next_action': 'サビのメロディを録る',
            'status': 'paused',
        })
        invalid_project = client.post('/api/projects', json={
            'goal_id': str(uuid.uuid4()),
            'title': '存在しない目標への案件',
        })
        deleted_project = client.delete(f"/api/projects/{project['id']}")
        unassigned_tasks = client.get('/api/tasks')
        goal_after_delete = client.get('/api/goals').json()[0]

    assert goal_response.status_code == 201
    assert project_response.status_code == 201
    assert first_task['project_id'] == project['id']
    assert completed.status_code == 200
    assert projects.json()[0]['task_count'] == 2
    assert projects.json()[0]['completed_task_count'] == 1
    assert projects.json()[0]['progress'] == 50
    assert goals.json()[0]['progress'] == 50
    assert goals.json()[0]['projects'][0]['next_action'] == '歌詞の下書きを作る'
    assert updated_project.json()['next_action'] == 'サビのメロディを録る'
    assert invalid_project.status_code == 422
    assert deleted_project.status_code == 204
    assert all(task['project_id'] is None for task in unassigned_tasks.json())
    assert goal_after_delete['projects'] == []


def test_gemini_creates_goal_and_linked_project_without_approval(monkeypatch, tmp_path):
    request_payloads = []

    def tool_response(call_id, name, arguments):
        return {'choices': [{'message': {
            'role': 'assistant',
            'content': None,
            'tool_calls': [{
                'id': call_id,
                'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)},
            }],
        }}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            if len(request_payloads) == 1:
                reply = tool_response('call-create-goal', 'create_goal', {
                    'title': '自作曲を完成させる',
                    'target_date': '2027-12-31',
                })
            elif len(request_payloads) == 2:
                previous_result = json_module.loads(next(
                    message['content'] for message in reversed(json['messages'])
                    if message.get('role') == 'tool'
                ))
                reply = tool_response('call-create-project', 'create_project', {
                    'title': 'アルバム制作',
                    'goal_id': previous_result['goal']['id'],
                    'next_action': '歌詞の下書きを作る',
                })
            else:
                reply = {'choices': [{'message': {
                    'role': 'assistant', 'content': '目標に結びつけてプロジェクトを作成したよ。',
                }}]}
            return SimpleNamespace(is_error=False, json=lambda: reply)

    import json as json_module

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={
            'content': '「自作曲を完成させる」を目標にして、「アルバム制作」をプロジェクトとして追加して',
        })
        goals = client.get('/api/goals').json()

    assert response.status_code == 200
    assert len(request_payloads) == 3
    tool_names = {tool['function']['name'] for tool in request_payloads[0]['tools']}
    assert {'create_goal', 'create_project', 'list_goals', 'list_projects'} <= tool_names
    assert len(goals) == 1
    assert goals[0]['projects'][0]['title'] == 'アルバム制作'
    assert goals[0]['projects'][0]['goal_id'] == goals[0]['id']


class FakeGoogleRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class FakeGoogleCalendarService:
    def __init__(self, items=None, calendars=None):
        self.items = items or []
        self.calendars = calendars or [
            {'id': 'user@example.com', 'summary': '個人用', 'primary': True, 'accessRole': 'owner'},
            {'id': 'work@example.com', 'summary': '仕事', 'accessRole': 'writer'},
            {'id': 'readonly@example.com', 'summary': '閲覧のみ', 'accessRole': 'reader'},
        ]
        self.inserted = []
        self.inserted_calendar_ids = []
        self.list_options = []
        self.deleted = []

    def events(self):
        return self

    def calendarList(self):
        return self

    def list(self, **kwargs):
        if 'minAccessRole' in kwargs:
            return FakeGoogleRequest({'items': self.calendars})
        self.list_options.append(kwargs)
        return FakeGoogleRequest({'items': self.items, 'nextSyncToken': 'test-sync-token'})

    def insert(self, calendarId, body):
        self.inserted.append(body)
        self.inserted_calendar_ids.append(calendarId)
        return FakeGoogleRequest({
            **body, 'id': f'google-event-{len(self.inserted)}', 'etag': 'etag-1',
            'updated': '2026-11-01T00:00:00.000Z',
        })

    def update(self, **kwargs):
        return FakeGoogleRequest(kwargs['body'])

    def get(self, calendarId):
        for item in self.calendars:
            if calendarId in {item['id'], 'primary' if item.get('primary') else item['id']}:
                return FakeGoogleRequest(item)
        raise ValueError('calendar not found')

    def delete(self, **kwargs):
        self.deleted.append(kwargs)
        return FakeGoogleRequest({})


def test_google_calendar_lists_only_writable_calendars(monkeypatch, tmp_path):
    service = FakeGoogleCalendarService()
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(google_calendar_module, '_calendar_service', lambda: service)
    with TestClient(norn_app.app) as client:
        response = client.get('/api/google-calendar/calendars')

    assert response.status_code == 200
    result = response.json()
    assert result['selected_calendar_id'] == 'primary'
    assert [calendar['id'] for calendar in result['calendars']] == ['primary', 'work@example.com']
    assert result['calendars'][0]['primary'] is True


def test_google_calendar_rejects_read_only_calendar_selection(monkeypatch, tmp_path):
    service = FakeGoogleCalendarService()
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(google_calendar_module, '_calendar_service', lambda: service)
    with TestClient(norn_app.app) as client:
        response = client.put('/api/google-calendar/calendar', json={'calendar_id': 'readonly@example.com'})
        status = client.get('/api/google-calendar/status').json()

    assert response.status_code == 403
    assert status['calendar_id'] == 'primary'


def test_google_calendar_authorize_uses_pkce_and_persists_state(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(google_calendar_module, 'GOOGLE_CLIENT_ID', 'desktop-client-id')
    monkeypatch.setattr(google_calendar_module, 'GOOGLE_CLIENT_SECRET', 'desktop-client-secret')
    with TestClient(norn_app.app) as client:
        response = client.post('/api/google-calendar/authorize')
        query = parse_qs(urlparse(response.json()['authorization_url']).query)
        with database_module.open_database() as connection:
            state = connection.execute(
                'SELECT code_verifier FROM google_calendar_oauth_states WHERE state = ?',
                (query['state'][0],),
            ).fetchone()

    assert response.status_code == 200
    assert query['redirect_uri'] == ['http://127.0.0.1:8000/']
    assert query['code_challenge_method'] == ['S256']
    assert 'https://www.googleapis.com/auth/calendar.events' in query['scope'][0].split()
    assert 'https://www.googleapis.com/auth/calendar.calendarlist.readonly' in query['scope'][0].split()
    assert state is not None
    assert len(state['code_verifier']) >= 43


def test_google_calendar_token_file_is_owner_only_even_when_rewritten(monkeypatch, tmp_path):
    token_path = tmp_path / 'google-calendar-token.json'
    token_path.write_text('old token', encoding='utf-8')
    token_path.chmod(0o644)
    monkeypatch.setattr(google_calendar_module, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(google_calendar_module, 'GOOGLE_TOKEN_PATH', token_path)

    google_calendar_module._write_credentials(SimpleNamespace(to_json=lambda: 'new token'))

    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600


def test_legacy_event_table_migrates_google_fields_without_losing_rows(monkeypatch, tmp_path):
    database_path = tmp_path / 'legacy-events.sqlite3'
    connection = sqlite3.connect(database_path)
    connection.execute('''
        CREATE TABLE events (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            start_at TEXT NOT NULL, end_at TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    connection.execute(
        'INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)',
        ('legacy-event', '既存予定', '', '2026-11-02T10:00:00+09:00',
         '2026-11-02T11:00:00+09:00', '2026-01-01', '2026-01-01'),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(database_module, 'DB_PATH', database_path)

    database_module.initialize_database()
    with database_module.open_database() as migrated:
        row = migrated.execute('SELECT * FROM events WHERE id = ?', ('legacy-event',)).fetchone()
        columns = {column['name'] for column in migrated.execute('PRAGMA table_info(events)')}
        calendar = migrated.execute(
            'SELECT calendar_id FROM google_calendar_preferences WHERE id = 1',
        ).fetchone()

    assert row['title'] == '既存予定'
    assert row['is_all_day'] == 0
    assert row['recurrence_json'] == '[]'
    assert row['google_event_id'] is None
    assert 'conflict_payload' in columns
    assert calendar['calendar_id'] == 'primary'


def test_gemini_generates_multiple_tasks_for_new_project(monkeypatch, tmp_path):
    request_payloads = []
    json_module = json

    def tool_call(call_id, name, arguments):
        return {
            'id': call_id,
            'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(arguments)},
        }

    def tool_response(call_id, name, arguments):
        return {'choices': [{'message': {
            'role': 'assistant', 'content': None,
            'tool_calls': [tool_call(call_id, name, arguments)],
        }}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            if len(request_payloads) == 1:
                reply = tool_response('call-create-project', 'create_project', {
                    'title': '架空ポッドキャスト制作',
                })
            elif len(request_payloads) == 2:
                created_project = json_module.loads(next(
                    message['content'] for message in reversed(json['messages'])
                    if message.get('role') == 'tool'
                ))
                reply = tool_response('call-list-project-tasks', 'list_tasks', {
                    'project_id': created_project['project']['id'],
                })
            elif len(request_payloads) == 3:
                list_arguments = json_module.loads(next(
                    tool_call['function']['arguments'] for message in reversed(json['messages'])
                    if message.get('role') == 'assistant'
                    for tool_call in message.get('tool_calls', [])
                    if tool_call['function']['name'] == 'list_tasks'
                ))
                project_id = list_arguments['project_id']
                reply = {'choices': [{'message': {
                    'role': 'assistant',
                    'content': None,
                    'tool_calls': [
                        tool_call('call-task-outline', 'create_task', {
                            'title': '番組テーマと対象を決める', 'project_id': project_id,
                        }),
                        tool_call('call-task-record', 'create_task', {
                            'title': '最初の台本を作る', 'project_id': project_id,
                        }),
                        tool_call('call-task-publish', 'create_task', {
                            'title': '収録して公開する', 'project_id': project_id,
                        }),
                    ],
                }}]}
            else:
                reply = {'choices': [{'message': {
                    'role': 'assistant', 'content': '最初の3つの作業に分けて登録したよ。',
                }}]}
            return SimpleNamespace(is_error=False, json=lambda: reply)

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={
            'content': 'ポッドキャストを始めるプロジェクトを作って、最初の作業もいくつか登録して',
        })
        projects = client.get('/api/projects').json()
        project = next(project for project in projects if project['title'] == '架空ポッドキャスト制作')
        tasks = client.get('/api/tasks', params={'project_id': project['id']}).json()

    assert response.status_code == 200
    assert '最初の3つ' in response.json()['assistant_message']['content']
    assert len(request_payloads) == 4
    assert len(tasks) == 3
    assert all(task['project_id'] == project['id'] for task in tasks)
    assert all(task['due_at'] is None and task['estimated_minutes'] is None for task in tasks)


def test_weekly_goal_review_runs_once_after_seven_days(monkeypatch, tmp_path):
    review_contexts = []

    async def fake_reply(messages, conversation_id=None):
        review_contexts.append([
            message['content'] for message in messages
            if message.get('role') == 'system' and '週次目標レビュー' in message.get('content', '')
        ])
        return '今週の目標を振り返ると、次は歌詞の下書きがよさそう。'

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module, 'generate_llm_reply', fake_reply)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        active_goal = client.post('/api/goals', json={
            'title': 'アルバムを完成する',
            'target_date': '2027-12-31',
        }).json()
        paused_goal = client.post('/api/goals', json={
            'title': '保留中の動画制作',
            'status': 'paused',
        }).json()
        project = client.post('/api/projects', json={
            'goal_id': active_goal['id'],
            'title': 'アルバム制作',
            'next_action': '歌詞の下書きを作る',
        }).json()
        client.post('/api/tasks', json={
            'title': 'Aメロを書く',
            'project_id': project['id'],
            'due_at': '2026-10-25T18:00:00+09:00',
        })
        connection = database_module.open_database()
        connection.execute(
            "UPDATE goals SET created_at = '2000-01-01T00:00:00+00:00' WHERE id IN (?, ?)",
            (active_goal['id'], paused_goal['id']),
        )
        connection.commit()
        connection.close()

        first = client.post('/api/chat', json={'content': 'こんにちは'})
        reviewed_goal = next(
            goal for goal in client.get('/api/goals').json() if goal['id'] == active_goal['id']
        )
        second = client.post('/api/chat', json={'content': 'ありがとう'})

    assert first.status_code == second.status_code == 200
    assert len(review_contexts[0]) == 1
    assert 'アルバムを完成する' in review_contexts[0][0]
    assert '歌詞の下書きを作る' in review_contexts[0][0]
    assert '保留中の動画制作' not in review_contexts[0][0]
    assert reviewed_goal['last_reviewed_at'] is not None
    assert review_contexts[1] == []


def test_initialize_database_migrates_legacy_tasks(monkeypatch, tmp_path):
    database_path = tmp_path / 'legacy.sqlite3'
    connection = sqlite3.connect(database_path)
    connection.execute(
        '''
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            due_at TEXT,
            estimated_minutes INTEGER,
            priority TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        )
        '''
    )
    connection.execute(
        '''
        INSERT INTO tasks (id, title, priority, status, created_at, updated_at)
        VALUES ('legacy-task', '既存タスク', 'normal', 'open', '2026-01-01', '2026-01-01')
        '''
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(database_module, 'DB_PATH', database_path)
    database_module.initialize_database()
    database_module.initialize_database()
    with database_module.open_database() as migrated:
        columns = {row['name'] for row in migrated.execute('PRAGMA table_info(tasks)').fetchall()}
        task = migrated.execute('SELECT * FROM tasks WHERE id = ?', ('legacy-task',)).fetchone()

    assert 'project_id' in columns
    assert task['title'] == '既存タスク'
    assert task['project_id'] is None


def test_initialize_database_migrates_schedule_and_routine_models(monkeypatch, tmp_path):
    database_path = tmp_path / 'legacy-schedule.sqlite3'
    connection = sqlite3.connect(database_path)
    connection.executescript(
        '''
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            due_at TEXT, estimated_minutes INTEGER, priority TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE task_allocations (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
            start_at TEXT NOT NULL, end_at TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE routine_occurrences (
            source_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            occurrence_date TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
            PRIMARY KEY (source_task_id, occurrence_date)
        );
        INSERT INTO tasks (id, title, priority, status, created_at, updated_at)
        VALUES ('legacy-task', '既存タスク', 'normal', 'open', '2026-01-01', '2026-01-01');
        INSERT INTO task_allocations (id, task_id, start_at, end_at, created_at, updated_at)
        VALUES ('legacy-allocation', 'legacy-task', '2026-01-02T10:00:00+09:00',
                '2026-01-02T11:00:00+09:00', '2026-01-01', '2026-01-01');
        INSERT INTO routine_occurrences (source_task_id, occurrence_date, task_id)
        VALUES ('legacy-task', '2026-01-02', 'legacy-task');
        ''',
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(database_module, 'DB_PATH', database_path)
    database_module.initialize_database()
    with database_module.open_database() as migrated:
        task_columns = {row['name'] for row in migrated.execute('PRAGMA table_info(tasks)')}
        event_columns = {row['name'] for row in migrated.execute('PRAGMA table_info(events)')}
        routine_occurrence_columns = {
            row['name'] for row in migrated.execute('PRAGMA table_info(routine_occurrences)')
        }
        allocation_indexes = migrated.execute("PRAGMA index_list('task_allocations')").fetchall()
        allocation = migrated.execute(
            'SELECT * FROM task_allocations WHERE id = ?', ('legacy-allocation',),
        ).fetchone()
        legacy_link = migrated.execute(
            'SELECT * FROM task_occurrence_links WHERE source_task_id = ?', ('legacy-task',),
        ).fetchone()
        migrated.execute(
            '''INSERT INTO task_allocations (id, task_id, start_at, end_at, created_at, updated_at)
               VALUES ('second-allocation', 'legacy-task', '2026-01-03T10:00:00+09:00',
                       '2026-01-03T11:00:00+09:00', '2026-01-01', '2026-01-01')''',
        )

    assert {'remaining_minutes', 'focus_level', 'splittable', 'flexibility'} <= task_columns
    assert {'kind', 'source', 'task_id', 'is_fixed', 'is_important'} <= event_columns
    assert {'routine_id', 'plan_id', 'schedule_id', 'status'} <= routine_occurrence_columns
    assert allocation['id'] == 'legacy-allocation'
    assert legacy_link['occurrence_date'] == '2026-01-02'
    assert not any(index['unique'] and index['origin'] == 'u' for index in allocation_indexes)


def test_tasks_are_splittable_by_default_and_legacy_rows_migrate_once(monkeypatch, tmp_path):
    db_path = tmp_path / 'splittable.sqlite3'
    monkeypatch.setattr(database_module, 'DB_PATH', db_path)
    with TestClient(norn_app.app) as client:
        created = client.post('/api/tasks', json={'title': '新規'}).json()
        assert created['splittable'] == 1
        legacy = client.post('/api/tasks', json={'title': '旧', 'splittable': False}).json()
    import sqlite3
    with sqlite3.connect(db_path) as connection:
        connection.execute('UPDATE tasks SET splittable = 0')
        connection.execute('PRAGMA user_version = 0')
    with TestClient(norn_app.app) as client:
        assert {task['splittable'] for task in client.get('/api/tasks').json()} == {1}
        client.patch(f"/api/tasks/{legacy['id']}", json={'splittable': False})
    with TestClient(norn_app.app) as client:
        assert next(task for task in client.get('/api/tasks').json() if task['id'] == legacy['id'])        ['splittable'] == 0


def test_task_metadata_is_persisted_and_validated(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'task-metadata.sqlite3')
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={
            'title': '集中作業', 'estimated_minutes': 90, 'remaining_minutes': 60,
            'focus_level': 4, 'preferred_period': 'morning', 'splittable': True,
            'min_session_minutes': 20, 'max_session_minutes': 45,
            'context': 'ノートPC', 'flexibility': 'flexible',
        })
        invalid_bounds = client.post('/api/tasks', json={
            'title': '不正な作業', 'estimated_minutes': 60,
            'min_session_minutes': 45, 'max_session_minutes': 30,
        })
        assert task.status_code == 201
        task_id = task.json()['id']
        updated = client.patch(f'/api/tasks/{task_id}', json={'remaining_minutes': 30, 'focus_level': 2})
        invalid_update = client.patch(
            f'/api/tasks/{task_id}', json={'min_session_minutes': 50},
        )

    assert task.json()['remaining_minutes'] == 60
    assert task.json()['focus_level'] == 4
    assert task.json()['splittable'] == 1
    assert task.json()['flexibility'] == 'flexible'
    assert invalid_bounds.status_code == 422
    assert updated.status_code == 200
    assert updated.json()['remaining_minutes'] == 30
    assert updated.json()['focus_level'] == 2
    assert invalid_update.status_code == 422


def test_execution_log_records_actuals_without_completing_task(monkeypatch, tmp_path, future_task_start):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'execution-log.sqlite3')
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={'title': '実績記録用', 'estimated_minutes': 60}).json()
        response = client.post('/api/execution-logs', json={
            'task_id': task['id'],
            'started_at': future_task_start.isoformat(),
            'ended_at': (future_task_start + timedelta(minutes=35)).isoformat(),
            'status': 'partial',
            'resume_point': '次はテストを実行する',
        })
        logs = client.get('/api/execution-logs', params={'task_id': task['id']})
        updated_task = client.get('/api/tasks').json()[0]

    assert response.status_code == 201
    assert response.json()['actual_minutes'] == 35
    assert response.json()['status'] == 'partial'
    assert response.json()['resume_point'] == '次はテストを実行する'
    assert len(logs.json()) == 1
    assert updated_task['status'] == 'open'


ROUTINE_WEEK = '2027-03-01'
TOKYO = ZoneInfo('Asia/Tokyo')


def backdate_work_session(session_id, minutes):
    started = (datetime.now(TOKYO) - timedelta(minutes=minutes)).isoformat(timespec='seconds')
    with closing(database_module.open_database()) as connection:
        connection.execute('UPDATE work_sessions SET started_at = ? WHERE id = ?', (started, session_id))
        connection.commit()


def test_work_session_records_actuals_resume_point_and_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'work-session.sqlite3')
    with TestClient(norn_app.app) as client:
        task = client.post('/api/tasks', json={'title': '作曲', 'estimated_minutes': 60}).json()
        assert client.get('/api/work-sessions/active').json() is None
        started = client.post('/api/work-sessions/start', json={'task_id': task['id']})
        duplicate = client.post('/api/work-sessions/start', json={'task_id': task['id']})
        active = client.get('/api/work-sessions/active').json()
        backdate_work_session(started.json()['id'], 45)
        finished = client.post(f"/api/work-sessions/{started.json()['id']}/finish", json={
            'status': 'partial', 'resume_point': 'Bメロから', 'interruption_reason': '会議', 'progress_percent': 60,
        })
        after = client.get('/api/work-sessions/active').json()
        second = client.post('/api/work-sessions/start', json={'task_id': task['id']})
        summary = client.get('/api/execution-summary').json()
        task_after = client.get('/api/tasks').json()[0]
        discarded = client.delete(f"/api/work-sessions/{second.json()['id']}")
        missing = client.post('/api/work-sessions/start', json={'task_id': str(uuid.uuid4())})
        empty = client.post('/api/work-sessions/start', json={})

    assert started.status_code == 201 and duplicate.status_code == 409
    assert active['title'] == '作曲' and active['resume_point'] == ''
    log = finished.json()
    assert finished.status_code == 200 and log['status'] == 'partial' and 44 <= log['actual_minutes'] <= 46
    assert log['interruption_reason'] == '会議' and log['progress_percent'] == 60
    assert after is None
    assert second.status_code == 201 and second.json()['resume_point'] == 'Bメロから'
    row = summary['tasks'][0]
    assert row['title'] == '作曲' and row['partial'] == 1 and row['resume_point'] == 'Bメロから'
    assert 44 <= row['actual_minutes'] <= 46 and row['estimated_minutes'] == 60
    assert summary['totals']['achievement_rate'] == 1.0
    assert task_after['status'] == 'open'
    assert missing.status_code == 404 and empty.status_code == 422 and discarded.status_code == 204


def test_execution_log_columns_migrate_on_existing_database(monkeypatch, tmp_path):
    path = tmp_path / 'old-logs.sqlite3'
    monkeypatch.setattr(database_module, 'DB_PATH', path)
    with TestClient(norn_app.app):
        pass
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript('''
            DROP TABLE work_sessions;
            ALTER TABLE execution_logs DROP COLUMN interruption_reason;
            ALTER TABLE execution_logs DROP COLUMN progress_percent;
        ''')
    with TestClient(norn_app.app) as client:
        columns = {row[1] for row in sqlite3.connect(path).execute('PRAGMA table_info(execution_logs)')}
        active = client.get('/api/work-sessions/active')

    assert {'interruption_reason', 'progress_percent'} <= columns and active.status_code == 200


def routine_planning_setup(monkeypatch, tmp_path, name, **overrides):
    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / f'{name}.sqlite3')
    monkeypatch.setattr(allocation_module, 'PLANNING_WORKDAYS', frozenset({0, 1, 2, 3, 4}))
    monkeypatch.setattr(allocation_module, 'PLANNING_DAY_START', '09:00')
    monkeypatch.setattr(allocation_module, 'PLANNING_DAY_END', '18:00')
    return {
        'title': '朝の練習', 'routine_type': 'achievement', 'target_count': 3, 'duration_minutes': 45,
        'min_count': 2, 'max_count': 5, 'preferred_period': 'morning',
        'adjustment_policy': 'flexible', 'flexible': True, **overrides,
    }


def test_gemini_creates_goal_and_linked_project_without_approval(monkeypatch, tmp_path):
    request_payloads = []

    def tool_response(call_id, name, arguments):
        return {'choices': [{'message': {
            'role': 'assistant',
            'content': None,
            'tool_calls': [{
                'id': call_id,
                'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)},
            }],
        }}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json, headers):
            request_payloads.append(json)
            if len(request_payloads) == 1:
                response = tool_response('call-create-goal', 'create_goal', {
                    'title': '自作曲を完成させる',
                    'target_date': '2027-12-31',
                })
            elif len(request_payloads) == 2:
                prior = json_module.loads(next(
                    message['content'] for message in reversed(json['messages'])
                    if message.get('role') == 'tool'
                ))
                response = tool_response('call-create-project', 'create_project', {
                    'title': 'アルバム制作',
                    'goal_id': prior['goal']['id'],
                    'next_action': '歌詞の下書きを作る',
                })
            else:
                response = {'choices': [{'message': {
                    'role': 'assistant', 'content': '目標に結びつけてプロジェクトを作成したよ。',
                }}]}
            return SimpleNamespace(is_error=False, json=lambda: response)

    import json as json_module

    monkeypatch.setattr(database_module, 'DB_PATH', tmp_path / 'norn.sqlite3')
    monkeypatch.setattr(settings_module, 'LLM_MODEL', 'test-model')
    monkeypatch.setattr(chat_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(consolidation, 'extract_due_memories', no_op_memory_extraction)
    with TestClient(norn_app.app) as client:
        response = client.post('/api/chat', json={
            'content': '「自作曲を完成させる」を目標にして、「アルバム制作」をプロジェクトとして追加して',
        })
        goals = client.get('/api/goals').json()

    assert response.status_code == 200
    assert len(request_payloads) == 3
    tool_names = {tool['function']['name'] for tool in request_payloads[0]['tools']}
    assert {'create_goal', 'create_project', 'list_goals', 'list_projects'} <= tool_names
    assert len(goals) == 1
    assert goals[0]['projects'][0]['title'] == 'アルバム制作'
    assert goals[0]['projects'][0]['goal_id'] == goals[0]['id']