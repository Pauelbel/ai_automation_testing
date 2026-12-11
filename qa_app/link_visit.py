"""Observe a single user-approved link click without operating the destination."""
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit, urlunsplit
from weakref import WeakSet

from playwright.sync_api import Error as BrowserError


class LinkVisitError(RuntimeError):
    pass


_expired_popups = WeakSet()


def has_other_pages(source, known=()):
    return any(page != source and page not in known and page not in _expired_popups for page in source.context.pages)


def display_url(url):
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")) + (
                " (параметры скрыты)" if parts.query or parts.fragment else "")
    except ValueError:
        pass
    return "адрес недоступен"


@dataclass
class LinkResult:
    actual: str = ""
    status: int | None = None
    error: str = ""
    tabs: int = 0

    def check(self, expected_url):
        details = []
        if self.actual != expected_url:
            details.append(f"Ожидался адрес {expected_url}. Открыт: {display_url(self.actual)}.")
        if self.error or self.status is None or self.status >= 400:
            if self.actual == expected_url:
                details.append("Адрес назначения совпал.")
            if self.status is not None:
                details.append(f"Страница вернула HTTP {self.status}.")
            details.append(self.error or ("Страница недоступна." if self.status else "Ответ страницы не получен."))
        if details:
            raise LinkVisitError(" ".join(details))


class LinkVisit:
    """Attach before the click, including before the first response for a new tab."""
    def __init__(self, page, timeout_ms):
        self.page = page
        self.source = page.url
        self.initial_pages = set(page.context.pages)
        self.timeout_ms = timeout_ms
        self.popups = []
        self.responses = []
        self.failures = []
        self.requests = []
        self.listeners = [(page, "popup", self._popup),
                          (page.context, "request", self._request),
                          (page.context, "response", self._response),
                          (page.context, "requestfailed", self._failure)]
        for emitter, event, callback in self.listeners:
            emitter.on(event, callback)

    def _response(self, response):
        if response.request.is_navigation_request():
            self.responses.append(response)

    def _popup(self, popup):
        if popup not in _expired_popups:
            self.popups.append(popup)

    def _request(self, request):
        if request.is_navigation_request():
            self.requests.append(request)

    def _pending_popups(self):
        pending = []
        for request in self.requests:
            try:
                owner = request.frame.page
            except BrowserError:
                owner = None
            if owner not in self.initial_pages and owner not in self.popups and owner not in _expired_popups:
                pending.append(request)
        return pending

    def _discard_late_popup(self, pending):
        # Chromium can emit the opener's popup event only after response headers arrive.
        # A request started by this click can outlive its timeout. Match the physical
        # frame of that request, never the URL or the next popup indiscriminately.
        source = self.page
        def discard(popup):
            matched = []
            for request in pending:
                try:
                    matches = request.frame == popup.main_frame
                except BrowserError:
                    continue
                if matches:
                    matched.append(request)
            if matched:
                _expired_popups.add(popup)
                pending[:] = [request for request in pending if request not in matched]
                if not pending:
                    source.remove_listener("popup", discard)
                if not popup.is_closed():
                    popup.close()
        if pending:
            source.on("popup", discard)

    def _failure(self, request):
        if request.is_navigation_request():
            self.failures.append(request)

    def close(self):
        for emitter, event, callback in self.listeners:
            emitter.remove_listener(event, callback)
        self.listeners.clear()

    def _result(self, target):
        actual = target.url
        if actual in {"", "about:blank"}:
            return None
        for response in reversed(self.responses):
            if response.url.split("#", 1)[0] != actual.split("#", 1)[0]:
                continue
            try:
                if response.frame == target.main_frame:
                    return LinkResult(actual, response.status)
            except BrowserError:
                continue
        for request in self.failures:
            try:
                if request.frame == target.main_frame:
                    return LinkResult(actual, error="Сетевая ошибка при открытии страницы.")
            except BrowserError:
                continue
        return None

    def finish(self):
        page = self.page
        result = LinkResult()
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            while monotonic() < deadline:
                if self.popups and page.url != self.source:
                    result.error = "Изменились и исходная страница, и новая вкладка. Назначение неоднозначно."
                    break
                targets = list(self.popups) or ([page] if page.url != self.source else [])
                if targets:
                    if any(target.is_closed() for target in targets):
                        result.error = "Вкладка назначения закрылась до проверки."
                        break
                    observations = [self._result(target) for target in targets]
                    result.actual = targets[0].url
                    if all(observations) and not self._pending_popups():
                        result = observations[0]
                        if any(observation != result for observation in observations[1:]):
                            result.error = "Вкладки дали разные результаты: " + ", ".join(
                                f"{display_url(item.actual)} (HTTP {item.status or '—'})" for item in observations)
                        result.tabs = len(self.popups)
                        break
                page.wait_for_timeout(50)
            else:
                result.error = "Истекло время ожидания ответа страницы назначения."
                if not self.popups and not self._pending_popups() and not page.is_closed() and page.url == self.source:
                    page.evaluate("window.stop()")
        except BrowserError:
            result.error = "Браузер прервал переход по ссылке."
        finally:
            self._discard_late_popup(self._pending_popups())
            self.close()
            try:
                for popup in self.popups:
                    if not popup.is_closed():
                        popup.close()
                if page.url != self.source:
                    page.go_back(wait_until="domcontentloaded", timeout=self.timeout_ms)
                if page.url != self.source:
                    raise LinkVisitError("Не удалось вернуться на исходную страницу стенда.")
                page.bring_to_front()
            except (BrowserError, LinkVisitError):
                result.error = "Не удалось вернуться на исходную страницу стенда."
        return result
