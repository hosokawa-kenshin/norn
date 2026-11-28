from backend.voice import tts


def test_speech_configuration_uses_backend_python_symlink(tmp_path, monkeypatch):
    executable = tmp_path / 'venv' / 'bin' / 'python'
    executable.parent.mkdir(parents=True)
    target = tmp_path / 'system-python'
    target.touch()
    executable.symlink_to(target)
    model = tmp_path / 'voice.safetensors'
    model.touch()
    (tmp_path / 'config.json').touch()
    (tmp_path / 'style_vectors.npy').touch()
    monkeypatch.setattr(tts.sys, 'executable', str(executable))

    config = tts.speech_configuration({'NORN_TTS_MODEL': str(model)}, base=tmp_path)

    assert config.python == executable