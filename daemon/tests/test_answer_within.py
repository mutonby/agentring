import pytest

from agentring.voice.quick import _answer_within_s


def test_default_is_20_s(monkeypatch):
    monkeypatch.delenv("AGENTRING_ANSWER_WITHIN_S", raising=False)
    monkeypatch.setattr("agentring.voice.quick.secret", lambda name: None)
    assert _answer_within_s() == 20.0


def test_setting_overrides(monkeypatch):
    monkeypatch.setattr("agentring.voice.quick.secret", lambda name: " 8.5 ")
    assert _answer_within_s() == 8.5


@pytest.mark.parametrize("raw", ["soon", "0", "-3", "500"])
def test_bad_values_are_refused(monkeypatch, raw):
    monkeypatch.setattr("agentring.voice.quick.secret", lambda name: raw)
    with pytest.raises(ValueError, match="AGENTRING_ANSWER_WITHIN_S"):
        _answer_within_s()
