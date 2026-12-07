"""Local test credentials. Only authenticated ciphertext travels with a step."""
import base64
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .schema import origin


class PasswordError(RuntimeError):
    pass


def _key(create):
    directory = Path(os.environ.get("QA_KEY_DIR") or Path.home() / ".ai-automation-testing")
    path = directory / "recording.key"
    if create and not path.exists():
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Publish a complete key without overwriting one created by another recorder.
        with NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(AESGCM.generate_key(bit_length=256))
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return AESGCM(path.read_bytes())


def _scope(project_dir, stand, form):
    project = os.path.normcase(str(Path(project_dir).resolve()))
    return json.dumps([project, origin(stand), origin(form)]).encode()


def seal(value, project_dir, stand, form):
    try:
        nonce = os.urandom(12)
        data = _key(True).encrypt(nonce, value.encode(), _scope(project_dir, stand, form))
        return base64.urlsafe_b64encode(nonce + data).decode("ascii")
    except (OSError, ValueError):
        raise PasswordError("Не удалось защитить пароль. Проверьте доступ к папке профиля и повторите запись.") from None


def unseal(token, project_dir, stand, form):
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        return _key(False).decrypt(raw[:12], raw[12:], _scope(project_dir, stand, form)).decode()
    except (OSError, ValueError, InvalidTag):
        raise PasswordError("Пароль недоступен для этого проекта или адреса. Запишите вход заново.") from None
