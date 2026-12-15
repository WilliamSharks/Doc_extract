"""Server-owned files for the access token and saved model settings."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import secrets
from tempfile import mkstemp

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKEN_PATH = PROJECT_ROOT / '.a23_token'
CONFIG_PATH = PROJECT_ROOT / 'A23_llm_config.local.json'


@contextmanager
def _locked(path):
    # Lock a separate inode so replacing the data file stays atomic across workers.
    lock = path.with_name(path.name + '.lock')
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), 'r+b') as stream:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield  # Closing the handle releases the lock on both platforms.


def _write_private(path, value):
    fd, temp = mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(value)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def access_token():
    token = os.environ.get('A23_API_TOKEN', '').strip()
    if token:
        return token
    with _locked(TOKEN_PATH):
        if TOKEN_PATH.is_symlink():
            raise RuntimeError('The token file cannot be a symbolic link.')
        if TOKEN_PATH.exists():
            TOKEN_PATH.chmod(0o600)
            token = TOKEN_PATH.read_text(encoding='utf-8').strip()
            if token:
                return token
        token = secrets.token_urlsafe(32)
        _write_private(TOKEN_PATH, token + '\n')
        logging.getLogger("uvicorn.error").info('Local token file saved.')
        return token


def read_model_settings():
    if CONFIG_PATH.is_symlink():
        raise RuntimeError('The local model settings file cannot be a symbolic link.')
    try:
        with CONFIG_PATH.open(encoding='utf-8') as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {}


def save_provider(config):
    with _locked(CONFIG_PATH):
        settings = read_model_settings()
        provider = config['provider']
        settings.setdefault('providers', {})[provider] = config
        settings['active'] = provider
        _write_private(CONFIG_PATH, json.dumps(settings, ensure_ascii=False, indent=2))


def delete_model_settings():
    with _locked(CONFIG_PATH):
        if CONFIG_PATH.exists():
            CONFIG_PATH.unlink()
            return True
        return False
