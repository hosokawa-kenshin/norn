import os
from dataclasses import replace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.core import settings
from backend.tools import prepare_fillers
from backend.voice import fillers, tts


@pytest.fixture
def configured_speech(tmp_path, monkeypatch):
    assets = [tmp_path / name for name in ('model.safetensors', 'config.json', 'style_vectors.npy')]
    for path in assets:
        path.write_bytes(b'asset')
    bert = tmp_path / 'bert'
    bert.mkdir()
    (bert / 'model.safetensors').write_bytes(b'bert')
    config = tts.SpeechConfiguration(tmp_path / 'python', *assets, 'cpu', bert, 0, 'Neutral')
    monkeypatch.setattr(settings, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(tts, 'speech_configuration', lambda: config)
    monkeypatch.setattr(fillers, 'last_selected', None)
    return config


def test_filler_serves_cached_clips_without_tts_and_avoids_repeats(configured_speech, monkeypatch):
    directory = fillers.cache_directory(configured_speech)
    directory.mkdir(parents=True)
    for phrase, audio in zip(fillers.PHRASES, (b'first', b'second')):
        fillers.clip_path(directory, phrase).write_bytes(audio)
    monkeypatch.setattr(tts.speech, 'synthesize', lambda text: pytest.fail('must not synthesize on request'))
    app = FastAPI()
    app.include_router(tts.router)
    with TestClient(app) as client:
        first = client.get('/api/speech/filler')
        second = client.get('/api/speech/filler')
    assert first.status_code == second.status_code == 200
    assert {first.content, second.content} == {b'first', b'second'}
    assert first.headers['content-type'] == 'audio/wav'
    assert first.headers['cache-control'] == 'no-store'


def test_missing_or_changed_model_cache_returns_explicit_error(configured_speech):
    app = FastAPI()
    app.include_router(tts.router)
    directory = fillers.cache_directory(configured_speech)
    directory.mkdir(parents=True)
    fillers.clip_path(directory, fillers.PHRASES[0]).write_bytes(b'audio')
    with TestClient(app) as client:
        assert client.get('/api/speech/filler').status_code == 200
        configured_speech.model.write_bytes(b'new model')
        response = client.get('/api/speech/filler')
    assert response.status_code == 503
    assert '未準備' in response.json()['detail']


def test_obsolete_casual_clip_is_not_selected(configured_speech):
    directory = fillers.cache_directory(configured_speech)
    directory.mkdir(parents=True)
    fillers.clip_path(directory, 'うん。').write_bytes(b'old casual clip')
    fillers.clip_path(directory, 'かしこまりました。').write_bytes(b'polite clip')
    app = FastAPI()
    app.include_router(tts.router)
    with TestClient(app) as client:
        response = client.get('/api/speech/filler')
    assert response.status_code == 200
    assert response.content == b'polite clip'


def test_prepare_resumes_and_surfaces_generation_failure(configured_speech, monkeypatch):
    monkeypatch.setattr(fillers, 'PHRASES', ('one', 'two'))
    produced = []

    class FakeService:
        def __init__(self):
            self.state = {'state': 'ready'}

        def start(self):
            pass

        def close(self):
            pass

        def synthesize(self, text):
            produced.append(text)
            if text == 'two' and produced.count('two') == 1:
                raise HTTPException(status_code=502)
            return text.encode(), 0.1

    monkeypatch.setattr(tts, 'SpeechService', FakeService)
    assert prepare_fillers.main() == 1
    assert prepare_fillers.main() == 0
    assert prepare_fillers.main() == 0
    assert produced == ['one', 'two', 'two']
    directory = fillers.cache_directory(configured_speech)
    assert fillers.clip_path(directory, 'one').read_bytes() == b'one'
    assert fillers.clip_path(directory, 'two').read_bytes() == b'two'
    assert not list(directory.glob('*.tmp'))


def test_cache_changes_with_bert_weights_or_style(configured_speech):
    original = fillers.cache_directory(configured_speech)
    assert fillers.cache_directory(replace(configured_speech, style='Other')) != original
    weights = configured_speech.bert_model / 'model.safetensors'
    os.utime(weights, ns=(weights.stat().st_atime_ns, weights.stat().st_mtime_ns + 1_000_000))
    assert fillers.cache_directory(configured_speech) != original
