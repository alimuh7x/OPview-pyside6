"""Qt WebEngine download helpers."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWebEngineCore import QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QFileDialog, QWidget

from app.debug import debug_print
from utils.image_export_paths import image_export_path, remember_image_export_path


PNG_FILTER = "PNG (*.png);;All Files (*)"

# All plot views share the default WebEngine profile. Chromium never shares a
# renderer process between profiles, so a profile per view meant one renderer
# (~70 MB) per plot; the test suite reached ~1,200 of them. Downloads are routed
# back to the view's own handler through the page that requested them.
_download_handlers: dict[int, object] = {}
_dispatch_profile = None


def _page_key(page) -> int:
    try:
        import shiboken6

        return int(shiboken6.getCppPointer(page)[0])
    except Exception:
        return id(page)


def _dispatch_download(download) -> None:
    handler = _download_handlers.get(_page_key(download.page()))
    debug_print(f"webengine_downloads dispatch handler_found={handler is not None}")
    if handler is not None:
        handler(download)


def _register_download_handler(page, handler) -> None:
    global _dispatch_profile
    profile = QWebEngineProfile.defaultProfile()
    if _dispatch_profile is not profile:
        profile.downloadRequested.connect(_dispatch_download)
        _dispatch_profile = profile
        debug_print("webengine_downloads shared downloadRequested dispatcher connected")
    key = _page_key(page)
    _download_handlers[key] = handler
    try:
        page.destroyed.connect(lambda *_args, key=key: _download_handlers.pop(key, None))
    except Exception:
        pass


def _suggested_png_name(suggested_name: str, fallback_name: str) -> str:
    debug_print("webengine_downloads._suggested_png_name called")
    debug_print(f"webengine_downloads suggested_name={suggested_name}")
    debug_print(f"webengine_downloads fallback_name={fallback_name}")
    raw_name = (suggested_name or fallback_name or "plot.png").strip()
    path = Path(raw_name)
    if not path.suffix:
        path = path.with_suffix(".png")
    debug_print(f"webengine_downloads resolved suggested path={path}")
    return str(path)


def _normalise_png_save_path(selected_path: str, suggested_name: str) -> str:
    debug_print("webengine_downloads._normalise_png_save_path called")
    debug_print(f"webengine_downloads selected_path={selected_path}")
    debug_print(f"webengine_downloads suggested_name={suggested_name}")
    if not selected_path:
        debug_print("webengine_downloads selected path empty")
        return ""
    path = Path(selected_path)
    if not path.suffix:
        suggested_suffix = Path(suggested_name).suffix or ".png"
        path = path.with_suffix(suggested_suffix)
        debug_print(f"webengine_downloads appended suffix path={path}")
    debug_print(f"webengine_downloads normalised path={path}")
    return str(path)


def _apply_download_path(download, selected_path: str) -> None:
    debug_print("webengine_downloads._apply_download_path called")
    path = Path(selected_path)
    debug_print(f"webengine_downloads download directory={path.parent}")
    debug_print(f"webengine_downloads download filename={path.name}")
    download.setDownloadDirectory(str(path.parent))
    download.setDownloadFileName(path.name)
    download.accept()
    debug_print("webengine_downloads download accepted")


def install_save_dialog_download_handler(
    web_view: QWebEngineView,
    parent: QWidget,
    *,
    fallback_name: str,
    dialog_title: str = "Save Plotly PNG",
) -> None:
    """Ask before saving downloads from this view (shared default profile)."""
    debug_print("webengine_downloads.install_save_dialog_download_handler called")
    debug_print(f"webengine_downloads fallback_name={fallback_name}")
    page = web_view.page()

    def _on_download_requested(download) -> None:
        debug_print("webengine_downloads download requested")
        suggested_name = download.suggestedFileName() or download.downloadFileName()
        debug_print(f"webengine_downloads raw suggested name={suggested_name}")
        default_path = image_export_path(_suggested_png_name(suggested_name, fallback_name))
        debug_print(f"webengine_downloads dialog default path={default_path}")
        selected_path, _ = QFileDialog.getSaveFileName(
            parent,
            dialog_title,
            default_path,
            PNG_FILTER,
        )
        debug_print(f"webengine_downloads dialog selected path={selected_path}")
        final_path = _normalise_png_save_path(selected_path, default_path)
        if not final_path:
            debug_print("webengine_downloads download cancelled by user")
            download.cancel()
            return
        def _remember_completed_download() -> None:
            debug_print(f"webengine_downloads download state={download.state()}")
            if download.state() == download.DownloadState.DownloadCompleted:
                remember_image_export_path(final_path)
                debug_print("webengine_downloads remembered completed image export folder")

        download.stateChanged.connect(_remember_completed_download)
        debug_print("webengine_downloads connected export folder update on completion")
        _apply_download_path(download, final_path)

    _register_download_handler(page, _on_download_requested)
    debug_print("webengine_downloads download handler registered for page")
    web_view._opview_download_page = page
    web_view._opview_download_handler = _on_download_requested
    debug_print("webengine_downloads handler references stored")
