import hashlib
import json
import random
import threading
from pathlib import Path

from backend.core import settings

PHRASES = (
    'はい。', 'かしこまりました。', '承知いたしました。', 'はい、承知しました。',
    'はい、かしこまりました。', 'わかりました。', 'そうなのですね。', 'なるほど、そうなのですね。',
    '少々お待ちください。', '少々お待ちくださいね。', '少しお待ちください。', '少しお待ちくださいね。',
    'はい、少々お待ちください。', 'はい、少しお待ちくださいね。', 'かしこまりました。少々お待ちください。',
    '承知しました。少々お待ちください。', '少し考えますね。', '少し考えてみますね。',
    '少々考えさせてください。', 'はい、考えてみますね。', 'かしこまりました。考えてみますね。',
    '承知しました。考えてみます。', 'はい、確認いたします。', '少し確認いたしますね。',
    '確認してみますね。', 'はい、確認しますね。', 'なるほど、少々お待ちください。',
    'そうなのですね。少しお待ちください。', 'はい、お話を伺いました。', 'はい、伺いました。',
    'かしこまりました。少しお待ちください。', '承知いたしました。少しお待ちください。',
)

selection_lock = threading.Lock()
last_selected: Path | None = None


def cache_directory(config):
    digest = hashlib.sha256()
    assets = [config.model, config.config, config.style_vectors]
    if config.bert_model is not None:
        assets.extend(
            config.bert_model / name
            for name in ('config.json', 'model.safetensors', 'pytorch_model.bin', 'tokenizer.json')
            if (config.bert_model / name).is_file()
        )
    for path in assets:
        stat = path.stat()
        digest.update(str(path.resolve()).encode())
        digest.update(f'{stat.st_size}:{stat.st_mtime_ns}'.encode())
    digest.update(json.dumps({
        'bert': str(config.bert_model),
        'speaker_id': config.speaker_id,
        'style': config.style,
    }, ensure_ascii=False, sort_keys=True).encode())
    return settings.DATA_DIR / 'speech-fillers' / digest.hexdigest()[:24]


def clip_path(directory: Path, phrase: str) -> Path:
    return directory / (hashlib.sha256(phrase.encode()).hexdigest()[:24] + '.wav')


def select_clip(directory: Path) -> Path | None:
    global last_selected
    with selection_lock:
        available = [clip_path(directory, phrase) for phrase in PHRASES]
        available = [path for path in available if path.is_file()]
        if not available:
            return None
        candidates = [path for path in available if path != last_selected]
        last_selected = random.choice(candidates or available)
        return last_selected
