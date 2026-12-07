import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import database, settings
from backend.memory import consolidation, storage
from backend.schedule import topic_feed


@pytest.fixture
def topic_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(database, 'DB_PATH', tmp_path / 'test.sqlite3')
    monkeypatch.setattr(storage, 'MEMORY_DIR', tmp_path / 'memory')
    topic_feed.initialize_topic_feed()
    app = FastAPI()
    app.include_router(topic_feed.router)
    return TestClient(app)


def test_jobs_initialize_once_and_validate(topic_environment):
    client = topic_environment
    jobs = client.get('/api/topic-jobs').json()
    assert [job['time'] for job in jobs] == ['07:20', '12:00', '19:00']
    assert client.delete(f'/api/topic-jobs/{jobs[0]["id"]}').status_code == 204
    topic_feed.initialize_topic_feed()
    assert [job['time'] for job in client.get('/api/topic-jobs').json()] == ['12:00', '19:00']
    assert client.post('/api/topic-jobs', json={'time': '25:00'}).status_code == 422
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': [7]}).status_code == 422
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': [2, 0]}).status_code == 201
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': [0, 2]}).status_code == 409
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': []}).status_code == 409
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': [2, 4]}).status_code == 409
    assert client.post('/api/topic-jobs', json={'time': '08:00', 'weekdays': [1]}).status_code == 201
    assert client.post('/api/topic-jobs', json={'time': '12:00', 'weekdays': [0]}).status_code == 409
    assert client.delete('/api/topic-jobs/missing').status_code == 404


def test_due_runs_are_unique_and_respect_weekdays(topic_environment):
    topic_feed.create_topic_job(topic_feed.TopicJobPayload(time='08:00', weekdays=[0]))
    monday = datetime(2026, 11, 30, 8, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    assert len(topic_feed.claim_due(monday)) == 1
    assert topic_feed.claim_due(monday) == []
    assert topic_feed.claim_due(monday.replace(day=1, month=12)) == []


def test_scheduler_skips_a_missed_minute(monkeypatch, topic_environment):
    tokyo = ZoneInfo('Asia/Tokyo')
    times = iter([
        datetime(2026, 11, 29, 11, 59, 50, tzinfo=tokyo),
        datetime(2026, 11, 29, 12, 0, 30, tzinfo=tokyo),
        datetime(2026, 11, 29, 12, 0, 30, tzinfo=tokyo),
    ])

    class FakeDatetime:
        @staticmethod
        def now(_):
            return next(times)

    calls = 0

    async def fake_sleep(_):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(topic_feed, 'datetime', FakeDatetime)
    monkeypatch.setattr(topic_feed.asyncio, 'sleep', fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(topic_feed.topic_worker())
    with closing(database.open_database()) as connection:
        assert connection.execute('SELECT COUNT(*) FROM topic_runs').fetchone()[0] == 0


def test_scheduler_dispatches_due_job(monkeypatch, topic_environment):
    tokyo = ZoneInfo('Asia/Tokyo')
    times = iter([
        datetime(2026, 11, 29, 11, 59, 50, tzinfo=tokyo),
        datetime(2026, 11, 29, 12, 0, 1, tzinfo=tokyo),
        datetime(2026, 11, 29, 12, 0, 1, tzinfo=tokyo),
    ])
    dispatched = []

    class FakeDatetime:
        @staticmethod
        def now(_):
            return next(times)

    async def run():
        done = asyncio.Event()
        calls = 0

        async def fake_sleep(_):
            nonlocal calls
            calls += 1
            if calls == 2:
                await done.wait()
                raise asyncio.CancelledError

        async def fake_execute(run_id, job_id, scheduled):
            dispatched.append((run_id, job_id, scheduled))
            done.set()

        monkeypatch.setattr(topic_feed, 'datetime', FakeDatetime)
        monkeypatch.setattr(topic_feed.asyncio, 'sleep', fake_sleep)
        monkeypatch.setattr(topic_feed, 'execute_topic_run', fake_execute)
        with pytest.raises(asyncio.CancelledError):
            await topic_feed.topic_worker()

    asyncio.run(run())
    assert len(dispatched) == 1
    assert dispatched[0][2] == datetime(2026, 11, 29, 12, 0, tzinfo=tokyo)


def test_search_precedes_grounded_generation_without_sending_memory(topic_environment, monkeypatch):
    storage.MEMORY_DIR.mkdir()
    (storage.MEMORY_DIR / 'MEMORY.md').write_text('Python: PRIVATE EXAMPLE', encoding='utf-8')
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic='ボカコレ', enabled=True))
    genre = topic_feed.choose_genre(now)
    assert genre == 'ボカコレ'
    captured = []
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')

    async def fake_post(client, url, **kwargs):
        captured.append(kwargs['json'])
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({
            'content': 'ボカコレの新しい企画が発表されました。', 'kind': 'other', 'source_indexes': [0],
            'supporting_quotes': [{'source_index': 0, 'quote': '新しい企画の発表'}],
        }, ensure_ascii=False)}}]}, request=httpx.Request('POST', url))

    async def fake_search(arguments):
        captured.append(arguments)
        return {'ok': True, 'results': [{'title': 'ボカコレの企画', 'url': 'https://example.com', 'content': '新しい企画の発表'}]}

    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    content, sources = asyncio.run(topic_feed.generate_topic(genre))
    assert 'ボカコレ' in content
    assert sources[0]['url'] == 'https://example.com'
    assert 'PRIVATE EXAMPLE' not in json.dumps(captured, ensure_ascii=False)
    assert captured[0] == {'query': 'ボカコレ 最新情報'}
    assert '新しい企画の発表' in json.dumps(captured[1], ensure_ascii=False)
    asyncio.run(topic_feed.generate_topic('新しいイベント'))
    assert captured[2] == {'query': '新しいイベント 最新情報'}


