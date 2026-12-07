import io
import uuid
import wave

import numpy as np
from faster_whisper.audio import decode_audio

from backend.core.settings import PROJECT_ROOT

DATA_DIR = PROJECT_ROOT / 'data/wake-calibration'
MAX_BYTES = 6 * 1024 * 1024


def store_clip(contents, directory=DATA_DIR):
    if not contents or len(contents) > MAX_BYTES:
        raise ValueError('録音サイズが不正です。15秒以内で録音してください。')
    samples = decode_audio(io.BytesIO(contents), sampling_rate=16000)
    if not 16000 <= len(samples) <= 16000 * 20 or not np.isfinite(samples).all():
        raise ValueError('1秒から20秒以内の音声を録音してください。')
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'wake-{uuid.uuid4().hex[:12]}.wav'
    pcm = (np.clip(samples, -1, 1) * 32767).astype('<i2')
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(pcm.tobytes())
    path.chmod(0o600)
    return {'path': str(path), 'seconds': round(len(samples) / 16000, 2),
            'rms': round(float(np.sqrt(np.mean(samples ** 2))), 6),
            'peak': round(float(np.max(np.abs(samples))), 6)}
