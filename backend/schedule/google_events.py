from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from fastapi import APIRouter, HTTPException
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from pydantic import ValidationError

from backend.integrations import google_calendar as google
from backend.schedule.events import EventPayload, SCHEDULE_TOOLS as LOCAL_TOOLS, event_datetime_iso

router = APIRouter()
SCHEDULE_TOOLS = deepcopy(LOCAL_TOOLS)
for tool in SCHEDULE_TOOLS:
    tool['function']['description'] = tool['function']['description'].replace('NORN内', 'Google Calendar')
    if tool['function']['name'] in {'update_event', 'delete_event'}:
        tool['function']['description'] += ' 繰り返し予定のidはその回のみ、series_idは全回。全回への明示的な依頼がある場合だけseries_idを使う。'


def _client():
    calendar = google.selected_calendar_id()
    try:
        return google._calendar_service().events(), calendar
    except RefreshError as error:
        raise HTTPException(401, 'Google Calendarに再接続してください。') from error
    except (TransportError, OSError) as error:
        raise HTTPException(502, 'Google Calendarに接続できません。') from error


def _scope(calendar: str) -> str:
    return sha256(calendar.encode()).hexdigest()[:24]


def _event_id(reference: str, calendar: str) -> str:
    scope, _, event_id = reference.partition(':')
    if scope != _scope(calendar) or not event_id:
        raise HTTPException(409, '対象カレンダーが変わったか、予定IDが古くなっています。予定を再取得してください。')
    return event_id


def _execute(request):
    try:
        return request.execute(num_retries=0)
    except HttpError as error:
        status = google._http_error_status(error)
        if status in (401, 403, 404, 409, 410, 412, 429):
            raise HTTPException(404 if status == 410 else status, 'Google Calendarの予定を取得・変更できません。接続、権限、対象の予定を確認してください。') from error
        raise HTTPException(502, 'Google Calendarへの操作に失敗しました。再操作する前に予定を確認してください。') from error
    except RefreshError as error:
        raise HTTPException(401, 'Google Calendarに再接続してください。') from error
    except (OSError, TransportError) as error:
        raise HTTPException(502, 'Google Calendarとの通信に失敗しました。再操作する前に予定を確認してください。') from error


def _serialize(raw: dict[str, Any], calendar: str) -> dict[str, Any]:
    result = google._canonical_remote(raw)
    result['id'] = f"{_scope(calendar)}:{raw['id']}"
    result['calendar_scope'] = _scope(calendar)
    if raw.get('recurringEventId'):
        result['series_id'] = f"{_scope(calendar)}:{raw['recurringEventId']}"
        result['occurrence_id'] = result['id']
    return result


def _body(payload: EventPayload) -> dict[str, Any]:
    def boundary(value: datetime) -> dict[str, str]:
        if payload.is_all_day:
            return {'date': value.date().isoformat()}
        return {'dateTime': value.isoformat(), 'timeZone': 'Asia/Tokyo'}

    return {
        'summary': payload.title, 'description': payload.description,
        'start': boundary(payload.start_at), 'end': boundary(payload.end_at),
        'recurrence': payload.recurrence,
    }


@router.get('/api/events')
def list_events(start: datetime, end: datetime) -> list[dict[str, Any]]:
    start, end = map(event_datetime_iso, (start, end))
    if start >= end:
        raise HTTPException(422, '期間の終了は開始より後にしてください。')
    if datetime.fromisoformat(end) - datetime.fromisoformat(start) > timedelta(days=366):
        raise HTTPException(422, '検索期間は366日以内で指定してください。')
    events, calendar = _client()
    options = dict(calendarId=calendar, timeMin=start, timeMax=end, singleEvents=True,
                   showDeleted=False, orderBy='startTime', maxResults=2500)
    result = []
    while True:
        page = _execute(events.list(**options))
        result.extend(_serialize(item, calendar) for item in page.get('items', []) if item.get('status') != 'cancelled')
        next_page = page.get('nextPageToken')
        if not next_page:
            return result
        options['pageToken'] = next_page


@router.post('/api/events', status_code=201)
def create_event(payload: EventPayload) -> dict[str, Any]:
    events, calendar = _client()
    return _serialize(_execute(events.insert(calendarId=calendar, body=_body(payload))), calendar)