def test_interest_registration_and_rotation(topic_environment):
    client = topic_environment
    assert client.get('/api/topic-interests').json() == []
    assert client.put('/api/topic-interests', json={'topic': '   ', 'enabled': True}).status_code == 422
    assert client.put('/api/topic-interests', json={'topic': 'APIキー: secret-value', 'enabled': True}).status_code == 422
    assert client.put('/api/topic-interests', json={'topic': '新しいイベント', 'enabled': True}).status_code == 200
    assert client.put('/api/topic-interests', json={'topic': 'ボカコレ', 'enabled': True}).status_code == 200
    topic_feed.add_extracted_interests(['ボカデュオ'])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    first = topic_feed.choose_genre(now)
    with closing(database.open_database()) as connection:
        connection.execute('INSERT INTO topic_feed (genre, content, sources, created_at) VALUES (?, ?, ?, ?)',
                           (first, '内容', '[]', database.now_iso()))
        connection.commit()
    assert topic_feed.choose_genre(now) != first
    client.put('/api/topic-interests', json={'topic': 'ボカコレ', 'enabled': False})
    topic_feed.add_extracted_interests(['ボカコレ'])
    assert next(item for item in client.get('/api/topic-interests').json() if item['topic'] == 'ボカコレ')['enabled'] is False


def test_failed_topic_rotates_on_next_run(topic_environment, monkeypatch):
    client = topic_environment
    for topic in ('架空の音楽祭', '架空の映画祭'):
        assert client.put('/api/topic-interests', json={'topic': topic, 'enabled': True}).status_code == 200
    selected = []

    async def generate(topic):
        selected.append(topic)
        if len(selected) == 1:
            raise ValueError('紹介できる情報がありません。')
        return '紹介文', [{'title': '公開情報', 'url': 'https://example.com'}]

    monkeypatch.setattr(topic_feed, 'generate_topic', generate)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    first_run, first_job = topic_feed.claim_due(now)[0]
    asyncio.run(topic_feed.execute_topic_run(first_run, first_job, now))
    next_day = now.replace(day=30)
    second_run, second_job = topic_feed.claim_due(next_day)[0]
    asyncio.run(topic_feed.execute_topic_run(second_run, second_job, next_day))
    assert len(selected) == 2 and selected[0] != selected[1]
    assert client.get('/api/topic-feed').json()['items'][0]['genre'] == selected[1]
    with closing(database.open_database()) as connection:
        rows = connection.execute('SELECT status, topic FROM topic_runs ORDER BY id').fetchall()
    assert [(row['status'], row['topic']) for row in rows] == [('failed', selected[0]), ('success', selected[1])]


