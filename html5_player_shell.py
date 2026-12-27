"""Qt WebEngine host for SAM's HTML5 video player.

The browser's own media pipeline handles demuxing, decoding, A/V sync and
video presentation. SAM's UI remains HTML/CSS/JavaScript inside the same page;
no sibling QOpenGLWidget or libmpv renderer is created in this mode.
"""
from __future__ import annotations

import sys
from typing import Any

from PySide6.QtCore import QCoreApplication, QObject, Qt, QUrl
from PySide6.QtGui import QColor
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget


def _configure_page(page: QWebEnginePage) -> None:
    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
    # SAM opens player windows from dashboard JavaScript through createWindow().
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, True)
    # Archive pages are opened after the user's click has completed several
    # local HTTP requests. Let the app autoplay in that same workflow.
    settings.setAttribute(
        QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False
    )
    page.setBackgroundColor(QColor(0, 0, 0, 255))


class BrowserPage(QWebEnginePage):
    def __init__(
        self,
        profile: Any,
        create_window: Any,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(profile, parent)
        self._create_window = create_window

    def createWindow(
        self, window_type: QWebEnginePage.WebWindowType
    ) -> QWebEnginePage:  # noqa: N802 - Qt virtual
        del window_type
        return self._create_window()


class DashboardWindow(QMainWindow):
    def __init__(
        self,
        app: QApplication,
        url: str,
        new_window_factory: Any,
    ) -> None:
        super().__init__()
        self._app = app
        self.setWindowTitle("Stream Archive Manager")
        self.resize(1500, 900)

        self.web = QWebEngineView(self)
        self.setCentralWidget(self.web)
        page = BrowserPage(
            self.web.page().profile(), new_window_factory, self.web
        )
        _configure_page(page)
        self.web.setPage(page)
        self.web.load(QUrl(url))

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt virtual
        self._app.quit()
        super().closeEvent(event)


class HTML5PlayerWindow(QMainWindow):
    def __init__(
        self,
        app: QApplication,
        url: str,
        new_window_factory: Any,
    ) -> None:
        super().__init__()
        self.app = app
        self._was_maximized = False
        self.setWindowTitle("Stream Archive Manager Player")
        self.resize(1500, 900)

        central = QWidget(self)
        central.setContentsMargins(0, 0, 0, 0)
        central.setStyleSheet("background: #000;")
        self.setCentralWidget(central)

        self.web = QWebEngineView(central)
        self.web.setGeometry(central.rect())
        page = BrowserPage(
            self.web.page().profile(), new_window_factory, self.web
        )
        _configure_page(page)
        page.fullScreenRequested.connect(self._handle_fullscreen_request)
        page.windowCloseRequested.connect(self.close)
        self.web.setPage(page)
        self.page = page

        self.show()
        self.web.load(QUrl(url))

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt virtual
        super().resizeEvent(event)
        if self.centralWidget() is not None:
            self.web.setGeometry(self.centralWidget().rect())

    def _handle_fullscreen_request(self, request: Any) -> None:
        request.accept()
        if request.toggleOn():
            if not self.isFullScreen():
                self._was_maximized = self.isMaximized()
            self.showFullScreen()
        elif self.isFullScreen():
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()


def run_html5_shell(url: str) -> int:
    if QApplication.instance() is not None:
        raise RuntimeError(
            "run_html5_shell() must configure Qt before QApplication is created."
        )

    # Required by Qt WebEngine for its shared graphics contexts. We deliberately
    # do not force an OpenGL backend: Chromium owns the HTML5 video pipeline.
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

    app = QApplication(sys.argv[:1])
    app.setApplicationName("Stream Archive Manager")
    app.setQuitOnLastWindowClosed(True)

    player_windows: list[HTML5PlayerWindow] = []

    def create_player_window() -> QWebEnginePage:
        window = HTML5PlayerWindow(
            app, "about:blank", create_player_window
        )
        player_windows.append(window)
        return window.page

    dashboard = DashboardWindow(app, url, create_player_window)
    dashboard.show()

    result = app.exec()
    for window in list(player_windows):
        try:
            window.close()
        except Exception:
            pass
    return int(result)
