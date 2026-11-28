import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.core.database import open_database
from backend.planning.task_allocation import (
    find_task_slots,
    plan_task_allocations,
    plan_week_allocations,
)
from backend.planning.task_models import (
    TaskAllocationPayload,
    TaskDependenciesPayload,
    TaskPayload,
    TaskSchedulePayload,
    TaskStatus,
    TaskUpdate,
)
from backend.planning.tasks import (
    create_task_allocation_record,
    create_task_record,
    delete_task_allocation_record,
    delete_task_record,
    query_task_allocations,
    query_tasks,
    schedule_task_record,
    set_task_dependencies,
    unschedule_task_record,
    update_task_record,
)


router = APIRouter()


@router.get('/api/tasks')
def list_tasks(
    status: TaskStatus | None = None,
    due_before: datetime | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    return query_tasks(status, due_before, project_id)


@router.post('/api/tasks', status_code=201)
def create_task(payload: TaskPayload) -> dict[str, Any]:
    return create_task_record(payload)


@router.patch('/api/tasks/{task_id}')
def update_task(task_id: str, payload: TaskUpdate) -> dict[str, Any]:
    return update_task_record(task_id, payload)


@router.delete('/api/tasks/{task_id}', status_code=204)
def delete_task(task_id: str) -> None:
    delete_task_record(task_id)


@router.get('/api/task-allocations')
def list_task_allocations(start: datetime, end: datetime) -> list[dict[str, Any]]:
    return query_task_allocations(start, end)


@router.get('/api/tasks/{task_id}/allocations')
def list_task_allocations_for_task(task_id: str) -> list[dict[str, Any]]:
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクIDが不正です。') from error
    with closing(open_database()) as connection:
        return [dict(row) for row in connection.execute(
            '''SELECT * FROM task_allocations WHERE task_id = ? ORDER BY start_at''',
            (task_id,),
        ).fetchall()]


@router.post('/api/tasks/{task_id}/allocations', status_code=201)
def create_task_allocation(task_id: str, payload: TaskAllocationPayload) -> dict[str, Any]:
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクIDが不正です。') from error
    return create_task_allocation_record(task_id, payload)


@router.delete('/api/tasks/{task_id}/allocations/{allocation_id}', status_code=204)
def delete_task_allocation(task_id: str, allocation_id: str) -> None:
    try:
        task_id = str(uuid.UUID(task_id))
        allocation_id = str(uuid.UUID(allocation_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクまたは作業枠のIDが不正です。') from error
    delete_task_allocation_record(task_id, allocation_id)


@router.get('/api/tasks/{task_id}/available-slots')
def get_task_slots(
    task_id: str,
    from_at: datetime,
    through_at: datetime,
    limit: int = Query(default=5, ge=1, le=10),
) -> dict[str, Any]:
    return find_task_slots(task_id, from_at, through_at, limit)


@router.get('/api/tasks/{task_id}/allocation-plan')
def get_task_allocation_plan(
    task_id: str,
    from_at: datetime,
    through_at: datetime,
    distinct_days: int | None = Query(default=None, ge=1, le=8),
) -> dict[str, Any]:
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクIDが不正です。') from error
    return plan_task_allocations(task_id, from_at, through_at, distinct_days)


@router.get('/api/task-allocation-plan')
def get_week_allocation_plan(from_at: datetime, through_at: datetime) -> dict[str, Any]:
    return plan_week_allocations(from_at, through_at)


@router.put('/api/tasks/{task_id}/dependencies')
def put_task_dependencies(task_id: str, payload: TaskDependenciesPayload) -> dict[str, Any]:
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクIDが不正です。') from error
    return {'task_id': task_id, 'depends_on': set_task_dependencies(task_id, payload.depends_on)}


@router.put('/api/tasks/{task_id}/schedule')
def schedule_task(task_id: str, payload: TaskSchedulePayload) -> dict[str, Any]:
    return schedule_task_record(task_id, payload.start_at)


@router.delete('/api/tasks/{task_id}/schedule', status_code=204)
def unschedule_task(task_id: str) -> None:
    unschedule_task_record(task_id)