def test_concurrent_runs_choose_different_topics(topic_environment):
    for topic in ('架空の音楽祭', '架空の映画祭'):
        topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic=topic, enabled=True))
    noon = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    first, _ = topic_feed.claim_due(noon)[0]
    second, _ = topic_feed.claim_due(noon.replace(hour=19))[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        selected = list(pool.map(lambda run_id: topic_feed.choose_genre(noon, run_id), [first, second]))
    assert len(set(selected)) == 2
    assert None not in selected


def test_topic_runs_migrate_without_losing_existing_history(monkeypatch, tmp_path):
    path = tmp_path / 'old.sqlite3'
    monkeypatch.setattr(database, 'DB_PATH', path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute('''CREATE TABLE topic_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
            scheduled_at TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
            UNIQUE(job_id, scheduled_at))''')
        connection.execute("INSERT INTO topic_runs (job_id, scheduled_at, status, error) VALUES ('old', '2026-01-01', 'failed', 'old error')")
    topic_feed.initialize_topic_feed()
    topic_feed.initialize_topic_feed()
    with closing(database.open_database()) as connection:
        row = connection.execute("SELECT status, error, topic FROM topic_runs WHERE job_id = 'old'").fetchone()
    assert (row['status'], row['error'], row['topic']) == ('failed', 'old error', None)


def test_empty_topic_response_explains_possible_lack_of_search_results(topic_environment, monkeypatch):
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')

    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '公開情報', 'url': 'https://example.com', 'content': '情報です。'}]}

    async def fake_post(client, url, **kwargs):
        value = {'query': '公開情報'} if kwargs['json'].get('response_format') else {'content': ''}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    with pytest.raises(ValueError, match='検索結果が不十分な可能性'):
        asyncio.run(topic_feed.generate_topic('公開情報'))


def test_insufficient_search_results_retry_with_an_alternative_query(topic_environment, monkeypatch):
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')
    queries = []
    requests = []

    async def fake_search(arguments):
        queries.append(arguments['query'])
        content = '無関係な情報です。' if len(queries) == 1 else '架空イベントの募集期間は12月1日からです。'
        return {'ok': True, 'results': [{'title': '公開情報', 'url': 'https://example.com', 'content': content}]}

    async def fake_post(client, url, **kwargs):
        payload = kwargs['json']
        requests.append(payload)
        if payload.get('response_format'):
            value = {'query': '架空の別名'}
        elif len(queries) == 1:
            value = {'content': ''}
        else:
            value = {'content': '架空イベントの募集が12月1日から始まります。', 'kind': 'other', 'source_indexes': [0],
                     'supporting_quotes': [{'source_index': 0, 'quote': '募集期間は12月1日からです。'}]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    content, sources = asyncio.run(topic_feed.generate_topic('架空の正式名称'))
    assert queries == ['架空の正式名称 最新情報', '架空の別名 最新情報']
    assert '募集' in content and sources[0]['url'] == 'https://example.com'
    assert json.loads(requests[-1]['messages'][1]['content'])['topic'] == '架空の正式名称'


def test_insufficient_results_do_not_retry_indefinitely(topic_environment, monkeypatch):
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')
    attempts = []

    async def insufficient(_genre, query, _now):
        attempts.append(query)
        raise topic_feed.InsufficientTopicResults('検索結果が不十分です。')

    async def alternative(_genre):
        return '架空の別名'

    monkeypatch.setattr(topic_feed, '_generate_topic_for_query', insufficient)
    monkeypatch.setattr(topic_feed, '_alternative_topic_query', alternative)
    with pytest.raises(topic_feed.InsufficientTopicResults, match='検索結果が不十分'):
        asyncio.run(topic_feed.generate_topic('架空の正式名称'))
    assert attempts == ['架空の正式名称 最新情報', '架空の別名 最新情報']


@pytest.mark.parametrize(('end_date', 'end_time', 'quote', 'accepted'), [
    ('2026-06-28', None, '開催終了日は2026年6月28日です。', False),
    ('2026-11-29', '20:30', '終了は2026年11月29日20時30分です。', True),
    ('2026-11-29', '19:30', '終了は2026年11月29日19時30分です。', False),
    ('2026-11-29', None, '開催終了日は2026年11月29日です。', False),
    ('2026-11-29', '20:30', '終了は2026年11月29日21時30分です。', False),
    ('2026-12-01', None, '開催終了日は2026年12月1日です。', True),
    ('2026-12-01', None, '開催終了日は未発表です。', False),
    ('2026-12-01', None, '開催終了日は2026年12月2日です。', False),
])
def test_event_requires_current_date_and_verifiable_unfinished_end_date(
    topic_environment, monkeypatch, end_date, end_time, quote, accepted,
):
    now = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    captured = []

    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '架空音楽祭', 'url': 'https://example.com',
                                         'content': '架空音楽祭のお知らせです。' + quote}]}

    async def fake_post(client, url, **kwargs):
        captured.append(json.loads(kwargs['json']['messages'][1]['content']))
        value = {'content': '架空音楽祭を紹介します。', 'kind': 'event', 'event_end_date': end_date,
                 'event_end_time': end_time, 'event_date_quote': quote, 'source_indexes': [0],
                 'supporting_quotes': [{'source_index': 0, 'quote': '架空音楽祭のお知らせです。'}]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    if accepted:
        content, _ = asyncio.run(topic_feed._generate_topic_for_query('架空音楽祭', '架空音楽祭', now))
        assert '架空音楽祭' in content
    else:
        with pytest.raises(topic_feed.NoUpcomingEvent):
            asyncio.run(topic_feed._generate_topic_for_query('架空音楽祭', '架空音楽祭', now))
    assert captured[0]['current_datetime'] == '2026-11-29T20:00:00+09:00'


def test_event_rejects_date_quote_not_in_selected_sources(topic_environment, monkeypatch):
    now = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo('Asia/Tokyo'))

    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '架空音楽祭', 'url': 'https://example.com',
                                         'content': '架空音楽祭のお知らせです。'}]}

    async def fake_post(client, url, **kwargs):
        value = {'content': '架空音楽祭を紹介します。', 'kind': 'event', 'event_end_date': '2026-12-01',
                 'event_date_quote': '開催終了日は2026年12月1日です。', 'source_indexes': [0],
                 'supporting_quotes': [{'source_index': 0, 'quote': '架空音楽祭のお知らせです。'}]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    with pytest.raises(topic_feed.NoUpcomingEvent):
        asyncio.run(topic_feed._generate_topic_for_query('架空音楽祭', '架空音楽祭', now))


def test_empty_event_response_without_reason_is_treated_as_no_upcoming_event(topic_environment, monkeypatch):
    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '架空音楽祭', 'url': 'https://example.com',
                                         'content': '開催終了日は2026年6月28日です。'}]}

    async def fake_post(client, url, **kwargs):
        value = {'kind': 'event', 'content': '', 'event_end_date': '2026-06-28'}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    now = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    with pytest.raises(topic_feed.NoUpcomingEvent):
        asyncio.run(topic_feed._generate_topic_for_query('架空音楽祭', '架空音楽祭', now))


