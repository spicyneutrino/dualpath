import subprocess

from dualpath import pipeline


def test_git_state_survives_a_missing_git_binary(monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.delenv("DUALPATH_GIT_COMMIT", raising=False)
    monkeypatch.setattr(subprocess, "run", no_git)
    assert pipeline._git_state() == {"git_commit": "", "git_dirty": True}


def test_git_state_prefers_the_baked_commit(monkeypatch):
    monkeypatch.setenv("DUALPATH_GIT_COMMIT", "abc123")
    assert pipeline._git_state() == {"git_commit": "abc123", "git_dirty": False}
