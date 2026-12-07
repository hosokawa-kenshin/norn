import os
import tempfile
import time

from backend.voice import fillers, tts


def main() -> int:
    try:
        config = tts.speech_configuration()
        directory = fillers.cache_directory(config)
        pending = [phrase for phrase in fillers.PHRASES if not fillers.clip_path(directory, phrase).is_file()]
        if not pending:
            print(f'相づち音声は{len(fillers.PHRASES)}件準備済みです。')
            return 0
        directory.mkdir(parents=True, exist_ok=True)
        service = tts.SpeechService()
        service.start()
        try:
            deadline = time.monotonic() + 900
            while service.state['state'] == 'loading' and time.monotonic() < deadline:
                time.sleep(0.5)
            if service.state['state'] != 'ready':
                raise RuntimeError(service.state.get('error', '音声ワーカーを開始できませんでした。'))
            for index, phrase in enumerate(pending, 1):
                audio, _ = service.synthesize(phrase)
                temporary_path = None
                try:
                    with tempfile.NamedTemporaryFile(dir=directory, suffix='.tmp', delete=False) as temporary:
                        temporary_path = temporary.name
                        temporary.write(audio)
                    os.replace(temporary_path, fillers.clip_path(directory, phrase))
                    temporary_path = None
                finally:
                    if temporary_path is not None:
                        os.unlink(temporary_path)
                print(f'相づち音声を準備中: {index}/{len(pending)}', flush=True)
        finally:
            service.close()
        print(f'相づち音声を{len(fillers.PHRASES)}件用意しました。')
        return 0
    except Exception:
        tts.settings.logger.exception('Filler audio preparation failed')
        print('相づち音声を準備できませんでした。ログと音声設定を確認してください。')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
