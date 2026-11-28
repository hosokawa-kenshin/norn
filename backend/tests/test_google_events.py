import uuid
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError

from backend.core import database
from backend.integrations import google_calendar
from backend.main import app
from backend.schedule import google_events, reminders


def event(event_id, start='2026-11-28T10:00:00+09:00', end='2026-11-28T11:00:00+09:00', **extra):
    return {'id': event_id, 'summary': event_id, 'start': {'dateTime': start},
            'end': {'dateTime': end}, **extra}


def request(result=None, error=None):
    return Mock(headers={}, execute=Mock(return_value=result, side_effect=error))


@pytest.fixture
def calendar(monkeypatch, tmp_path):
    monkeypatch.setattr(database, 'DB_PATH', tmp_path / 'calendar.sqlite3')
    database.initialize_database()
    with closing(database.open_database()) as db, db:
        db.execute("UPDATE google_calendar_preferences SET calendar_id = 'direct' WHERE id = 1")
    events = Mock()
    service = Mock()
    service.events.return_value = events
    monkeypatch.setattr(google_calendar, '_calendar_service', lambda: service)
    monkeypatch.setattr(reminders, '_notice_cache', None)
    return TestClient(app), events, service


def test_google_expands_paged_occurrences_without_using_old_db(calendar):
    client, events, _ = calendar
    with closing(database.open_database()) as db, db:
        db.execute("""INSERT INTO events (id, title, start_at, end_at, created_at, updated_at)
                      VALUES ('local-only', 'old', '2026-11-28T10:00:00+09:00',
                              '2026-11-28T11:00:00+09:00', 'old', 'old')""")
    events.list.side_effect = [
        request({'items': [event('instance-28', recurringEventId='series'), {'id': 'cancelled', 'status': 'cancelled'}],
                 'nextPageToken': 'next'}),
        request({'items': [event('instance-29', '2026-11-29T12:00:00+09:00',
                                 '2026-11-29T13:00:00+09:00', recurringEventId='series'),
                           {'id': 'all-day', 'start': {'date': '2026-11-29'}, 'end': {'date': '2026-11-30'}}]}),
    ]
    response = client.get('/api/events', params={'start': '2026-11-28', 'end': '2026-11-30'})
    assert response.status_code == 200
    first, second, all_day = response.json()
    assert first['id'] != second['id']
    assert first['series_id'] == second['series_id'] != first['id']
    assert second['start_at'] == '2026-11-29T12:00:00+09:00'
    assert all_day['is_all_day'] and all_day['end_at'] == '2026-11-30T00:00:00+09:00'
    first_page, second_page = [call.kwargs for call in events.list.call_args_list]
    assert first_page['calendarId'] == 'direct' and first_page['singleEvents'] is True
    assert first_page['timeMin'] == '2026-11-28T00:00:00+09:00'
    assert second_page == {**first_page, 'pageToken': 'next'}
    events.insert.assert_not_called()
    with closing(database.open_database()) as db:
        assert db.execute('SELECT id FROM events').fetchall()[0]['id'] == 'local-only'


