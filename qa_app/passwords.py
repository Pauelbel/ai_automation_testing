"""Local credentials encrypted with a profile key and bound to their purpose."""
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
            # Windows rename refuses to overwrite an existing destination, even
            # on volumes where creating hard links isn't supported or permitted.
            if os.name == "nt":
                os.rename(tmp.name, path)
            else:
                os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return AESGCM(path.read_bytes())


def _project(project_dir):
    return os.path.normcase(str(Path(project_dir).resolve()))


def _scope(project_dir, stand, form):
    return json.dumps([_project(project_dir), origin(stand), origin(form)]).encode()


def _encrypt(value, scope):
    nonce = os.urandom(12)
    data = _key(True).encrypt(nonce, value.encode(), scope)
    return base64.urlsafe_b64encode(nonce + data).decode("ascii")


def _decrypt(token, scope):
    raw = base64.b64decode(token, altchars=b"-_", validate=True)
    return _key(False).decrypt(raw[:12], raw[12:], scope).decode()


def _api_scope(project_dir, base_url):
    return json.dumps(["api-key-v1", _project(project_dir), base_url]).encode()


def _variable_scope(project_dir, variable_id):
    return json.dumps(["project-variable-v1", _project(project_dir), variable_id]).encode()


def seal_variable(value, project_dir, variable_id):
    try:
        return _encrypt(value, _variable_scope(project_dir, variable_id))
    except (OSError, ValueError):
        raise PasswordError("Не удалось защитить переменную. Проверьте доступ к папке профиля.") from None


def unseal_variable(token, project_dir, variable_id):
    try:
        return _decrypt(token, _variable_scope(project_dir, variable_id))
    except (OSError, ValueError, InvalidTag, TypeError):
        raise PasswordError("Значение переменной недоступно в этом профиле или проекте.") from None


def seal_api_key(value, project_dir, base_url):
    try:
        return _encrypt(value, _api_scope(project_dir, base_url))
    except (OSError, ValueError):
        raise PasswordError("Не удалось сохранить ключ API. Проверьте доступ к папке профиля.") from None


def unseal_api_key(token, project_dir, base_url):
    try:
        return _decrypt(token, _api_scope(project_dir, base_url))
    except (OSError, ValueError, InvalidTag, TypeError):
        raise PasswordError("Ключ API недоступен для этого проекта или адреса.") from None


def seal(value, project_dir, stand, form):
    try:
        return _encrypt(value, _scope(project_dir, stand, form))
    except (OSError, ValueError):
        raise PasswordError("Не удалось защитить пароль. Проверьте доступ к папке профиля и повторите запись.") from None


def unseal(token, project_dir, stand, form):
    try:
        return _decrypt(token, _scope(project_dir, stand, form))
    except (OSError, ValueError, InvalidTag):
        raise PasswordError("Пароль недоступен для этого проекта или адреса. Запишите вход заново.") from None
