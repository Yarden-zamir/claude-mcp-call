import pytest

from claude_mcp_call import system


@pytest.mark.parametrize("word", ["atuin", "claude.ai Example Docs", "a'b", "$(rm -rf ~)", ""])
def test_a_quoted_word_is_one_word(word: str) -> None:
    if system.WINDOWS and "'" in word:
        assert system.quote(word) == "'a''b'"  # PowerShell doubles the quote, which `split_words` does not read
    else:
        assert system.split_words(system.quote(word)) == [word]


def test_a_windows_command_keeps_its_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system, "WINDOWS", True)
    assert system.split_words(r'"C:\Program Files\claude.exe" --flag C:\x') == [r"C:\Program Files\claude.exe", "--flag", r"C:\x"]
    assert system.quote(r"C:\Users\me") == r"C:\Users\me" and system.quote("C:\\my profile") == "'C:\\my profile'"
