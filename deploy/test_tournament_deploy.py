import hashlib
import io

import pytest
import tournament_deploy as m


def test_receive():
    payload = b"print(1)"
    body = b"a" * 40 + b" " + hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload
    assert m.receive(io.BytesIO(body)) == ("a" * 40, payload)
    for bad in (body[:-1], body + b"!", b"../../server.py\n", b"", body + b"a" * m.LIMIT):
        with pytest.raises(ValueError):
            m.receive(io.BytesIO(bad))


@pytest.mark.parametrize("bad", [False, True])
def test_install(tmp_path, monkeypatch, bad):
    app = tmp_path / "app.py"
    app.write_bytes(b"old")
    monkeypatch.setattr(m, "APP", app)
    monkeypatch.setattr(m, "BACKUPS", tmp_path)
    monkeypatch.setattr(m, "service_pid", lambda: 123)

    def backup(cmd, **kwargs):
        assert cmd[:5] == ["/usr/bin/nsenter", "-t", "123", "-m", "--"]
        assert cmd[5:8] == ["/usr/sbin/runuser", "-u", "vk-cup-test"]
        kwargs["stdout"].write(b"backup")

    monkeypatch.setattr(m.subprocess, "run", backup)

    def check():
        if bad and app.read_bytes() != b"old":
            raise RuntimeError

    monkeypatch.setattr(m, "restart", check)
    if bad:
        with pytest.raises(RuntimeError):
            m.deploy("a" * 40, b"new")
        assert app.read_bytes() == b"old" and not (tmp_path / "current").exists()
    else:
        m.deploy("a" * 40, b"new")
        assert app.read_bytes() == b"new" and (tmp_path / "current").read_text().strip() == "a" * 40
    assert next(tmp_path.glob("*/server.py")).read_bytes() == b"old"
