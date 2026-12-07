import ctypes
import math
import platform
import sys
import tempfile
import threading
from importlib import metadata
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from backend.core.settings import MAX_AUDIO_BYTES, NORN_API_URL, NORN_FRONTEND_URL, STT_COMPUTE_TYPE, STT_DEVICE, STT_MODEL_NAME, logger

router = APIRouter()
model_lock = threading.Lock()
transcription_model: Any | None = None
streaming_model: Any | None = None
streaming_ready = False
streaming_model_lock = threading.Lock()
streaming_inference_lock = threading.Lock()

CUDA_LIBRARIES = (
    ('nvidia-cublas-cu12', 'nvidia/cublas/lib/libcublasLt.so.12'),
    ('nvidia-cublas-cu12', 'nvidia/cublas/lib/libcublas.so.12'),
    ('nvidia-cudnn-cu13', 'nvidia/cudnn/lib/libcudnn.so.9'),
)


def cuda_library_paths() -> list[Path]:
    libraries = []
    for package, relative_path in CUDA_LIBRARIES:
        try:
            path = Path(metadata.distribution(package).locate_file(relative_path))
        except metadata.PackageNotFoundError as error:
            raise RuntimeError(f'GPU音声認識に必要な{package}がありません。') from error
        if not path.is_file():
            raise RuntimeError(f'GPU音声認識に必要な{package}のライブラリがありません。')
        libraries.append(path)
    return libraries


@router.get('/api/transcribe/streaming-status')
def streaming_status() -> dict[str, bool]:
    if sys.platform != 'linux' or platform.machine() != 'x86_64':
        return {'enabled': False}
    import ctranslate2

    if ctranslate2.get_cuda_device_count() == 0:
        return {'enabled': False}
    try:
        cuda_library_paths()
    except RuntimeError as error:
        logger.warning('GPU transcription configuration error: %s', error)
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {'enabled': True}


def is_model_loaded() -> bool:
    return transcription_model is not None


def get_transcription_model() -> Any:
    global transcription_model
    if transcription_model is None:
        with model_lock:
            if transcription_model is None:
                from faster_whisper import WhisperModel

                transcription_model = WhisperModel(
                    STT_MODEL_NAME,
                    device=STT_DEVICE,
                    compute_type=STT_COMPUTE_TYPE,
                )
    return transcription_model


def transcribe_file(path: Path, hands_free: bool = False) -> dict[str, Any]:
    model = get_transcription_model()
    segments, info = model.transcribe(
        str(path),
        language='ja',
        beam_size=5,
        vad_filter=True,
        vad_parameters={'threshold': 0.35} if hands_free else None,
    )
    text = ''.join(segment.text for segment in segments).strip()
    return {'text': text, 'language': info.language, 'duration': round(info.duration, 2)}


def get_streaming_model() -> Any:
    global streaming_model
    if streaming_model is None:
        with streaming_model_lock:
            if streaming_model is None:
                for library in cuda_library_paths():
                    ctypes.CDLL(str(library), mode=ctypes.RTLD_GLOBAL)
                from faster_whisper import WhisperModel

                streaming_model = WhisperModel(STT_MODEL_NAME, device='cuda', compute_type='float16')
    return streaming_model


def transcribe_chunk(samples: Any, start: float, end: float) -> str:
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    vad_options = VadOptions(threshold=0.35, min_silence_duration_ms=250, speech_pad_ms=100)
    speech = get_speech_timestamps(samples, vad_options)
    if not any(item['end'] > start * 16000 and item['start'] < end * 16000 for item in speech):
        return ''
    with streaming_inference_lock:
        segments, _ = get_streaming_model().transcribe(
            samples,
            language='ja',
            beam_size=5,
            vad_filter=True,
            vad_parameters=vad_options,
            word_timestamps=True,
        )
        words = []
        for segment in segments:
            if segment.words is None:
                raise RuntimeError('Whisper did not return word timestamps')
            words.extend(word.word for word in segment.words if start <= (word.start + word.end) / 2 < end)
        return ''.join(words)


def prepare_streaming_model() -> None:
    global streaming_ready
    import numpy as np

    with streaming_inference_lock:
        if not streaming_ready:
            model = get_streaming_model()
            segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), language='ja', beam_size=1)
            list(segments)
            streaming_ready = True


@router.post('/api/transcribe/prepare')
async def prepare_streaming_audio(request: Request) -> dict[str, bool]:
    if request.headers.get('origin') not in {NORN_FRONTEND_URL, NORN_API_URL}:
        raise HTTPException(status_code=403, detail='NORNの画面から音声認識を開始してください。')
    try:
        await run_in_threadpool(prepare_streaming_model)
    except Exception as error:
        logger.exception('Streaming transcription initialization failed')
        raise HTTPException(status_code=503, detail='GPU音声認識を開始できません。CUDAの設定を確認してください。') from error
    return {'ready': True}


@router.post('/api/transcribe/chunk')
async def transcribe_audio_chunk(
    request: Request,
    audio: UploadFile = File(...),
    start: float = Form(...),
    end: float = Form(...),
) -> dict[str, str]:
    import numpy as np

    try:
        if request.headers.get('origin') not in {NORN_FRONTEND_URL, NORN_API_URL}:
            raise HTTPException(status_code=403, detail='NORNの画面から音声を送信してください。')
        if audio.content_type != 'application/octet-stream':
            raise HTTPException(status_code=415, detail='PCM音声を送信してください。')
        contents = await audio.read(48000 * 4 + 1)
        if not contents or len(contents) % 4 or len(contents) > 48000 * 4:
            raise HTTPException(status_code=400, detail='音声区間が不正です。')
        samples = np.frombuffer(contents, dtype='<f4')
        if (not np.isfinite(samples).all() or np.max(np.abs(samples)) > 1.01
                or not math.isfinite(start) or not math.isfinite(end)
                or not 0 <= start < end <= len(samples) / 16000):
            raise HTTPException(status_code=400, detail='音声区間が不正です。')
        try:
            text = await run_in_threadpool(transcribe_chunk, samples, start, end)
        except Exception as error:
            logger.exception('Streaming transcription failed')
            raise HTTPException(status_code=503, detail='GPU音声認識に失敗しました。CUDAの設定を確認してください。') from error
        return {'text': text}
    finally:
        await audio.close()


@router.post('/api/transcribe')
async def transcribe_audio(audio: UploadFile = File(...), hands_free: bool = Form(False)) -> dict[str, Any]:
    if not audio.content_type or not audio.content_type.startswith('audio/'):
        raise HTTPException(status_code=415, detail='音声ファイルを送信してください。')

    contents = await audio.read(MAX_AUDIO_BYTES + 1)
    if not contents:
        raise HTTPException(status_code=400, detail='録音データが空です。')
    if len(contents) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail='音声は20MB以下にしてください。')

    suffix_by_type = {
        'audio/webm': '.webm',
        'audio/mp4': '.m4a',
        'audio/ogg': '.ogg',
        'audio/wav': '.wav',
        'audio/x-wav': '.wav',
    }
    suffix = suffix_by_type.get(audio.content_type.split(';', 1)[0], '.webm')
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temporary_file:
            temporary_file.write(contents)
            temporary_path = Path(temporary_file.name)
        return await run_in_threadpool(transcribe_file, temporary_path, hands_free)
    except Exception as error:
        logger.exception('Local transcription failed')
        raise HTTPException(
            status_code=503,
            detail='ローカル音声認識を開始できませんでした。モデルの初回ダウンロードと設定を確認してください。',
        ) from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        await audio.close()