def test_google_crud_distinguishes_instance_series_and_calendar(calendar):
    client, events, service = calendar
    events.insert.return_value = request(event('series', recurrence=['RRULE:FREQ=DAILY']))
    payload = {'title': '練習', 'start_at': '2026-11-28T10:00:00+09:00', 'end_at': '2026-11-28T11:00:00+09:00',
               'recurrence': ['RRULE:FREQ=DAILY']}
    created = client.post('/api/events', json=payload)
    assert created.status_code == 201
    assert events.insert.call_args.kwargs['body']['recurrence'] == payload['recurrence']
    series_id = created.json()['id']
    instance = event('instance', recurringEventId='series', etag='"original"')
    events.list.return_value = request({'items': [instance]})
    found = google_events.execute_schedule_tool('list_events', {'start_at': '2026-11-28', 'end_at': '2026-11-29'})
    instance_id = found['events'][0]['id']
    assert found['events'][0]['series_id'] == series_id
    events.get.return_value = request(instance)
    patch = request({**instance, 'summary': '変更'})
    events.patch.return_value = patch
    changed = google_events.execute_schedule_tool('update_event', {'event_id': instance_id, 'title': '変更'})
    assert changed['ok'] and changed['event']['title'] == '変更'
    assert events.patch.call_args.kwargs == {'calendarId': 'direct', 'eventId': 'instance', 'body': {'summary': '変更'}}
    assert patch.headers == {'If-Match': '"original"'}
    assert client.delete(f'/api/events/{series_id}').status_code == 204
    events.delete.assert_called_once_with(calendarId='direct', eventId='series')
    events.reset_mock()
    service.calendarList.return_value.get.return_value = request({'id': 'other', 'accessRole': 'owner'})
    assert client.put('/api/google-calendar/calendar', json={'calendar_id': 'other'}).status_code == 200
    assert events.mock_calls == []
    assert client.delete(f'/api/events/{instance_id}').status_code == 409
    events.delete.assert_not_called()
    events.list.return_value = request(error=HttpError(SimpleNamespace(status=503, reason='Unavailable'), b'{}'))
    assert client.get('/api/events', params={'start': '2026-11-28', 'end': '2026-11-29'}).status_code == 502


def test_google_notice_deduplicates_polling_and_extends_one_instance(calendar):
    _, events, _ = calendar
    now = datetime.now(reminders.LOCAL_TIMEZONE).replace(microsecond=0)
    instance = event('instance', (now - timedelta(minutes=2)).isoformat(), now.isoformat(),
                     recurringEventId='series', etag='"original"')
    events.list.return_value = request({'items': [instance]})
    notices = reminders.claim_notices(reminders.NoticeRequest(), now=now)
    assert [message['content'] for message in notices['messages']][0] == '「instance」の開始時刻です。'
    assert '終了時刻' in notices['messages'][1]['content']
    assert reminders.claim_notices(reminders.NoticeRequest(), now=now + timedelta(seconds=5))['messages'] == []
    events.list.assert_called_once()
    events.list.return_value = request({})
    events.get.return_value = request(instance)
    events.patch.return_value = request({**instance, 'end': {'dateTime': (now + timedelta(minutes=10)).isoformat()}})
    instance_id = google_events._serialize(instance, 'direct')['id']
    result = reminders.execute_reminder_tool({'kind': 'event', 'item_id': instance_id, 'expected_end': now.isoformat(), 'minutes': 10})
    assert result['ok']
    assert events.patch.call_args.kwargs['eventId'] == 'instance'
    assert set(events.patch.call_args.kwargs['body']) == {'end'}


def test_retired_feature_endpoints_and_old_allocations_are_inert(calendar):
    client, events, _ = calendar
    assert client.post('/api/google-calendar/sync').status_code == 404
    assert client.get('/api/routines').status_code == 404
    assert client.get('/api/task-allocations').status_code == 404
    task = client.post('/api/tasks', json={'title': '通常タスク', 'estimated_minutes': 15}).json()
    task_id = task['id']
    assert client.put(f'/api/tasks/{task_id}/schedule', json={}).status_code == 404
    with closing(database.open_database()) as db, db:
        db.execute("""INSERT INTO task_allocations VALUES (?, ?, ?, ?, ?, ?)""",
                   ('archived-slot', task_id, '2026-11-28T10:00:00+09:00', '2026-11-28T10:15:00+09:00', 't', 't'))
    session = client.post('/api/work-sessions/start', json={'task_id': task_id})
    assert session.status_code == 201
    assert client.post(f"/api/work-sessions/{session.json()['id']}/finish", json={}).status_code == 200
    assert client.patch(f'/api/tasks/{task_id}', json={'status': 'done'}).json()['status'] == 'done'
    assert client.delete(f'/api/tasks/{task_id}').status_code == 204
    assert client.get('/api/tasks').json() == []
    assert client.post('/api/work-sessions/start', json={'occurrence_id': str(uuid.uuid4())}).status_code == 422
    with closing(database.open_database()) as db:
        assert db.execute('SELECT id FROM task_allocations').fetchone()['id'] == 'archived-slot'
        assert db.execute('SELECT task_id FROM execution_logs').fetchone()['task_id'] == task_id
    assert events.mock_calls == []
