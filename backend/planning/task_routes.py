import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException

from backend.planning.task_models import (
    TaskDependenciesPayload,
    TaskPayload,
    TaskStatus,
    TaskUpdate,
)
from backend.planning.tasks import (
    create_task_record,
    delete_task_record,
    query_tasks,
    set_task_dependencies,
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


@router.put('/api/tasks/{task_id}/dependencies')
def put_task_dependencies(task_id: str, payload: TaskDependenciesPayload) -> dict[str, Any]:
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as error:
        raise HTTPException(status_code=422, detail='タスクIDが不正です。') from error
    return {'task_id': task_id, 'depends_on': set_task_dependencies(task_id, payload.depends_on)}
