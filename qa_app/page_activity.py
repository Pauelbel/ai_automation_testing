"""Observe main-frame work around a click without waiting for unrelated tabs."""
from time import monotonic
from urllib.parse import urldefrag

from playwright.sync_api import Error as BrowserError, expect

from .schema import origin


QUIET_SECONDS = 0.3
BUSY = """() => document.readyState === 'loading' || !document.body ||
    [...document.querySelectorAll('[aria-busy=true],[role=progressbar]:not([aria-valuenow]),progress:not([value])')]
        .some(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible')"""


class StandHttpError(ValueError):
    def __init__(self, status, message=None):
        self.http_status = status
        super().__init__(message or f"Стенд вернул HTTP {status}.")


def open_page(page, url, timeout_ms):
    """Check the final document, not redirects, images or background requests."""
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    if response is not None and response.status >= 400:
        raise StandHttpError(response.status)


def wait_for_single(locator, timeout_ms, *, cancelled=None, required=True):
    """Spend part of the step budget waiting for a unique target. Never retry an action."""
    deadline = monotonic() + timeout_ms / 1000
    while (count := locator.count()) != 1:
        if cancelled and cancelled():
            raise ValueError("Ожидание остановлено пользователем.")
        remaining = (deadline - monotonic()) * 1000
        if remaining <= 0:
            if not required:
                return 0
            problem = f"Локатор нашёл несколько элементов. Совпадений: {count}." if count else "Элемент не найден."
            raise ValueError(f"Время ожидания шага истекло ({timeout_ms / 1000:g} с). {problem} "
                             "Проверьте локатор и раздел «Настройки → Браузеры → Ожидания».")
        try:
            expect(locator).to_have_count(1, timeout=max(1, min(remaining, 400) if cancelled else remaining))
        except AssertionError:
            # Recheck the count at the deadline and between cancellation checks.
            continue
    return max(1, int((deadline - monotonic()) * 1000))


class DocumentResponses:
    """Track the loaded main document through redirects, retries and tab switches."""
    def __init__(self, context, initial_page):
        self.pending = {}
        self.loaded = {}
        self.watch(initial_page)
        context.on("page", self.watch)
        context.on("request", self.requested)
        context.on("response", self.received)

    def watch(self, page):
        page.on("domcontentloaded", lambda: self.ready(page))

    def requested(self, request):
        if request.is_navigation_request():
            try:
                page = request.frame.page
                if request.frame == page.main_frame:
                    self.pending[page] = (request, None)
            except BrowserError:
                pass  # A popup's first request may precede its page event.

    def received(self, response):
        if response.request.is_navigation_request():
            try:
                page = response.frame.page
                if response.frame == page.main_frame:
                    self.pending[page] = (response.request, response.status)
            except BrowserError:
                pass

    def ready(self, page):
        request, status = self.pending.get(page, (None, None))
        if request is not None and urldefrag(request.url).url == urldefrag(page.url).url:
            self.loaded[page] = status
            self.pending.pop(page, None)

    def check(self, page, *, require_loaded=False):
        status = self.loaded.get(page)
        pending = self.pending.get(page)
        if pending and pending[1] is not None and pending[1] >= 400:
            # The error document can become visible before its DOMContentLoaded event.
            raise StandHttpError(pending[1])
        if status is not None and status >= 400:
            raise StandHttpError(status)
        if require_loaded and (page in self.pending or status is None):
            raise ValueError("Загрузка страницы ещё не подтверждена.")


def open_guided_page(page, url, timeout_ms=30000, *, cancelled=None, on_wait=None):
    """Wait for a temporary 503 document to navigate itself to the application."""
    deadline = monotonic() + timeout_ms / 1000
    status = loaded = None

    def response(received):
        nonlocal status
        if received.request.is_navigation_request() and received.frame == page.main_frame:
            status = received.status

    def ready():
        nonlocal loaded
        loaded = status

    page.on("response", response)
    page.on("domcontentloaded", ready)
    try:
        initial = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if loaded is None and initial:
            loaded = initial.status
        if loaded == 503 and on_wait:
            on_wait()
        while loaded == 503:
            if cancelled and cancelled():
                raise ValueError("Ожидание остановлено пользователем.")
            if origin(page.url) != origin(url):
                raise ValueError("Открыта страница другого стенда.")
            if monotonic() >= deadline:
                raise StandHttpError(503, "Стенд вернул HTTP 503. За время ожидания рабочая страница не открылась.")
            page.wait_for_timeout(100)
        if origin(page.url) != origin(url):
            raise ValueError("Открыта страница другого стенда.")
        if loaded is not None and loaded >= 400:
            raise StandHttpError(loaded, f"При открытии стенда сервер вернул HTTP {loaded}.")
    finally:
        page.remove_listener("domcontentloaded", ready)
        page.remove_listener("response", response)


class PageActivity:
    def __init__(self, context):
        self.context = context
        self.pending = set()
        self.listeners = (("request", self.started), ("requestfinished", self.finished), ("requestfailed", self.finished))
        for event, handler in self.listeners:
            context.on(event, handler)

    def close(self):
        for event, handler in self.listeners:
            self.context.remove_listener(event, handler)
        self.pending.clear()

    def started(self, request):
        if request.resource_type in {"document", "xhr", "fetch"}:
            self.pending.add(request)

    def finished(self, request):
        self.pending.discard(request)

    def busy(self, page):
        for request in self.pending.copy():
            try:
                if request.frame == page.main_frame:
                    return True
            except BrowserError:
                continue  # Popup navigation may not have a frame until the response arrives.
        return page.evaluate(BUSY)

    def wait(self, page, timeout_ms, *, check=None, cancelled=None):
        deadline = monotonic() + timeout_ms / 1000
        quiet_since = monotonic()
        watch = None
        try:
            while monotonic() < deadline:
                if cancelled and cancelled():
                    raise ValueError("Ожидание остановлено пользователем.")
                if check:
                    check(page)
                try:
                    if watch is None:
                        # The handle belongs to this document. Keep sampled text inside the browser.
                        watch = page.evaluate_handle("""() => {
                            let previous;
                            return () => {
                                const view = location.href + '\\n' + (document.body?.innerText ?? '');
                                const changed = previous !== view;
                                previous = view;
                                return changed;
                            };
                        }""")
                    if self.busy(page) or watch.evaluate("changed => changed()"):
                        quiet_since = monotonic()
                    elif monotonic() - quiet_since >= QUIET_SECONDS:
                        return
                except BrowserError as exc:
                    if page.is_closed() or "context was destroyed" not in str(exc).lower():
                        raise
                    if watch:
                        watch.dispose()
                    watch = None
                    quiet_since = monotonic()
                page.wait_for_timeout(75)
            raise ValueError("Содержимое страницы не стало готовым за время ожидания.")
        finally:
            if watch:
                watch.dispose()


def click_and_wait_for_content(page, locator, timeout_ms=30000, *, click_timeout_ms=None, cancelled=None):
    activity = PageActivity(page.context)
    try:
        locator.click(timeout=click_timeout_ms or timeout_ms)
        activity.wait(page, timeout_ms, cancelled=cancelled)
    finally:
        activity.close()