def test_no_upcoming_event_tries_another_topic_and_records_attempts(topic_environment, monkeypatch):
    for topic in ('架空の音楽祭', '架空の映画祭'):
        topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic=topic, enabled=True))
    selected = []

    async def generate(topic):
        selected.append(topic)
        if len(selected) == 1:
            raise topic_feed.NoUpcomingEvent('今後のイベントなし')
        return '別の話題', [{'title': '公開情報', 'url': 'https://example.com'}]

    monkeypatch.setattr(topic_feed, 'generate_topic', generate)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    run_id, job_id = topic_feed.claim_due(now)[0]
    asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    assert len(selected) == 2 and selected[0] != selected[1]
    assert topic_environment.get('/api/topic-feed').json()['items'][0]['genre'] == selected[1]
    with closing(database.open_database()) as connection:
        rows = connection.execute('SELECT topic FROM topic_run_attempts WHERE run_id = ?', (run_id,)).fetchall()
    assert {row['topic'] for row in rows} == set(selected)


def test_no_upcoming_event_limits_topic_attempts(topic_environment, monkeypatch):
    for topic in ('架空祭A', '架空祭B', '架空祭C', '架空祭D'):
        topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic=topic, enabled=True))
    selected = []

    async def generate(topic):
        selected.append(topic)
        raise topic_feed.NoUpcomingEvent('今後のイベントなし')

    monkeypatch.setattr(topic_feed, 'generate_topic', generate)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    run_id, job_id = topic_feed.claim_due(now)[0]
    asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    assert len(selected) == len(set(selected)) == 3
    job = next(item for item in topic_environment.get('/api/topic-jobs').json() if item['id'] == job_id)
    assert job['last_status'] == 'failed' and 'イベント' in job['last_error']


