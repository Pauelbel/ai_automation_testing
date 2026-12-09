import pytest

from unittest.mock import patch

from qa_app.ai_provider import Connection
from qa_app.guided import case_for_model, expected_checks, propose, Proposal


def test_case_rejects_credentials_before_contacting_provider():
    with pytest.raises(ValueError):
        case_for_model("Ввести пароль: abc123 и нажать Войти")
    assert case_for_model("Введите Тула в поле Город").endswith("Город")


def test_proposal_cannot_inject_a_selector_or_script():
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(action="click", target=1, locator="#other", value=None, reason=""))
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(action="evaluate", target=1, value="1+1", reason=""))


def test_distinct_explicit_expectations_need_recorded_assertions():
    assert expected_checks("Нажми Пуск. Проверь текст. Убедись, что индикатор виден.") == 2
    assert expected_checks("Ожидаемый результат:\nДолжно появиться окно.") == 1
    assert expected_checks("Нажми Пуск.") == 0


def test_invalid_keypress_is_replanned_before_becoming_a_proposal():
    invalid = dict(action="press", target=1, value=None, reason="")
    valid = dict(invalid, action="click")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", side_effect=[invalid, valid]) as chat:
        assert propose(None, {"case":"Нажми кнопку", "history":[], "elements":[]}).action == "click"
        assert chat.call_count == 2
