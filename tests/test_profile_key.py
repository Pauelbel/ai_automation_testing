import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from qa_app.passwords import seal, unseal


def test_recorders_share_one_complete_profile_key(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("QA_KEY_DIR", str(profile))
    if os.name == "nt":
        def link_denied(*args):
            raise PermissionError("Hard links unavailable")

        monkeypatch.setattr(os, "link", link_denied)

    url = "https://example.test"
    ready = Barrier(4)

    def record(index):
        ready.wait(timeout=10)
        return seal(str(index), tmp_path, url, url)

    with ThreadPoolExecutor(max_workers=4) as executor:
        tokens = list(executor.map(record, range(4)))

    assert list(profile.iterdir()) == [profile / "recording.key"]
    assert [unseal(token, tmp_path, url, url) for token in tokens] == ["0", "1", "2", "3"]
