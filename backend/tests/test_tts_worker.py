from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from backend.voice.tts_worker import load_bert_model


def test_load_bert_model_legacy_api_converts_dtype_and_device():
    model = Mock()
    model.float.return_value = model
    model.to.return_value = model
    calls = []

    def load_model(language, pretrained_model_name_or_path=None):
        calls.append((language, pretrained_model_name_or_path))
        return model

    result = load_bert_model(SimpleNamespace(load_model=load_model), 'JP', Path('/bert'), 'cuda')

    assert result is model
    assert calls == [('JP', '/bert')]
    model.float.assert_called_once_with()
    model.to.assert_called_once_with('cuda')


def test_load_bert_model_device_map_api():
    calls = []
    model = object()

    def load_model(language, pretrained_model_name_or_path=None, device_map=None):
        calls.append((language, pretrained_model_name_or_path, device_map))
        return model

    result = load_bert_model(SimpleNamespace(load_model=load_model), 'JP', Path('/bert'), 'cuda:0')

    assert result is model
    assert calls == [('JP', '/bert', 'cuda:0')]