@pytest.mark.parametrize('quote', ['架空の情報が発表されました', '短文'])
def test_generated_topic_requires_verifiable_source_quotes(topic_environment, monkeypatch, quote):
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')

    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '公開イベント', 'url': 'https://example.com', 'content': '公開イベントのお知らせです。'}]}

    async def fake_post(client, url, **kwargs):
        value = {'content': 'イベントを紹介します。', 'kind': 'other', 'source_indexes': [0],
                 'supporting_quotes': [{'source_index': 0, 'quote': quote}]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(value, ensure_ascii=False)}}]},
                              request=httpx.Request('POST', url))

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', fake_post)
    with pytest.raises(ValueError, match='根拠'):
        asyncio.run(topic_feed.generate_topic('ボカコレ'))


def test_sensitive_search_results_are_not_sent_to_llm(topic_environment, monkeypatch):
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')

    async def fake_search(_):
        return {'ok': True, 'results': [{'title': '公開イベント', 'url': 'https://example.com', 'content': 'APIキー: private-value'}]}

    async def unexpected_post(*args, **kwargs):
        raise AssertionError('Sensitive search content reached the LLM')

    monkeypatch.setattr(topic_feed, 'search_web', fake_search)
    monkeypatch.setattr(topic_feed, 'post_llm_request', unexpected_post)
    async def same_query(genre):
        return genre
    monkeypatch.setattr(topic_feed, '_alternative_topic_query', same_query)
    with pytest.raises(ValueError, match='検索結果'):
        asyncio.run(topic_feed.generate_topic('ボカコレ'))


def test_memory_consolidation_adds_dynamic_topics_with_valid_sources(topic_environment, monkeypatch):
    note = {
        'id': 'test-note', 'category': 'preference', 'content': 'ボカコレに興味がある。',
        'source_type': 'explicit', 'source_conversation_id': None,
        'created_at': '2026-11-29T09:00:00+09:00', 'updated_at': '2026-11-29T09:00:00+09:00',
    }
    storage.put_daily('2026-11-29', note)
    calls = []

    async def memory_request(prompt, data):
        calls.append(data)
        return {'operations': [], 'public_topics': [
            {'topic': 'ボカコレ', 'source_id': 'test-note'},
            {'topic': '新しいイベント', 'source_id': 'test-note'},
            {'topic': '存在しない根拠', 'source_id': 'missing'},
        ]}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    name, text, digest = storage.changed_notes({})[0]
    asyncio.run(consolidation._consolidate_note(name, text, digest))
    interests = topic_environment.get('/api/topic-interests').json()
    assert next(item for item in interests if item['topic'] == 'ボカコレ')['enabled']
    assert next(item for item in interests if item['topic'] == '新しいイベント')['enabled']
    assert all(item['topic'] != '存在しない根拠' for item in interests)
    assert len(calls) == 1


def test_topic_backfill_processes_existing_summary_and_notes_and_resumes(topic_environment, monkeypatch):
    storage.MEMORY_DIR.mkdir()
    (storage.MEMORY_DIR / 'MEMORY.md').write_text('# 長期記憶\n- 架空音楽祭が好き。\n', encoding='utf-8')
    storage.put_daily('2026-11-29', {
        'id': 'old-note', 'category': 'preference', 'content': '架空ゲームに興味がある。',
        'source_type': 'explicit', 'source_conversation_id': None,
        'created_at': '2026-11-29T09:00:00+09:00', 'updated_at': '2026-11-29T09:00:00+09:00',
    })
    topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic='架空音楽祭', enabled=False))
    monkeypatch.setattr(consolidation, 'MEMORY_EXTRACTION_MAX_MESSAGES', 1)
    calls = []

    async def memory_request(prompt, records):
        assert prompt == consolidation.TOPIC_BACKFILL_PROMPT
        calls.append(records[0]['content'])
        if len(calls) == 2:
            raise ValueError('temporary failure')
        topic = '架空音楽祭' if '音楽祭' in records[0]['content'] else '架空ゲーム'
        return {'public_topics': [{'topic': topic, 'source_id': records[0]['id']}]}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    with pytest.raises(ValueError, match='temporary failure'):
        asyncio.run(consolidation._backfill_topics())
    asyncio.run(consolidation._backfill_topics())
    asyncio.run(consolidation._backfill_topics())
    assert len(calls) == 3
    assert calls[1] == calls[2]
    assert calls[0] != calls[1]
    assert {item['topic']: item['enabled'] for item in topic_environment.get('/api/topic-interests').json()} == {
        '架空音楽祭': False, '架空ゲーム': True,
    }
    assert storage.read_state()['topic_backfill_complete'] is True
    assert storage.read_summary() == '# 長期記憶\n- 架空音楽祭が好き。\n'


