import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator


LOCAL_TIMEZONE = ZoneInfo('Asia/Tokyo')


TaskStatus = Literal['open', 'in_progress', 'done', 'cancelled']


TaskPriority = Literal['low', 'normal', 'high']


TaskFlexibility = Literal['flexible', 'user_approval', 'fixed']


class TaskPayload(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    project_id: str | None = None
    description: str = Field(default='', max_length=4000)
    due_at: datetime | None = None
    estimated_minutes: int | None = Field(default=None, ge=1, le=1440)
    remaining_minutes: int | None = Field(default=None, ge=0, le=1440)
    priority: TaskPriority = 'normal'
    focus_level: int | None = Field(default=None, strict=True, ge=1, le=5)
    preferred_period: str | None = Field(default=None, max_length=80)
    splittable: bool = True
    min_session_minutes: int | None = Field(default=None, ge=1, le=1440)
    max_session_minutes: int | None = Field(default=None, ge=1, le=1440)
    context: str = Field(default='', max_length=2000)
    flexibility: TaskFlexibility = 'user_approval'

    @field_validator('title')
    @classmethod
    def clean_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError('タスク名を入力してください。')
        return value

    @field_validator('project_id')
    @classmethod
    def clean_project_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(uuid.UUID(value))
        except ValueError as error:
            raise ValueError('プロジェクトIDが不正です。') from error

    @field_validator('due_at')
    @classmethod
    def use_tokyo_timezone(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=LOCAL_TIMEZONE)
        return value.astimezone(LOCAL_TIMEZONE)

    @model_validator(mode='after')
    def validate_session_bounds(self):
        if (
            self.min_session_minutes is not None and self.max_session_minutes is not None
            and self.min_session_minutes > self.max_session_minutes
        ):
            raise ValueError('最低作業時間は最大作業時間以下にしてください。')
        return self


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    project_id: str | None = None
    description: str | None = Field(default=None, max_length=4000)
    due_at: datetime | None = None
    estimated_minutes: int | None = Field(default=None, ge=1, le=1440)
    remaining_minutes: int | None = Field(default=None, ge=0, le=1440)
    priority: TaskPriority | None = None
    status: TaskStatus | None = None
    focus_level: int | None = Field(default=None, strict=True, ge=1, le=5)
    preferred_period: str | None = Field(default=None, max_length=80)
    splittable: bool | None = None
    min_session_minutes: int | None = Field(default=None, ge=1, le=1440)
    max_session_minutes: int | None = Field(default=None, ge=1, le=1440)
    context: str | None = Field(default=None, max_length=2000)
    flexibility: TaskFlexibility | None = None

    @field_validator('title')
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError('タスク名を空にはできません。')
        return value

    @field_validator('project_id')
    @classmethod
    def clean_project_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(uuid.UUID(value))
        except ValueError as error:
            raise ValueError('プロジェクトIDが不正です。') from error

    @field_validator('due_at')
    @classmethod
    def use_tokyo_timezone(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=LOCAL_TIMEZONE)
        return value.astimezone(LOCAL_TIMEZONE)

    @model_validator(mode='after')
    def validate_session_bounds(self):
        minimum = self.min_session_minutes
        maximum = self.max_session_minutes
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError('最低作業時間は最大作業時間以下にしてください。')
        if any(self.model_fields_set.__contains__(field) and getattr(self, field) is None
               for field in ('splittable', 'context', 'flexibility')):
            raise ValueError('このタスク項目はnullにできません。')
        return self


class TaskSchedulePayload(BaseModel):
    start_at: datetime

    @field_validator('start_at')
    @classmethod
    def use_tokyo_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=LOCAL_TIMEZONE)
        return value.astimezone(LOCAL_TIMEZONE)


class TaskAllocationPayload(BaseModel):
    start_at: datetime
    end_at: datetime

    @field_validator('start_at', 'end_at')
    @classmethod
    def use_tokyo_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=LOCAL_TIMEZONE)
        return value.astimezone(LOCAL_TIMEZONE)

    @model_validator(mode='after')
    def validate_time_range(self):
        if self.end_at <= self.start_at:
            raise ValueError('終了時刻は開始時刻より後にしてください。')
        return self


def task_datetime_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TIMEZONE)
    return value.astimezone(LOCAL_TIMEZONE).isoformat(timespec='seconds')


class TaskDependenciesPayload(BaseModel):
    depends_on: list[str] = Field(default_factory=list, max_length=20)

    @field_validator('depends_on')
    @classmethod
    def clean_ids(cls, value: list[str]) -> list[str]:
        try:
            return sorted({str(uuid.UUID(item)) for item in value})
        except ValueError as error:
            raise ValueError('タスクIDが不正です。') from error
