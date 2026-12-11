"""Observe main-frame work around a click without waiting for unrelated tabs."""
from time import monotonic

from playwright.sync_api import Error as BrowserError


QUIET_SECONDS = 0.3
BUSY = """() => document.readyState === 'loading' || !document.body ||
    [...document.querySelectorAll('[aria-busy=true],[role=progressbar]:not([aria-valuenow]),progress:not([value])')]
        .some(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible')"""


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