def test_memory_worker_runs_topic_backfill_once(topic_environment, monkeypatch):
    storage.MEMORY_DIR.mkdir()
    (storage.MEMORY_DIR / 'MEMORY.md').write_text('# 長期記憶\n- 架空音楽祭が好き。\n', encoding='utf-8')
    monkeypatch.setattr(consolidation, 'check_llm_available', lambda: None)
    monkeypatch.setattr(consolidation, 'claim_memory_extraction_batch', lambda: None)
    calls = []

    async def memory_request(prompt, records):
        calls.append(prompt)
        return {'public_topics': [{'topic': '架空音楽祭', 'source_id': records[0]['id']}]}

    monkeypatch.setattr(consolidation, '_memory_json_request', memory_request)
    asyncio.run(consolidation.extract_due_memories())
    asyncio.run(consolidation.extract_due_memories())
    assert calls == [consolidation.TOPIC_BACKFILL_PROMPT]
    assert topic_environment.get('/api/topic-interests').json() == [{'topic': '架空音楽祭', 'enabled': True}]


def test_no_matching_memory_and_search_failure_are_recorded(topic_environment, monkeypatch):
    client = topic_environment
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    run_id, job_id = topic_feed.claim_due(now)[0]
    asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    job = next(item for item in client.get('/api/topic-jobs').json() if item['id'] == job_id)
    assert job['last_status'] == 'failed'
    assert 'トピック' in job['last_error']
    assert client.get('/api/topic-feed').json()['items'] == []

    monkeypatch.setattr(topic_feed, 'choose_genre', lambda _now, _run_id, _excluded: '音楽')
    monkeypatch.setattr(settings, 'LLM_MODEL', 'fake')

    async def failed_search(_):
        return {'ok': False, 'error': '検索に失敗しました。'}

    monkeypatch.setattr(topic_feed, 'search_web', failed_search)
    run_id, job_id = topic_feed.claim_due(now.replace(day=30))[0]
    asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    job = next(item for item in client.get('/api/topic-jobs').json() if item['id'] == job_id)
    assert job['last_error'] == '検索に失敗しました。'
    assert client.get('/api/topic-feed').json()['items'] == []


def test_feed_pagination_and_deleted_inflight_job(topic_environment, monkeypatch):
    client = topic_environment
    with closing(database.open_database()) as connection:
        connection.executemany(
            'INSERT INTO topic_feed (genre, content, sources, created_at) VALUES (?, ?, ?, ?)',
            [('音楽', str(index), '[]', database.now_iso()) for index in range(33)],
        )
        connection.commit()
    first = client.get('/api/topic-feed').json()
    second = client.get('/api/topic-feed', params={'before': first['next_before']}).json()
    assert len(first['items']) == 30
    assert len(second['items']) == 3
    assert second['next_before'] is None
    assert not {item['id'] for item in first['items']} & {item['id'] for item in second['items']}

    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    run_id, job_id = topic_feed.claim_due(now)[0]
    topic_feed.set_topic_interest(topic_feed.TopicInterestPayload(topic='音楽', enabled=True))
    monkeypatch.setattr(topic_feed, 'choose_genre', lambda _now, _run_id, _excluded: '音楽')
    async def delete_during_generation(_):
        topic_feed.delete_topic_job(job_id)
        return '話題', []
    monkeypatch.setattr(topic_feed, 'generate_topic', delete_during_generation)
    asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    assert len(client.get('/api/topic-feed').json()['items']) == 30
    with closing(database.open_database()) as connection:
        assert connection.execute('SELECT status FROM topic_runs WHERE id = ?', (run_id,)).fetchone()['status'] == 'cancelled'


def test_interrupted_run_is_recorded(topic_environment, monkeypatch):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo('Asia/Tokyo'))
    run_id, job_id = topic_feed.claim_due(now)[0]
    monkeypatch.setattr(topic_feed, 'choose_genre', lambda _now, _run_id, _excluded: '音楽')

    async def interrupted(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(topic_feed, 'generate_topic', interrupted)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(topic_feed.execute_topic_run(run_id, job_id, now))
    job = next(item for item in topic_environment.get('/api/topic-jobs').json() if item['id'] == job_id)
    assert job['last_status'] == 'failed'
    assert '停止' in job['last_error']
