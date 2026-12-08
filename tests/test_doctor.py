"""Tests for unpackr-doctor behavior."""

from types import SimpleNamespace

from unpackr.doctor import UnpackrDoctor


def test_check_python_version_rejects_313(monkeypatch, capsys):
    """Doctor should fail Python 3.13. 3.14 is the oldest supported release."""
    monkeypatch.setattr("unpackr.doctor.sys.version_info", SimpleNamespace(major=3, minor=13, micro=7))
    doc = UnpackrDoctor()

    doc.check_python_version()
    output = capsys.readouterr().out

    assert "need 3.14+" in output
    assert "Python version too old" in doc.issues


def test_check_python_version_accepts_314(monkeypatch, capsys):
    """Doctor should pass Python 3.14."""
    monkeypatch.setattr("unpackr.doctor.sys.version_info", SimpleNamespace(major=3, minor=14, micro=2))
    doc = UnpackrDoctor()

    doc.check_python_version()
    output = capsys.readouterr().out

    assert "Python 3.14.2" in output
    assert "Python version" in doc.passed


def test_check_python_version_accepts_315(monkeypatch, capsys):
    """Doctor should pass Python 3.15+ without version warning."""
    monkeypatch.setattr("unpackr.doctor.sys.version_info", SimpleNamespace(major=3, minor=15, micro=2))
    doc = UnpackrDoctor()

    doc.check_python_version()
    output = capsys.readouterr().out

    assert "Python 3.15.2" in output
    assert "Python version" in doc.passed
