import pytest

from unittest.mock import patch

from qa_app.ai_provider import Connection
from qa_app.capture_worker import edit_recorded_step
from qa_app.guided import (GuidedRecorder, parse_guided_case, constrain_table_row, expected_checks, propose,
                           Proposal, table_rows, wants_login_variables)
from qa_app.schema import Step, WaitSettings


def test_editing_link_keeps_destination_attached_and_deleting_it_preserves_row_boundary():
    click = Step(action="click", title="Соцсеть", locator={"by":"css","value":"#profile"})
    check = Step(action="link_destination", title="Адрес", value="https://example.org/",
                 locator=click.locator)
    label = Step(action="visible",title="Заголовок",locator={"by":"css","value":"h1"})
    steps = [click,check,label,label]
    guide = GuidedRecorder(None,None,"Проверить",None,steps,None,WaitSettings(),lambda:False)
    guide.row_start = 3
    edit = {"index":0,"locator":{"by":"test_id","value":"profile"}}
    guide.revise(edit_recorded_step(steps,edit),edit)
    assert steps[0].locator == steps[1].locator and steps[0].locator.by == "test_id"
    assert guide.row_start == 3
    delete = {"index":0,"delete":True}
    guide.revise(edit_recorded_step(steps,delete),delete)
    assert steps == [label,label] and guide.row_start == 1
    guide.revise(edit_recorded_step(steps,delete),delete)
    assert steps == [label] and guide.row_start == 0


def test_case_separates_passwords_from_model_instructions():
    case, passwords = parse_guided_case('Ввести пароль: abc123 и затем password="two words!"')
    assert case == "Ввести [[PASSWORD_1]] и затем [[PASSWORD_2]]"
    assert passwords == {"[[PASSWORD_1]]":"abc123", "[[PASSWORD_2]]":"two words!"}
    row, passwords = parse_guided_case('| 1 | Введи пароль «two words!» | Поле пароля заполнено |')
    assert "[[PASSWORD_1]]" in row and "two words!" not in row
    assert passwords["[[PASSWORD_1]]"] == "two words!"
    assert parse_guided_case("Введите Тула в поле Город") == ("Введите Тула в поле Город", {})


def test_markdown_login_block_preserves_password_without_formatting():
    case = ("**Тестовые данные:**\n\n- Логин: `standard_user`\n- Пароль: `secret_sauce`\n\n"
            "## Шаги\n\n1. Открой сайт [https://www.saucedemo.com/](https://www.saucedemo.com/).\n"
            "2. Авторизуйся с указанными учетными данными.")
    instructions, passwords = parse_guided_case(case)
    assert passwords == {"[[PASSWORD_1]]":"secret_sauce"}
    assert instructions == case.replace("Пароль: `secret_sauce`", "[[PASSWORD_1]]")


@pytest.mark.parametrize("case", ["API key: fixture", "password: «unfinished", "Пароль: `unfinished",
                                  'пароль: ""', "пароль: " + "x"*2049])
def test_unrecognized_or_oversized_credentials_are_rejected(case):
    with pytest.raises(ValueError):
        parse_guided_case(case)


@pytest.mark.parametrize("text", [
    "Пройти авторизацию по логину и паролю. Проверь кнопку Подготовить.",
    "Войди с логином и паролем", "Введи логин и пароль и нажми Войти",
    "Введи логин/пароль из переменных проекта", "Sign in with username and password.",
    "Авторизуйся", "Пройти авторизацию", "Войти", "Ввести логин, затем пароль для входа",
    "Ввести логин. Ввести пароль. Нажать Войти.", "Введи пароль из переменной проекта.",
])
def test_login_without_literal_credentials_requests_local_variables(text):
    instructions, passwords = parse_guided_case(text)
    assert not passwords and instructions == text
    assert wants_login_variables(instructions)
    assert not wants_login_variables(parse_guided_case('Авторизуйся. Пароль: «явный»')[0])
    assert not wants_login_variables("Заполни город и проверь результат")
    assert not wants_login_variables("Проверь кнопку Войти")


@pytest.mark.parametrize("text", [
    "Введи логин и пароль unsafe", "Введи логин и пароль. Ввести пароль unsafe",
    "Введи логин и пароль: «unfinished", "Авторизуйся по паролю s3cret",
])
def test_login_intent_does_not_expose_unrecognized_password(text):
    with pytest.raises(ValueError) as error:
        parse_guided_case(text)
    assert not any(word in str(error.value) for word in ["unsafe", "unfinished", "s3cret"])


def _login_context():
    return {"case":"Введи логин и пароль", "history":[], "use_login_variables":True,
            "elements":[{"id":0, "kind":"input:text", "credential":"login"},
                        {"id":1, "kind":"input:password", "credential":"password"},
                        {"id":2, "kind":"input:text", "label":"Город"}]}


@pytest.mark.parametrize("value", [None, "guessed", "[[PASSWORD_1]]"])
def test_proposal_discards_model_credentials_only_for_login_fields(value):
    answer = dict(action="fill", target=0, value=value, reason="")
    context = _login_context()
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", return_value=answer):
        assert propose(None, context).value is None
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(answer, target=2, value=None), context=context)
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(answer, value=None))
    context["elements"][0]["kind"] = "input:submit"
    with pytest.raises(ValueError):
        Proposal.model_validate(answer, context=context)


