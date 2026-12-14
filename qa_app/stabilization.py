"""Inspect the page just before an editor step. Never run the target or save a change."""
from playwright.sync_api import Error as BrowserError, sync_playwright
from pydantic import ValidationError

from .browsers import launch_browser
from .execution import case_browser, locate, select_page, sequence, wait_for_target
from .locator_options import (ELEMENT_INFO, PARENT_ANCHOR, candidates, match_state,
                              search_nodes, stability, stable_id)
from .page_activity import DocumentResponses
from .schema import Locator


# Prefer the row/card heading to the target's own text (e.g. a price under test).
ROW_ANCHOR = r"""node => {
  const rows = ['article','li','tr','[role="row"]','[role="listitem"]','[role="article"]',
                '.card','[data-test$="-item"]','[data-testid$="-item"]'];
  const titles = 'h1,h2,h3,h4,h5,h6,[role=heading],[role=rowheader],th[scope=row],'+
                 '[data-test$="-name"],[data-testid$="-name"],[data-test$="-title"]';
  for(let parent=node.parentElement;parent && parent!==document.body;parent=parent.parentElement){
    const selector = rows.find(s => parent.matches(s));
    if(!selector)continue;
    const heading = parent.querySelector(titles);
    if(!heading || heading.contains(node) || node.contains(heading) || !heading.getClientRects().length ||
       heading.isContentEditable || heading.querySelector('input,textarea,select,[contenteditable]'))continue;
    const text = heading.innerText?.replace(/\s+/g,' ').trim();
    if(text && text.length<=120)return {selector,text};
  }
}"""


def _choices(node, original, multiple, recovering):
    info = node.evaluate(ELEMENT_INFO)
    info["parentAnchor"] = node.evaluate(PARENT_ANCHOR)
    if multiple:
        if row := node.evaluate(ROW_ANCHOR):
            scope = Locator(by="css", value=row["selector"], within=original.within,
                            has=Locator(by="text", value=row["text"]))
            yield original.model_copy(update={"within": scope}), "По заголовку строки или карточки."
        if info["parentAnchor"]:
            key, value = info["parentAnchor"]
            if key == "id" and stable_id(value):
                scope = Locator(by="css", value="#" + value, within=original.within)
                yield original.model_copy(update={"within": scope}), "По идентификатору раздела."
    for locator, reason in sorted(candidates(info, original, recovering=recovering),
                                  key=lambda pair: stability(pair[0])):
        if locator == original:
            continue
        if original.within and locator.within and locator.within != original.within:
            continue
        # A selector change must never discard an existing scope or filter.
        yield locator.model_copy(update={"within": original.within or locator.within,
                                         "has": original.has, "has_text": original.has_text}), reason


def _options(page, step, hint, timeout, cancelled):
    original = step.locator
    target = locate(page, original)
    wait_for_target(target, timeout, cancelled, replay=True)
    count = target.count()
    if count == 1:
        nodes = [target.element_handle(timeout=800)]
        if not nodes[0].is_visible():
            raise ValueError("Элемент найден, но скрыт. Проверьте состояние страницы и предыдущие шаги.")
    else:
        explicit = bool(hint and hint != step.title)
        _, nodes, rank = search_nodes(page, original, hint or step.title, target if count else None,
                                      prefer_hint=explicit)
        if not count and not rank and not explicit and original.by != "css":
            _, nodes, rank = search_nodes(page, original, step.title, prefer_hint=True)
        if not count and not rank:
            nodes = []

    options = []
    for index, node in enumerate(nodes):
        seen = set()
        for selector, reason in _choices(node, original, count > 1, count != 1):
            if step.action in ("has_text", "nonempty_text") and selector.by == "text":
                continue
            key = selector.model_dump_json(exclude_none=True)
            if key in seen:
                continue
            seen.add(key)
            try:
                # Validate the final depth after combining scopes, then compare DOM identities.
                locator = Locator.model_validate_json(key)
                state = match_state(page, locator, nodes)
                if state["index"] != index or not node.is_visible():
                    continue
            except (BrowserError, ValidationError):
                continue
            options.append({"locator": locator.model_dump(exclude_none=True), "matches": 1, "reason": reason})
            if len(nodes) > 1 or len(options) == 5:
                break
    return {"originalMatches": count, "options": options}


def _inspect(page, prefix, before, project_dir, waits, replay, candidate, cancelled):
    visited = {page}
    documents = DocumentResponses(page.context, page)

    def activate(new_page):
        nonlocal page
        page = new_page
        visited.add(page)

    for i, case in enumerate([*before, prefix]):
        if cancelled():
            raise ValueError("Подбор остановлен.")
        setup = i < len(before)
        initialize = i == 0 or (not setup and page.url == "about:blank")
        failure = sequence(page, case, [], initialize=initialize, project_dir=project_dir, waits=waits,
                           precondition=setup or case.role == "precondition",
                           on_active_page=activate, known_pages=visited, cancelled=cancelled, documents=documents)
        if failure:
            failed, message = failure
            stage = f"Предусловие «{case.name}»" if setup else "Тест"
            position = next((n for n, step in enumerate(case.steps, 1) if step is failed), None)
            where = f"шаг {position}" if position else "открытие стенда"
            raise ValueError(f"{stage}, {where}. {message} Подбор остановлен.")
        documents.check(page)

    step = replay.scenario.steps[replay.step_index]
    if candidate is not None:
        target = locate(page, candidate)
        wait_for_target(target, waits.locator_timeout_s, cancelled, replay=True)
        count = target.count()
        result = {"matches": count, "visible": count == 1 and target.is_visible(),
                  "originalMatches": locate(page, step.locator).count()}
    else:
        result = _options(page, step, replay.description.strip(), waits.locator_timeout_s, cancelled)
    documents.check(page)
    return result


def inspect_step(store, channel, replay, candidate, *, cancelled):
    if cancelled():
        raise ValueError("Подбор остановлен.")
    prefix, before = store.locator_setup(replay.scenario, replay.step_index)
    waits = store.browser_settings(channel)
    engine, _ = case_browser(prefix, waits.browser, False, waits)
    display = prefix.recording_display
    with sync_playwright() as pw:
        with launch_browser(pw, engine, headless=True, timeout_s=waits.launch_timeout_s,
                            window=display.window if display else None) as browser:
            context, page = select_page(browser, waits=waits, display=display)
            with context:
                return _inspect(page, prefix, before, store.path.parent, waits, replay, candidate, cancelled)