@router.get('/api/events/{event_id}')
def get_event(event_id: str) -> dict[str, Any]:
    events, calendar = _client()
    return _serialize(_execute(events.get(calendarId=calendar, eventId=_event_id(event_id, calendar))), calendar)


def _update(reference: str, changes: dict[str, Any], *, expected_end: datetime | None = None) -> dict[str, Any]:
    events, calendar = _client()
    event_id = _event_id(reference, calendar)
    current = _execute(events.get(calendarId=calendar, eventId=event_id))
    previous = _serialize(current, calendar)
    if current.get('status') == 'cancelled' or not previous['start_at'] or not previous['end_at']:
        raise HTTPException(409, '予定が既に取り消されています。')
    if expected_end is not None and (previous['is_all_day'] or previous['end_at'] != event_datetime_iso(expected_end)):
        raise HTTPException(409, '通知後に予定が変更されています。最新の予定を確認してください。')
    fields = {'title', 'description', 'start_at', 'end_at', 'is_all_day', 'recurrence'}
    if not changes or changes.keys() - fields:
        raise HTTPException(422, '変更する予定の項目が不正です。')
    if current.get('recurringEventId') and changes.get('recurrence'):
        raise HTTPException(422, '繰り返しルールを変更する場合はシリーズ全体を指定してください。')
    # Keep untouched Google fields (attendees, original time zone, reminders, etc.).
    validation = {**previous, **changes}
    if not validation['title'] and 'title' not in changes:
        validation['title'] = '（タイトルなし）'
    if 'recurrence' not in changes:
        validation['recurrence'] = []
    try:
        payload = EventPayload.model_validate(validation)
    except ValidationError as error:
        raise HTTPException(422, '予定名・日時・繰り返し設定を確認してください。') from error
    new_values = _body(payload)
    body = {remote: new_values[remote] for local, remote in (
        ('title', 'summary'), ('description', 'description'), ('recurrence', 'recurrence'),
    ) if local in changes and previous[local] != getattr(payload, local)}
    if {'start_at', 'end_at', 'is_all_day'} & changes.keys():
        time_fields = ('start', 'end') if payload.is_all_day != previous['is_all_day'] else tuple(
            name for name, argument in (('start', 'start_at'), ('end', 'end_at'))
            if argument in changes and previous[argument] != event_datetime_iso(getattr(payload, argument)))
        for name in time_fields:
            body[name] = new_values[name]
            zone = current.get(name, {}).get('timeZone')
            if zone and not payload.is_all_day:
                body[name]['timeZone'] = zone
    if current.get('recurringEventId'):
        body.pop('recurrence', None)
    if not body:
        return previous
    request = events.patch(calendarId=calendar, eventId=event_id, body=body)
    if current.get('etag'):
        request.headers['If-Match'] = current['etag']
    return _serialize(_execute(request), calendar)


@router.put('/api/events/{event_id}')
def update_event(event_id: str, payload: EventPayload) -> dict[str, Any]:
    return _update(event_id, payload.model_dump())


@router.delete('/api/events/{event_id}', status_code=204)
def delete_event(event_id: str) -> None:
    events, calendar = _client()
    _execute(events.delete(calendarId=calendar, eventId=_event_id(event_id, calendar)))


def execute_schedule_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    args = dict(arguments)
    try:
        if name == 'list_events':
            return {'ok': True, 'events': list_events(datetime.fromisoformat(args['start_at']), datetime.fromisoformat(args['end_at']))}
        if name == 'create_event':
            result = create_event(EventPayload.model_validate(args))
        elif name == 'update_event':
            result = _update(args.pop('event_id'), args)
        elif name == 'delete_event':
            delete_event(args['event_id'])
            return {'ok': True, 'summary': 'Google Calendarの予定を削除しました。'}
        else:
            return {'ok': False, 'error': '利用できないツールです。'}
        return {'ok': True, 'event': result, 'summary': f"Google Calendarの予定「{result['title']}」を保存しました。",
                'committed': True}
    except HTTPException as error:
        return {'ok': False, 'error': error.detail}
    except (KeyError, TypeError, ValueError, ValidationError):
        return {'ok': False, 'error': '予定ID・日時・繰り返しなど、操作に必要な項目が不正です。'}