def test_missing_credentials_offer_single_unfilled_target_and_respect_restrictions():
    context = _login_context()
    blocked = dict(action="blocked", target=None, value=None, reason="Укажите данные")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", return_value=blocked):
        assert propose(None, dict(context, use_login_variables=False)).action == "blocked"
        assert propose(None, dict(context, allowed_targets=[1])).action == "blocked"
        assert propose(None, dict(context, allowed_actions=["visible"])).action == "blocked"
        ambiguous = context["elements"] + [dict(context["elements"][0], id=3)]
        assert propose(None, dict(context, elements=ambiguous)).action == "blocked"
        for index, kind in enumerate(("login", "password")):
            proposal = propose(None, context)
            assert (proposal.action, proposal.target, proposal.value) == ("fill", index, None)
            context["history"].append({"action":"fill", "credential":kind})
            with pytest.raises(ValueError):
                Proposal.model_validate(dict(action="fill", target=index, value=None, reason=""), context=context)
        assert propose(None, context).action == "blocked"


def test_proposal_cannot_inject_a_selector_or_script():
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(action="click", target=1, locator="#other", value=None, reason=""))
    with pytest.raises(ValueError):
        Proposal.model_validate(dict(action="evaluate", target=1, value="1+1", reason=""))


def test_distinct_explicit_expectations_need_recorded_assertions():
    assert expected_checks("Нажми Пуск. Проверь текст. Убедись, что индикатор виден.") == 2
    assert expected_checks("Ожидаемый результат:\nДолжно появиться окно.") == 1
    assert expected_checks("Нажми Пуск.") == 0


def test_pasted_table_pairs_actions_with_expected_results():
    cells = ["№", "Действие", "Ожидаемый результат", "1", "Проверить описание",
             "Отображается непустой текст", "2", "Нажать ссылку", "Открылась главная"]
    fragmented = "\n\n".join("|   |\n| - |\n\n" + cell for cell in cells)
    markdown = "| № | Действие | Ожидаемый результат |\n|---|---|---|\n| 1 | Проверить описание | Отображается непустой текст |\n| 2 | Нажать ссылку | Открылась главная |"
    spreadsheet = "\n".join("\t".join(cells[i:i+3]) for i in range(0, len(cells), 3))
    for case in (fragmented, markdown, spreadsheet, "```text\n"+markdown+"\n```"):
        assert table_rows(case) == [(cells[4], cells[5]), (cells[7], cells[8])]
        assert expected_checks(case) == 2
    assert table_rows(fragmented + "\nЕщё одно условие") == []
    assert Proposal(action="nonempty_text", target=1, value=None, reason="").value is None
    with pytest.raises(ValueError):
        Proposal(action="nonempty_text", target=1, value="sample", reason="")


def test_invalid_keypress_is_replanned_before_becoming_a_proposal():
    invalid = dict(action="press", target=1, value=None, reason="")
    valid = dict(invalid, action="click")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", side_effect=[invalid, valid]) as chat:
        assert propose(None, {"case":"Нажми кнопку", "history":[], "elements":[{"id":1,"kind":"button"}]}).action == "click"
        assert chat.call_count == 2


def test_named_navigation_requires_both_caption_and_region():
    context = {"history":[], "elements":[
        {"id":0,"kind":"link","label":"Search","region":"sidebar"},
        {"id":1,"kind":"link","label":"About Us","region":"header"},
        {"id":2,"kind":"link","label":"About Us","region":"sidebar"}]}
    constrain_table_row(context, 'Нажать на ссылку "О нас" в левом меню', 'Открылась страница "О нас"')
    assert context["allowed_targets"] == [2]
    assert context["allowed_actions"] == ["click"]


def test_functional_link_check_can_still_propose_clicks():
    context = {"history":[], "elements":[]}
    constrain_table_row(context, "Проверить работу ссылок на социальные сети", "Отображаются страницы соцсетей")
    assert "allowed_actions" not in context


@pytest.mark.parametrize("action,value", [("has_text","Описан"),("done",None),("check",None)])
def test_table_replans_wrong_assertion_before_showing_it(action, value):
    element = {"id":1, "kind":"p", "label":"Описан", "truncated":True}
    context = {"case":"Непустой текст", "elements":[element], "previous_rows":[],
               "requires_nonempty_text":True, "history":[]}
    wrong = dict(action=action, target=None if action=="done" else 1, value=value, reason="")
    correct = dict(action="nonempty_text", target=1, value=None, reason="")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", side_effect=[wrong, correct]) as chat:
        assert propose(None, context).action == "nonempty_text"
        assert chat.call_count == 2


def test_explicit_expected_heading_is_not_translated_to_match_page():
    context = {"case":"Проверить заголовок", "expected_text":"О нас", "history":[],
               "elements":[{"id":1,"kind":"h1","label":"About Us"}]}
    guessed = dict(action="has_text", target=1, value="About Us", reason="")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", side_effect=[guessed, dict(guessed,value="О нас")]):
        assert propose(None, context).value == "О нас"


@pytest.mark.parametrize("label,formatted",[("(3)","(0)"),("My Cart (3)","My Cart (0)")])
def test_counter_uses_expected_digits_even_when_the_displayed_count_is_wrong(label, formatted):
    context = {"case":"Количество товаров равно нулю", "history":[],
               "elements":[{"id":1,"kind":"span","label":label}]}
    expected = dict(action="has_text", target=1, value="0", reason="")
    with patch("qa_app.guided.ProjectConnections.get", return_value=Connection("fixture", "http://localhost/v1")), \
         patch("qa_app.guided.complete", return_value=expected):
        assert propose(None, context).value == formatted
