"""Keep a confirmed click and its popup bound to physical Playwright pages."""
from time import monotonic

from playwright.sync_api import Error as BrowserError

from .link_visit import has_other_pages
from .page_activity import PageActivity
from .schema import origin


class TabNavigation:
    def __init__(self, page, stand=None, *, known=(), on_active_page=None):
        self.stand = origin(stand or page.url)
        self.known = {page, *known}
        self.on_active_page = on_active_page
        self.parents = []
        self.popups = []
        self.source = None
        self.activity = None
        self.navigations = set()

    def watch_click(self, page):
        self.stop_watching()
        self.source = page
        page.on("popup", self._opened)
        page.context.on("request", self._navigation)
        page.context.on("requestfailed", self._failed)

    def _opened(self, page):
        self.popups.append(page)

    def _navigation(self, request):
        if request.is_navigation_request():
            self.navigations.add(request)

    def _failed(self, request):
        self.navigations.discard(request)

    def opening(self):
        # Chromium may not deliver the popup until its first response headers arrive.
        for request in self.navigations.copy():
            try:
                frame = request.frame
            except BrowserError:
                return True
            if frame.page not in self.known and frame.page not in self.popups and frame == frame.page.main_frame:
                return True
            self.navigations.discard(request)
        return False

    def stop_watching(self):
        if self.activity:
            self.activity.close()
            self.activity = None
        if self.source is not None:
            self.source.remove_listener("popup", self._opened)
            self.source.context.remove_listener("request", self._navigation)
            self.source.context.remove_listener("requestfailed", self._failed)
        self.source = None
        self.popups = []
        self.navigations.clear()

    def check(self, page):
        if page.is_closed():
            raise ValueError("Вкладка стенда закрыта.")
        if origin(page.url) != self.stand:
            raise ValueError("Открыта страница другого стенда.")
        if len(self.popups) > 1:
            raise ValueError("Один клик открыл несколько вкладок. Назначение неоднозначно.")
        if has_other_pages(page, self.known.union(self.popups)):
            raise ValueError("Открылась другая вкладка без подтверждённого перехода.")

    def click(self, page, locator, timeout_ms=30000, click_timeout_ms=None, cancelled=None):
        """Replay a click followed by a recorded switch, awaiting its own popup event."""
        self.check(page)
        self.watch_click(page)
        self.activity = PageActivity(page.context)
        try:
            locator.click(timeout=click_timeout_ms or timeout_ms)
            deadline = monotonic() + timeout_ms / 1000
            while not self.popups:
                self.check(page)
                if cancelled and cancelled():
                    raise ValueError("Ожидание остановлено пользователем.")
                if monotonic() >= deadline:
                    raise ValueError("После клика новая вкладка не открылась за время ожидания.")
                page.wait_for_timeout(75)
        except Exception:
            self.stop_watching()
            raise

    def enter(self, page, timeout_ms=30000, cancelled=None):
        try:
            self.check(page)
            if self.source != page or len(self.popups) != 1:
                raise ValueError("Нет новой вкладки от подтверждённого клика.")
            child = self.popups[0]
            deadline = monotonic() + timeout_ms / 1000
            while child.url in {"", "about:blank"}:
                if cancelled and cancelled():
                    raise ValueError("Ожидание остановлено пользователем.")
                if child.is_closed() or monotonic() >= deadline:
                    raise ValueError("В новой вкладке не открылось содержимое стенда.")
                page.wait_for_timeout(75)
            self.check(child)
            child.bring_to_front()
            if self.on_active_page:
                self.on_active_page(child)
            if self.activity:
                self.activity.wait(child, timeout_ms, check=self.check, cancelled=cancelled)
            self.known.add(child)
            self.parents.append(page)
        finally:
            self.stop_watching()
        return child

    def back(self, page, timeout_ms=30000, *, wait=True, cancelled=None):
        self.check(page)
        if not self.parents:
            raise ValueError("Нет исходной вкладки для возврата.")
        parent = self.parents[-1]
        self.check(parent)
        parent.bring_to_front()
        if self.on_active_page:
            self.on_active_page(parent)
        self.parents.pop()
        self.stop_watching()
        if wait:
            activity = PageActivity(parent.context)
            try:
                activity.wait(parent, timeout_ms, check=self.check, cancelled=cancelled)
            finally:
                activity.close()
        return parent
