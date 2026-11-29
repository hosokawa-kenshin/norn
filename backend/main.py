import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.activity.logs import router as execution_router
from backend.activity.sessions import router as work_sessions_router
from backend.conversation.routes import router as chat_router
from backend.core import settings
from backend.core.database import initialize_database
from backend.integrations.google_calendar import router as google_calendar_router
from backend.memory import storage as memory_files
from backend.memory.consolidation import memory_worker
from backend.memory.service import router as memory_router
from backend.planning.goals import router as planning_router
from backend.planning.task_routes import router as tasks_router
from backend.schedule.google_events import router as events_router
from backend.schedule.reminders import router as reminders_router
from backend.schedule.topic_feed import initialize_topic_feed, router as topic_feed_router, topic_worker
from backend.schedule.work_calendar import router as work_calendar_router
from backend.voice import tts
from backend.voice.metrics import router as voice_metrics_router
from backend.voice.stt import is_model_loaded, router as voice_router
from backend.voice.tts import SpeechService, router as tts_router
from backend.voice.wake import router as wake_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    initialize_topic_feed()
    memory_files.migrate_legacy_memories()
    memory_files.ensure_summary()
    memory_files.migrate_markdown_documents()
    tts.speech = SpeechService()
    tts.speech.start()
    memory_task = asyncio.create_task(memory_worker())
    topic_task = asyncio.create_task(topic_worker())
    try:
        yield
    finally:
        tts.speech.close()
        memory_task.cancel()
        topic_task.cancel()
        try:
            await memory_task
        except asyncio.CancelledError:
            pass
        try:
            await topic_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title='NORN API', version='0.1.0', lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.NORN_FRONTEND_URL, 'http://127.0.0.1:5173', 'http://localhost:5173'],
    allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'],
    allow_headers=['Content-Type'],
)
app.include_router(chat_router)
app.include_router(events_router)
app.include_router(execution_router)
app.include_router(google_calendar_router)
app.include_router(memory_router)
app.include_router(planning_router)
app.include_router(reminders_router)
app.include_router(topic_feed_router)
app.include_router(work_sessions_router)
app.include_router(work_calendar_router)
app.include_router(tasks_router)
app.include_router(voice_router)
app.include_router(voice_metrics_router)
app.include_router(tts_router)
app.include_router(wake_router)


@app.get('/api/status')
def get_status() -> dict[str, Any]:
    return {
        'stt': {
            'engine': 'faster-whisper',
            'model': settings.STT_MODEL_NAME,
            'device': settings.STT_DEVICE,
            'model_loaded': is_model_loaded(),
        },
        'llm': {'configured': bool(settings.LLM_MODEL), 'model': settings.LLM_MODEL},
    }
