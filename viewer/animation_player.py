"""Fast animation player using Matplotlib imshow."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.patches import Patch
from PySide6.QtCore import QObject, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from app.debug import debug_print
from app.theme import themed, themed_icon
from app.readable_dialogs import readable_information, readable_question, readable_warning
from app.resources import ASSETS_DIR, HEATMAP_LOGO_PATH
from utils.label_formatting import label_to_matplotlib
from viewer.colorscale import palette_to_cmap
from viewer.plot_style import PlotStyle

_TRANSPORT_ICON_SIZE = QSize(28, 28)
_EXPORT_DPI = 150
_COLORBAR_TICK_FONT_SIZE = 16
_COLORBAR_LABEL_FONT_SIZE = 20
_PHASE_OVERLAY_ZORDER = 4
_INTERFACE_OVERLAY_ZORDER = 5  # interfaces stay visible above the phase regions, as in Single View
_SCREEN_DPI = 100  # logical on-screen dpi used to convert widget pixels to inches
_DEFAULT_EXPORT_SIZE_INCHES = (7.2, 6.0)
_DEFAULT_EXPORT_LOGO_RECT = (0.02, 0.04, 0.10, 0.18)
_DEFAULT_EXPORT_PLOT_RECT = (0.12, 0.06, 0.66, 0.88)


_EXPORT_LOGO_MAX_PX = 300  # the logo is drawn ~100 px wide; the source PNG is 4000 px


def _load_export_logo():
    """Load the logo pre-shrunk so Agg does not resample 4000x4000 pixels on every frame."""
    from PIL import Image

    with Image.open(str(HEATMAP_LOGO_PATH)) as img:
        img = img.convert("RGBA")
        img.thumbnail((_EXPORT_LOGO_MAX_PX, _EXPORT_LOGO_MAX_PX), Image.Resampling.LANCZOS)
        return np.asarray(img, dtype=np.float32) / 255.0


def _replaces_scalar(plot_type, overlays):
    """True when phase overlays stand in for the scalar image (threshold mode, not on-top layers)."""
    return plot_type == "threshold" and any(not o.get("on_top") for o in overlays or [])


class _Mp4ExportCancelled(Exception):
    """Raised inside the export thread when the user cancels."""


class _Mp4Exporter(QObject):
    """Runs AnimationPlayer._write_mp4 off the UI thread and reports progress."""

    progress = Signal(int, int)
    finished = Signal(str, str)  # (error_kind, message); both empty on success

    def __init__(self, player, path, frame_indices, layout):
        super().__init__()
        self._player = player
        self._path = path
        self._frame_indices = list(frame_indices)
        self._layout = layout
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _check_cancelled(self):
        if self._cancelled:
            raise _Mp4ExportCancelled()

    def run(self):
        debug_print("Mp4Exporter.run called")
        try:
            self._player._write_mp4(
                self._path,
                self._frame_indices,
                layout=self._layout,
                on_progress=lambda done, total: self.progress.emit(done, total),
                check_cancelled=self._check_cancelled,
            )
        except _Mp4ExportCancelled:
            self.finished.emit("cancelled", "")
        except FileNotFoundError:
            self.finished.emit("missing_encoder", "")
        except Exception as exc:  # reported to the user in the UI thread
            self.finished.emit("error", str(exc))
        else:
            self.finished.emit("", "")


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

class _FrameFetcher(QObject):
    frame_ready = Signal(int, object)
    frame_error = Signal(int, str)
    finished    = Signal()
    progress    = Signal(int)

    def __init__(
        self,
        file_paths,
        scalar_def,
        axis,
        slice_index,
        resolution,
        interfaces_overlay=False,
        phase_fraction_specs=None,
        plot_type="heatmap",
    ):
        super().__init__()
        self._file_paths  = file_paths
        self._scalar_def  = scalar_def
        self._axis        = axis
        self._slice_index = slice_index
        self._resolution  = resolution
        self._interfaces_overlay = interfaces_overlay
        self._phase_fraction_specs = phase_fraction_specs or []
        self._plot_type = plot_type
        debug_print(f"FrameFetcher plot_type={self._plot_type}")
        debug_print(f"FrameFetcher phase spec count={len(self._phase_fraction_specs)}")
        self._abort       = False

    def abort(self):
        self._abort = True

    def run(self):
        import pyvista as pv
        total     = len(self._file_paths)
        if total == 0:
            self.progress.emit(100)
            self.finished.emit()
            return

        scale     = self._scalar_def.get("scale", 1.0) or 1.0
        array_key = self._scalar_def["array"]
        component = self._scalar_def.get("component")
        debug_print(f"FrameFetcher scalar array={array_key}")
        debug_print(f"FrameFetcher scalar component={component}")
        for i, path in enumerate(self._file_paths):
            if self._abort:
                break
            try:
                debug_print(f"FrameFetcher loading frame index={i}")
                debug_print(f"FrameFetcher loading path={path}")
                mesh = pv.read(path)
                z = self._fast_load(mesh, array_key, component, scale)
                overlay = self._load_overlay(path, pv) if self._interfaces_overlay else None
                phase_overlays = self._load_phase_fraction_overlays(mesh, path, pv)
                debug_print(f"FrameFetcher phase overlays loaded={len(phase_overlays)}")
                self.frame_ready.emit(
                    i,
                    {
                        "z": z,
                        "overlay": overlay,
                        "phase_fraction_overlays": phase_overlays,
                    },
                )
            except Exception as exc:
                message = str(exc) or exc.__class__.__name__
                self.frame_error.emit(i, message)
            self.progress.emit(int((i + 1) / total * 100))
        self.finished.emit()

    def _load_overlay(self, file_path, pv):
        phase_file = self._phase_overlay_file(file_path)
        if phase_file is None:
            return None
        try:
            overlay = self._fast_load(pv.read(str(phase_file)), "Interfaces", None, 1.0)
        except Exception:
            return None
        return np.asarray(overlay)

    def _load_phase_fraction_overlays(self, mesh, file_path=None, pv=None):
        debug_print("FrameFetcher._load_phase_fraction_overlays called")
        if not self._phase_fraction_specs:
            debug_print("FrameFetcher phase overlays skipped no specs")
            return []
        phase_mesh = None  # PhaseField file for on-top layers, read lazily once per frame
        overlays = []
        for spec in self._phase_fraction_specs:
            on_top = bool(spec.get("on_top"))
            if not on_top and self._plot_type != "threshold":
                debug_print("FrameFetcher phase overlay skipped non-threshold")
                continue
            source = mesh
            if on_top:
                if phase_mesh is None:
                    phase_mesh = self._read_phase_mesh(file_path, mesh, pv)
                source = phase_mesh
                if source is None:
                    continue
            debug_print(f"FrameFetcher loading phase array={spec.get('array')}")
            debug_print(f"FrameFetcher loading phase label={spec.get('label')}")
            try:
                z = self._fast_load(
                    source,
                    spec["array"],
                    spec.get("component"),
                    spec.get("scale", 1.0) or 1.0,
                )
            except Exception:
                debug_print("FrameFetcher phase overlay load failed")
                continue
            debug_print(f"FrameFetcher phase overlay range={spec.get('range')}")
            debug_print(f"FrameFetcher phase overlay color={spec.get('color')}")
            overlays.append(
                {
                    "label": spec.get("label", spec["array"]),
                    "z": np.asarray(z, dtype=np.float32),
                    "range": tuple(spec.get("range", (0.0, 1.0))),
                    "color": spec.get("color", "#d62728"),
                    "on_top": on_top,
                }
            )
        return overlays

    def _read_phase_mesh(self, file_path, mesh, pv):
        """Mesh of the matching phase output, including OpenPhase files."""
        phase_file = self._phase_overlay_file(file_path)
        if phase_file is None:
            return None
        if Path(phase_file) == Path(file_path):
            return mesh
        try:
            return pv.read(str(phase_file))
        except Exception as exc:
            debug_print(f"FrameFetcher phase mesh read failed: {exc}")
            return None

    @staticmethod
    def _phase_overlay_file(file_path):
        debug_print("FrameFetcher._phase_overlay_file called")
        if not file_path:
            debug_print("FrameFetcher no file_path for phase overlay")
            return None
        path = Path(file_path)
        file_name = path.name
        debug_print(f"FrameFetcher overlay source filename={file_name}")
        if file_name.startswith("PhaseField_"):
            debug_print("FrameFetcher source is already PhaseField")
            return path
        suffix = file_name.split("_")[-1]
        debug_print(f"FrameFetcher overlay suffix={suffix}")
        phase_candidate = path.with_name(f"PhaseField_{suffix}")
        debug_print(f"FrameFetcher overlay PhaseField candidate={phase_candidate}")
        if phase_candidate.exists():
            debug_print("FrameFetcher overlay using PhaseField candidate")
            return phase_candidate
        debug_print("FrameFetcher overlay PhaseField candidate missing")
        if file_name.startswith("PhaseFieldDistorted_"):
            debug_print("FrameFetcher source is PhaseFieldDistorted fallback")
            return path
        distorted_candidate = path.with_name(f"PhaseFieldDistorted_{suffix}")
        debug_print(f"FrameFetcher overlay PhaseFieldDistorted candidate={distorted_candidate}")
        if distorted_candidate.exists():
            debug_print("FrameFetcher overlay using PhaseFieldDistorted fallback")
            return distorted_candidate
        debug_print("FrameFetcher overlay PhaseFieldDistorted fallback missing")
        openphase_candidate = path.with_name(f"OpenPhase_{suffix}")
        debug_print(f"FrameFetcher overlay OpenPhase candidate={openphase_candidate}")
        if openphase_candidate.exists():
            debug_print("FrameFetcher overlay using OpenPhase fallback")
            return openphase_candidate
        debug_print("FrameFetcher overlay OpenPhase fallback missing")
        return None

    def _fast_load(self, mesh, array_key, component, scale):
        raw = mesh[array_key]
        if raw.ndim == 2:
            raw = raw[:, component] if component is not None else np.linalg.norm(raw, axis=1)
        dims = getattr(mesh, "dimensions", None)
        if dims is not None:
            active = [d for d in dims if d > 1]
            if len(active) == 2:
                return (raw.reshape(active[1], active[0]) * scale).astype(np.float32)
        from utils.vtk_reader import VTKReader
        reader = VTKReader.__new__(VTKReader)
        reader.mesh = mesh
        reader.scalar_name = array_key
        reader.dimensions  = dims or (1, 1, 1)
        reader.is_3d       = False
        reader._interpolation_cache = {}
        _, _, z_grid, _ = reader.get_interpolated_slice(
            axis=self._axis, index=self._slice_index,
            scalar_name=array_key, component=component,
            resolution=self._resolution,
        )
        return (z_grid * scale).astype(np.float32)


# ---------------------------------------------------------------------------
# Backend A: Matplotlib imshow (CPU Agg)
# ---------------------------------------------------------------------------

class _MatplotlibCanvas(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._fig    = Figure(figsize=(5, 5), tight_layout=True)
        self._ax     = self._fig.add_subplot(111)
        self._ax.set_axis_off()
        self._im     = None
        self._cbar   = None
        self._overlay = None
        self._phase_overlays = []
        self._legend = None
        self._canvas = FigureCanvasQTAgg(self._fig)
        self._canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._canvas)

    def show_frame(
        self,
        z,
        cmap,
        vmin,
        vmax,
        *,
        title="",
        colorbar_label="",
        overlay=None,
        phase_fraction_overlays=None,
        plot_type="heatmap",
    ):
        phase_fraction_overlays = phase_fraction_overlays or []
        show_phase_overlays = _replaces_scalar(plot_type, phase_fraction_overlays)
        debug_print("MatplotlibAnimationCanvas.show_frame called")
        debug_print(f"MatplotlibAnimationCanvas plot_type={plot_type}")
        debug_print(f"MatplotlibAnimationCanvas phase overlay count={len(phase_fraction_overlays)}")
        debug_print(f"MatplotlibAnimationCanvas show phase overlays={show_phase_overlays}")
        display_z = np.asarray(z, dtype=float)
        if plot_type == "threshold":
            debug_print(f"MatplotlibAnimationCanvas scalar threshold range={vmin}..{vmax}")
            threshold_mask = (display_z >= vmin) & (display_z <= vmax)
            debug_print(f"MatplotlibAnimationCanvas scalar threshold visible count={int(np.count_nonzero(threshold_mask))}")
            display_z = np.where(threshold_mask, display_z, np.nan)
        if self._im is None:
            self._im   = self._ax.imshow(display_z, origin="lower", aspect="equal",
                                          cmap=cmap, vmin=vmin, vmax=vmax,
                                          interpolation="bilinear")
            if not show_phase_overlays:
                self._cbar = self._fig.colorbar(self._im, ax=self._ax,
                                                 fraction=0.046, pad=0.04,
                                                 shrink=0.78)
                self._cbar.ax.tick_params(labelsize=_COLORBAR_TICK_FONT_SIZE)
        else:
            self._im.set_data(display_z)
        if show_phase_overlays:
            debug_print("MatplotlibAnimationCanvas hiding scalar image for phase overlays")
            self._im.set_alpha(0.0)
            self._remove_colorbar()
        else:
            debug_print("MatplotlibAnimationCanvas showing scalar image/colorbar")
            self._im.set_alpha(1.0)
            if self._cbar is None:
                self._cbar = self._fig.colorbar(self._im, ax=self._ax,
                                                 fraction=0.046, pad=0.04,
                                                 shrink=0.78)
                self._cbar.ax.tick_params(labelsize=_COLORBAR_TICK_FONT_SIZE)
        self._clear_overlay()
        self._clear_phase_overlays()
        if overlay is not None:
            overlay_values = np.asarray(overlay, dtype=float)
            self._overlay = self._ax.contourf(
                overlay_values,
                levels=[1.5, 3.5],
                colors=[PlotStyle.INTERFACE_OVERLAY_COLOR],
                alpha=PlotStyle.INTERFACE_OVERLAY_ALPHA,
                origin="lower",
                antialiased=True,
                zorder=_INTERFACE_OVERLAY_ZORDER,
            )
        if phase_fraction_overlays:
            legend_handles = []
            for phase_overlay in phase_fraction_overlays:
                label = str(phase_overlay.get("label", "PhaseFraction"))
                color = phase_overlay.get("color", "#d62728")
                lo, hi = phase_overlay.get("range", (0.0, 1.0))
                values = np.asarray(phase_overlay.get("z"), dtype=float)
                mask = (values >= lo) & (values <= hi)
                visible_count = int(np.count_nonzero(mask))
                debug_print(f"MatplotlibAnimationCanvas phase label={label}")
                debug_print(f"MatplotlibAnimationCanvas phase range={lo}..{hi}")
                debug_print(f"MatplotlibAnimationCanvas phase color={color}")
                debug_print(f"MatplotlibAnimationCanvas phase visible count={visible_count}")
                masked = np.where(mask, 1.0, np.nan)
                artist = self._ax.contourf(
                    masked,
                    levels=[0.5, 1.5],
                    colors=[color],
                    alpha=1.0,
                    origin="lower",
                    antialiased=True,
                    zorder=_PHASE_OVERLAY_ZORDER,
                )
                self._phase_overlays.append(artist)
                legend_handles.append(Patch(facecolor=color, edgecolor=color, label=label_to_matplotlib(label)))
            if legend_handles and show_phase_overlays:
                self._fig.subplots_adjust(right=0.76)
                self._legend = self._ax.legend(
                    handles=legend_handles,
                    loc="upper left",
                    bbox_to_anchor=(1.02, 1.0),
                    fontsize=10,
                    framealpha=0.86,
                )
            elif legend_handles:
                self._legend = self._ax.legend(
                    handles=legend_handles,
                    loc="upper right",
                    fontsize=9,
                    framealpha=0.86,
                )
        elif self._legend is None:
            self._fig.subplots_adjust(right=0.92)
        if title:
            self._ax.set_title(label_to_matplotlib(title), fontsize=9, pad=4)
        if self._cbar is not None:
            self._cbar.set_label(label_to_matplotlib(colorbar_label or ""), fontsize=_COLORBAR_LABEL_FONT_SIZE)
        self._canvas.draw_idle()

    def _remove_colorbar(self):
        if self._cbar is None:
            return
        self._cbar.remove()
        self._cbar = None

    def _clear_overlay(self):
        if self._overlay is None:
            return
        try:
            self._overlay.remove()
        except AttributeError:
            for collection in getattr(self._overlay, "collections", []):
                collection.remove()
        self._overlay = None

    def _clear_phase_overlays(self):
        for artist in self._phase_overlays:
            try:
                artist.remove()
            except AttributeError:
                for collection in getattr(artist, "collections", []):
                    collection.remove()
        self._phase_overlays = []
        if self._legend is not None:
            self._legend.remove()
            self._legend = None

    def reset(self):
        self._ax.clear()
        self._ax.set_axis_off()
        self._im = self._cbar = self._overlay = None
        self._phase_overlays = []
        self._legend = None
        self._canvas.draw_idle()


# ---------------------------------------------------------------------------
# Main dialog
# ---------------------------------------------------------------------------

class AnimationPlayer(QDialog):
    """Popup window that plays VTK timesteps fast."""

    def __init__(self, file_paths, scalar_def, axis, slice_index,
                 palette, vmin, vmax, resolution=320, colorbar_label="",
                 interfaces_overlay=False, parent=None, plot_type="heatmap",
                 phase_fraction_specs=None, rotation_degrees=0):
        super().__init__(parent)
        self.setObjectName("animationPlayer")
        self.setWindowTitle("Animation Player")
        self.resize(580, 650)
        self.setModal(False)

        self._file_paths  = file_paths
        self._scalar_def  = scalar_def
        self._axis        = axis
        self._slice_index = slice_index
        self._vmin        = vmin
        self._vmax        = vmax
        self._resolution  = resolution
        self._colorbar_label = colorbar_label
        self._interfaces_overlay = interfaces_overlay
        self._plot_type = plot_type
        self._phase_fraction_specs = phase_fraction_specs or []
        self._rotation_degrees = int(rotation_degrees) % 360
        debug_print(f"AnimationPlayer plot_type={self._plot_type}")
        debug_print(f"AnimationPlayer phase spec count={len(self._phase_fraction_specs)}")
        debug_print(f"AnimationPlayer rotation degrees={self._rotation_degrees}")
        self._cmap        = palette_to_cmap(palette)

        self._frames: list[np.ndarray | None] = [None] * len(file_paths)
        self._overlays: list[np.ndarray | None] = [None] * len(file_paths)
        self._phase_fraction_overlays: list[list[dict]] = [[] for _ in file_paths]
        self._frame_errors: dict[int, str] = {}
        self._current       = 0
        self._playing       = False
        self._fps           = 10
        self._load_finished = False
        self._exporting      = False
        self._closed        = False
        self._fetcher       = None
        self._thread        = None
        self._export_thread = None
        self._export_worker = None
        self._export_progress = None
        self._export_path   = None

        self._build_ui()
        self._start_fetch()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _apply_dialog_styles(self):
        self.setStyleSheet(themed("""
QDialog#animationPlayer {
    background: #ffffff;
    color: #102a52;
}
QDialog#animationPlayer QLabel {
    color: #102a52;
    background: transparent;
}
QDialog#animationPlayer QLabel#mutedInfo {
    color: #506176;
}
QWidget#animationCanvasRow {
    background: #ffffff;
}
QDialog#animationPlayer QComboBox {
    min-height: 28px;
    background: #ffffff;
    color: #102a52;
    border: 1px solid #d2dbea;
    border-radius: 6px;
    padding: 2px 24px 2px 8px;
}
QDialog#animationPlayer QComboBox:hover,
QDialog#animationPlayer QComboBox:focus {
    border-color: #5a7fb0;
}
QDialog#animationPlayer QComboBox:disabled {
    background: #252526;
    color: #8f9bab;
    border-color: #333333;
}
QDialog#animationPlayer QComboBox::drop-down {
    border: none;
    width: 24px;
    background: transparent;
}
QDialog#animationPlayer QComboBox QAbstractItemView {
    background: #252526;
    color: #ffffff;
    border: 1px solid #3e3e42;
    selection-background-color: #3c3c3c;
    selection-color: #ffffff;
}
QDialog#animationPlayer QPushButton {
    background: #ffffff;
    color: #102a52;
    border: 1px solid #d2dbea;
    border-radius: 6px;
    font-size: 17px;
    font-weight: 700;
    padding: 0px;
}
QDialog#animationPlayer QPushButton:hover {
    background: #eef4ff;
    border-color: #5a7fb0;
}
QDialog#animationPlayer QPushButton:pressed,
QDialog#animationPlayer QPushButton:checked {
    background: #0d2b55;
    border-color: #245a9c;
}
QDialog#animationPlayer QPushButton:disabled {
    background: #252526;
    color: #6f7a88;
    border-color: #333333;
}
QDialog#animationPlayer QSlider::groove:horizontal {
    height: 6px;
    background: #4a4d52;
    border-radius: 3px;
}
QDialog#animationPlayer QSlider::sub-page:horizontal {
    background: #4f8dcc;
    border-radius: 3px;
}
QDialog#animationPlayer QSlider::handle:horizontal {
    width: 18px;
    height: 18px;
    margin: -6px 0;
    border-radius: 9px;
    background: #ffffff;
    border: 2px solid #4f8dcc;
}
QDialog#animationPlayer QSlider:disabled::groove:horizontal {
    background: #333333;
}
QDialog#animationPlayer QSlider:disabled::handle:horizontal {
    background: #5a5a5a;
    border-color: #6f6f6f;
}
QDialog#animationPlayer QProgressBar {
    background: #eef2f7;
    color: #102a52;
    border: 1px solid #d2dbea;
    border-radius: 3px;
    text-align: center;
}
QDialog#animationPlayer QProgressBar::chunk {
    background: #4f8dcc;
    border-radius: 3px;
}
"""))

    def _build_ui(self):
        self._apply_dialog_styles()
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # Progress bar
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setFormat("Loading %p% …")
        self._progress_bar.setFixedHeight(18)
        root.addWidget(self._progress_bar)

        self._status_label = QLabel("Preparing animation frames...")
        self._status_label.setObjectName("mutedInfo")
        self._status_label.setWordWrap(True)
        root.addWidget(self._status_label)

        self._canvas_row_widget = QWidget()
        self._canvas_row_widget.setObjectName("animationCanvasRow")
        self._canvas_row_widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        canvas_row = QHBoxLayout(self._canvas_row_widget)
        canvas_row.setContentsMargins(0, 0, 0, 0)
        canvas_row.setSpacing(2)
        self._logo_label = QLabel()
        self._logo_label.setObjectName("animationLogo")
        self._logo_label.setPixmap(
            QPixmap(str(HEATMAP_LOGO_PATH)).scaled(
                72,
                72,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        self._logo_label.setAlignment(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter)
        self._logo_label.setFixedWidth(76)
        canvas_row.addWidget(self._logo_label, 0, Qt.AlignmentFlag.AlignBottom)
        self._mpl_canvas = _MatplotlibCanvas()
        canvas_row.addWidget(self._mpl_canvas, 1)
        root.addWidget(self._canvas_row_widget, 1)

        # Controls
        ctrl = QHBoxLayout()
        ctrl.setSpacing(4)

        def _btn(icon_name, w=38):
            b = QPushButton()
            b.setFixedSize(w, 34)
            b.setIcon(themed_icon(ASSETS_DIR / icon_name))
            b.setIconSize(_TRANSPORT_ICON_SIZE)
            return b

        self._first_btn = _btn("rewind.png")
        self._prev_btn  = _btn("previous.png")
        self._stop_btn  = _btn("stop-button.png")
        self._play_btn  = _btn("play.png", 42)
        self._next_btn  = _btn("fast-forward.png", 42)
        self._last_btn  = _btn("next.png")
        for b in (self._first_btn, self._prev_btn, self._stop_btn,
                  self._play_btn, self._next_btn, self._last_btn):
            ctrl.addWidget(b)
        ctrl.addSpacing(8)

        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, max(0, len(self._file_paths) - 1))
        ctrl.addWidget(self._slider, 1)
        ctrl.addSpacing(8)

        self._frame_label = QLabel("– / –")
        self._frame_label.setMinimumWidth(64)
        ctrl.addWidget(self._frame_label)
        ctrl.addSpacing(4)

        self._fps_combo = QComboBox()
        for lbl, fps in [("1 fps", 1), ("2 fps", 2), ("5 fps", 5), ("10 fps", 10), ("15 fps", 15),
                          ("20 fps", 20), ("30 fps", 30)]:
            self._fps_combo.addItem(lbl, fps)
        self._fps_combo.setCurrentIndex(3)
        ctrl.addWidget(self._fps_combo)

        self._export_btn = QPushButton(themed_icon(ASSETS_DIR / "download.png"), "MP4")
        self._export_btn.setFixedHeight(34)
        self._export_btn.setIconSize(QSize(18, 18))
        self._export_btn.setToolTip("Export loaded animation as MP4")
        ctrl.addWidget(self._export_btn)

        root.addLayout(ctrl)

        # Timer
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._advance)

        # Connections
        self._first_btn.clicked.connect(lambda: self._jump(0))
        self._prev_btn.clicked.connect(lambda: self._jump(self._current - 1))
        self._stop_btn.clicked.connect(self._stop)
        self._play_btn.clicked.connect(self._toggle_play)
        self._next_btn.clicked.connect(lambda: self._jump(self._current + 1))
        self._last_btn.clicked.connect(lambda: self._jump(len(self._file_paths) - 1))
        self._slider.valueChanged.connect(self._jump)
        self._fps_combo.currentIndexChanged.connect(self._on_fps_changed)
        self._export_btn.clicked.connect(self._export_mp4)

        self._set_transport_enabled(False)
        self._export_btn.setEnabled(False)

    def _active_canvas(self):
        return self._mpl_canvas

    def _set_play_icon(self, icon_name):
        self._play_btn.setIcon(themed_icon(ASSETS_DIR / icon_name))
        self._play_btn.setIconSize(_TRANSPORT_ICON_SIZE)

    # ------------------------------------------------------------------
    # Fetching
    # ------------------------------------------------------------------

    def _start_fetch(self):
        if not self._file_paths:
            self._load_finished = True
            self._progress_bar.hide()
            self._frame_label.setText("0 / 0")
            self._set_transport_enabled(False)
            self._set_status("No frames available.")
            return

        self._fetcher = _FrameFetcher(
            self._file_paths, self._scalar_def,
            self._axis, self._slice_index, self._resolution,
            interfaces_overlay=self._interfaces_overlay,
            phase_fraction_specs=self._phase_fraction_specs,
            plot_type=self._plot_type,
        )
        self._thread = QThread(self)
        self._fetcher.moveToThread(self._thread)
        self._thread.started.connect(self._fetcher.run)
        self._fetcher.frame_ready.connect(self._on_frame_ready)
        self._fetcher.frame_error.connect(self._on_frame_error)
        self._fetcher.progress.connect(self._progress_bar.setValue)
        self._fetcher.finished.connect(self._on_fetch_done)
        self._fetcher.finished.connect(self._thread.quit)
        self._thread.start()

    def _on_frame_ready(self, index, payload):
        if self._closed or not (0 <= index < len(self._frames)):
            return
        phase_fraction_overlays = []
        if isinstance(payload, dict):
            z = payload.get("z")
            overlay = payload.get("overlay")
            phase_fraction_overlays = payload.get("phase_fraction_overlays") or []
        elif isinstance(payload, tuple) and len(payload) == 2:
            z, overlay = payload
        else:
            z, overlay = payload, None
        debug_print(f"AnimationPlayer frame rotation degrees={self._rotation_degrees}")
        z = self._rotate_frame_array(z)
        overlay = self._rotate_frame_array(overlay)
        phase_fraction_overlays = self._rotate_phase_fraction_overlays(phase_fraction_overlays)
        self._ensure_frame_slots()
        self._frames[index] = z
        self._overlays[index] = overlay
        self._phase_fraction_overlays[index] = phase_fraction_overlays
        self._frame_errors.pop(index, None)
        self._update_loading_status(index)
        if z is not None and not self._has_valid_frame_before(index):
            self._set_transport_enabled(True)
            self._show(index)

    def _rotate_frame_array(self, values):
        debug_print("AnimationPlayer._rotate_frame_array called")
        if values is None:
            debug_print("AnimationPlayer rotation skipped empty frame")
            return None
        turns = self._rotation_degrees // 90
        debug_print(f"AnimationPlayer rotation turns={turns}")
        if turns == 0:
            debug_print("AnimationPlayer rotation skipped zero turns")
            return values
        rotated = np.rot90(np.asarray(values), k=-turns)
        debug_print(f"AnimationPlayer rotated frame shape={rotated.shape}")
        return rotated

    def _rotate_phase_fraction_overlays(self, overlays):
        debug_print("AnimationPlayer._rotate_phase_fraction_overlays called")
        rotated_overlays = []
        debug_print(f"AnimationPlayer phase overlay rotate count={len(overlays)}")
        for overlay in overlays:
            rotated = dict(overlay)
            debug_print(f"AnimationPlayer rotating phase overlay label={rotated.get('label')}")
            rotated["z"] = self._rotate_frame_array(rotated.get("z"))
            rotated_overlays.append(rotated)
        return rotated_overlays

    def _ensure_frame_slots(self):
        debug_print("AnimationPlayer._ensure_frame_slots called")
        target_count = len(self._frames)
        debug_print(f"AnimationPlayer frame slot target count={target_count}")
        while len(self._overlays) < target_count:
            self._overlays.append(None)
            debug_print("AnimationPlayer appended overlay slot")
        while len(self._phase_fraction_overlays) < target_count:
            self._phase_fraction_overlays.append([])
            debug_print("AnimationPlayer appended phase overlay slot")

    def _on_frame_error(self, index, message):
        if self._closed or not (0 <= index < len(self._frames)):
            return
        self._frames[index] = None
        self._frame_errors[index] = message
        self._update_loading_status(index)

    def _on_fetch_done(self):
        if self._closed:
            return
        self._load_finished = True
        self._progress_bar.hide()
        valid_index = self._first_valid_index(self._frames)
        if valid_index is None:
            self._pause()
            self._set_transport_enabled(False)
            self._export_btn.setEnabled(False)
            self._frame_label.setText(f"0 / {len(self._file_paths)}")
            self._set_status(self._summary_status("No valid frames."))
            return

        self._set_transport_enabled(True)
        self._export_btn.setEnabled(True)
        if self._frames[self._current] is None:
            self._show(valid_index)
        else:
            self._show(self._current)
        self._start_play()

    # ------------------------------------------------------------------
    # Playback
    # ------------------------------------------------------------------

    def _set_transport_enabled(self, enabled):
        for w in (self._first_btn, self._prev_btn, self._stop_btn,
                  self._play_btn, self._next_btn, self._last_btn,
                  self._slider):
            w.setEnabled(enabled)
        if hasattr(self, "_export_btn"):
            self._export_btn.setEnabled(enabled and self._load_finished and self._first_valid_index(self._frames) is not None)

    def _toggle_play(self):
        self._pause() if self._playing else self._start_play()

    def _start_play(self):
        if self._first_valid_index(self._frames) is None:
            self._pause()
            self._set_transport_enabled(False)
            self._set_status(self._summary_status("No valid frames."))
            return
        self._playing = True
        self._set_play_icon("pause.png")
        self._timer.start(1000 // self._fps)

    def _pause(self):
        self._playing = False
        self._timer.stop()
        self._set_play_icon("play.png")

    def _stop(self):
        self._pause()
        self._jump(0)

    def _advance(self):
        nxt = self._next_valid_index(self._frames, self._current + 1)
        if nxt is None:
            self._pause()
            self._set_transport_enabled(False)
            self._set_status(self._summary_status("No valid frames."))
            return
        self._show(nxt)

    def _jump(self, index):
        if not self._file_paths:
            self._pause()
            self._frame_label.setText("0 / 0")
            self._set_status("No frames available.")
            return
        index = max(0, min(index, len(self._file_paths) - 1))
        direction = 1 if index >= self._current else -1
        valid_index = self._nearest_valid_index(self._frames, index, direction)
        if valid_index is None:
            self._pause()
            self._set_status(self._summary_status("No valid frames."))
            return
        self._show(valid_index)

    def _show(self, index):
        if not (0 <= index < len(self._frames)):
            return
        z = self._frames[index]
        if z is None:
            self._set_status(self._summary_status("Frame is not available."))
            return
        self._current = index
        n = len(self._file_paths)
        self._frame_label.setText(f"{index + 1} / {n}")
        self._slider.blockSignals(True)
        self._slider.setValue(index)
        self._slider.blockSignals(False)
        from pathlib import Path
        self._active_canvas().show_frame(
            z, self._cmap, self._vmin, self._vmax,
            title=Path(self._file_paths[index]).name,
            colorbar_label=self._colorbar_label,
            overlay=self._overlays[index],
            phase_fraction_overlays=self._phase_fraction_overlays[index],
            plot_type=self._plot_type,
        )
        self._set_status(self._summary_status(Path(self._file_paths[index]).name))

    def _on_fps_changed(self, idx):
        self._fps = self._fps_combo.itemData(idx) or 10
        if self._playing:
            self._timer.setInterval(1000 // self._fps)

    def _export_mp4(self):
        valid_indices = self._valid_frame_indices(self._frames)
        if not self._load_finished:
            self._set_status("Wait for all frames to load before exporting MP4.")
            return
        if not valid_indices:
            self._set_status("No valid frames available for MP4 export.")
            return
        encoder_error = self._mp4_encoder_error()
        if encoder_error:
            if self._offer_ffmpeg_install():
                return
            self._set_status(encoder_error)
            readable_warning(self, "MP4 Export Unavailable", encoder_error)
            return

        default_name = self._default_export_name()
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Animation",
            default_name,
            "MP4 Video (*.mp4)",
        )
        if not path:
            return
        if not path.lower().endswith(".mp4"):
            path = f"{path}.mp4"

        self._pause()
        self._exporting = True
        self._export_btn.setEnabled(False)
        self._export_path = Path(path)
        self._set_status(f"Exporting MP4 at {self._fps} fps...")

        total = len(valid_indices)
        progress = QProgressDialog(f"Exporting {self._export_path.name}...", "Cancel", 0, total, self)
        progress.setWindowTitle("Exporting MP4")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setValue(0)
        self._export_progress = progress

        worker = _Mp4Exporter(self, self._export_path, valid_indices, self._export_layout())
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_export_progress)
        worker.finished.connect(self._on_export_finished)
        worker.finished.connect(thread.quit)
        progress.canceled.connect(worker.cancel)
        self._export_worker = worker
        self._export_thread = thread
        thread.start()

    def _on_export_progress(self, done, total):
        if self._export_progress is not None:
            self._export_progress.setMaximum(total)
            self._export_progress.setValue(done)
            self._export_progress.setLabelText(f"Exporting {self._export_path.name}: frame {done} / {total}")

    def _on_export_finished(self, kind, message):
        debug_print(f"AnimationPlayer export finished kind={kind or 'ok'}")
        path = self._export_path
        if self._export_progress is not None:
            self._export_progress.close()
            self._export_progress.deleteLater()
            self._export_progress = None
        if self._export_thread is not None:
            self._export_thread.wait(5000)
        self._export_worker = None
        self._export_thread = None
        self._exporting = False
        if self._closed:
            return
        self._export_btn.setEnabled(True)
        if kind == "cancelled":
            self._discard_partial_export(path)
            self._set_status("MP4 export cancelled.")
        elif kind == "missing_encoder":
            text = self._mp4_encoder_missing_message()
            self._set_status(text)
            readable_warning(self, "MP4 Export Unavailable", text)
        elif kind == "error":
            self._discard_partial_export(path)
            self._set_status(f"MP4 export failed: {message}")
            readable_warning(self, "MP4 Export Failed", f"Could not export MP4.\n\n{message}")
        else:
            self._set_status(f"MP4 exported: {path.name}")
            readable_information(self, "MP4 Export Complete", f"MP4 exported successfully.\n\n{path}")

    @staticmethod
    def _discard_partial_export(path):
        try:
            if path is not None and path.exists():
                path.unlink()
        except OSError as exc:
            debug_print(f"AnimationPlayer could not remove partial export: {exc}")

    def _mp4_encoder_error(self):
        try:
            from matplotlib.animation import FFMpegWriter
        except Exception as exc:
            return f"MP4 export is unavailable because Matplotlib could not load FFmpeg support: {exc}"
        if not FFMpegWriter.isAvailable():
            return self._mp4_encoder_missing_message()
        return ""

    def _offer_ffmpeg_install(self):
        if not self._is_windows_winget_available():
            return False
        response = readable_question(
            self,
            "Install FFmpeg?",
            (
                "MP4 export requires FFmpeg, but it was not found.\n\n"
                "Do you want OPView to start the Windows FFmpeg installer using winget?\n\n"
                "After installation finishes, restart OPView before exporting MP4."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if response != QMessageBox.StandardButton.Yes:
            return False
        try:
            subprocess.Popen(
                [
                    "winget",
                    "install",
                    "--id",
                    "Gyan.FFmpeg",
                    "-e",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
        except Exception as exc:
            self._set_status(f"Could not start FFmpeg installer: {exc}")
            readable_warning(
                self,
                "FFmpeg Install Failed",
                f"Could not start the FFmpeg installer.\n\n{exc}",
            )
            return True
        self._set_status("FFmpeg installer started. Restart OPView after installation finishes.")
        readable_information(
            self,
            "FFmpeg Installer Started",
            "The FFmpeg installer has started in a separate window.\n\nRestart OPView after installation finishes, then export MP4 again.",
        )
        return True

    @staticmethod
    def _is_windows_winget_available():
        return shutil.which("winget") is not None

    @staticmethod
    def _mp4_encoder_missing_message():
        return (
            "MP4 export requires FFmpeg, but ffmpeg.exe was not found. "
            "Install FFmpeg with winget or add ffmpeg.exe to PATH, then restart OPView and export again."
        )

    def _export_layout(self):
        """Capture the on-screen canvas geometry so the MP4 matches the window.

        Returns None when the canvas has no size yet (the default layout is used).
        """
        debug_print("AnimationPlayer._export_layout called")
        row_w = self._canvas_row_widget.width()
        row_h = self._canvas_row_widget.height()
        if row_w <= 0 or row_h <= 0:
            return None
        canvas = self._mpl_canvas
        if canvas._im is None:
            return None
        canvas._canvas.draw()  # make sure tight_layout has been applied
        pos = canvas._ax.get_position(original=True)
        x0, y0, x1, y1 = pos.x0, pos.y0, pos.x1, pos.y1
        if canvas._cbar is not None:
            x1 = max(x1, canvas._cbar.ax.get_position().x1)
        logo_w = self._logo_label.width()
        canvas_x = logo_w + self._canvas_row_widget.layout().spacing()
        canvas_w = max(1, row_w - canvas_x)
        width_px = max(2, round(row_w * _EXPORT_DPI / _SCREEN_DPI) // 2 * 2)  # h264 needs even sizes
        height_px = max(2, round(row_h * _EXPORT_DPI / _SCREEN_DPI) // 2 * 2)
        logo_px = min(72, logo_w)
        layout = {
            "size_inches": (width_px / _EXPORT_DPI, height_px / _EXPORT_DPI),
            "logo_rect": (0.0, 0.0, logo_px / row_w, logo_px / row_h),
            "plot_rect": (
                (canvas_x + x0 * canvas_w) / row_w,
                y0,
                (x1 - x0) * canvas_w / row_w,
                y1 - y0,
            ),
        }
        debug_print(f"AnimationPlayer export layout={layout}")
        return layout

    def _write_mp4(self, path: Path, frame_indices, layout=None, on_progress=None, check_cancelled=None):
        from matplotlib.animation import FFMpegWriter

        writer = FFMpegWriter(fps=self._fps, extra_args=["-preset", "veryfast"])
        fig = self._build_export_figure(layout)
        canvas = FigureCanvasAgg(fig)  # no widgets: safe to run off the UI thread
        ax = self._export_plot_ax
        first_index = frame_indices[0]
        first_frame = self._threshold_display_frame(self._frames[first_index])
        show_phase_overlays = _replaces_scalar(self._plot_type, self._phase_fraction_overlays[first_index])
        debug_print(f"AnimationPlayer export show phase overlays={show_phase_overlays}")
        image = ax.imshow(
            first_frame,
            origin="lower",
            aspect="equal",
            cmap=self._cmap,
            vmin=self._vmin,
            vmax=self._vmax,
            interpolation="bilinear",
        )
        image.set_alpha(0.0 if show_phase_overlays else 1.0)
        cbar = None
        if not show_phase_overlays:
            cbar = fig.colorbar(image, ax=ax, fraction=0.046, pad=0.04, shrink=0.78)
            cbar.ax.tick_params(labelsize=_COLORBAR_TICK_FONT_SIZE)
            cbar.set_label(label_to_matplotlib(self._colorbar_label or ""), fontsize=_COLORBAR_LABEL_FONT_SIZE)
        overlay_artist = None
        phase_artists = []
        legend_artist = None
        total = len(frame_indices)

        with writer.saving(fig, str(path), dpi=_EXPORT_DPI):
            for done, index in enumerate(frame_indices):
                if check_cancelled is not None:
                    check_cancelled()
                phase_overlays = self._phase_fraction_overlays[index]
                show_phase_overlays = _replaces_scalar(self._plot_type, phase_overlays)
                debug_print(f"AnimationPlayer export frame index={index}")
                debug_print(f"AnimationPlayer export phase overlay count={len(phase_overlays)}")
                image.set_data(self._threshold_display_frame(self._frames[index]))
                image.set_alpha(0.0 if show_phase_overlays else 1.0)
                ax.set_title(Path(self._file_paths[index]).name, fontsize=9, pad=4)
                overlay_artist = self._draw_export_overlay(ax, overlay_artist, self._overlays[index])
                phase_artists, legend_artist = self._draw_export_phase_overlays(
                    ax,
                    phase_artists,
                    legend_artist,
                    phase_overlays,
                )
                canvas.draw()
                writer.grab_frame()
                if on_progress is not None:
                    on_progress(done + 1, total)

    def _build_export_figure(self, layout=None):
        debug_print("AnimationPlayer._build_export_figure called")
        size = layout["size_inches"] if layout else _DEFAULT_EXPORT_SIZE_INCHES
        logo_rect = layout["logo_rect"] if layout else _DEFAULT_EXPORT_LOGO_RECT
        plot_rect = layout["plot_rect"] if layout else _DEFAULT_EXPORT_PLOT_RECT
        fig = Figure(figsize=size, tight_layout=False, facecolor="white")
        logo_ax = fig.add_axes(list(logo_rect))
        logo_ax.set_axis_off()
        plot_ax = fig.add_axes(list(plot_rect))
        plot_ax.set_axis_off()
        try:
            logo_ax.imshow(_load_export_logo())
            debug_print("AnimationPlayer export logo loaded")
        except Exception as exc:
            debug_print(f"AnimationPlayer export logo load failed={exc}")
        self._export_logo_ax = logo_ax
        self._export_plot_ax = plot_ax
        debug_print("AnimationPlayer export axes created")
        return fig

    def _threshold_display_frame(self, frame):
        debug_print("AnimationPlayer._threshold_display_frame called")
        values = np.asarray(frame, dtype=float)
        if self._plot_type != "threshold":
            debug_print("AnimationPlayer threshold frame skipped non-threshold")
            return values
        mask = (values >= self._vmin) & (values <= self._vmax)
        debug_print(f"AnimationPlayer threshold frame visible count={int(np.count_nonzero(mask))}")
        return np.where(mask, values, np.nan)

    def _draw_export_overlay(self, ax, overlay_artist, overlay):
        self._remove_overlay_artist(overlay_artist)
        if overlay is None:
            return None
        return ax.contourf(
            np.asarray(overlay, dtype=float),
            levels=[1.5, 3.5],
            colors=[PlotStyle.INTERFACE_OVERLAY_COLOR],
            alpha=PlotStyle.INTERFACE_OVERLAY_ALPHA,
            origin="lower",
            antialiased=True,
            zorder=_INTERFACE_OVERLAY_ZORDER,
        )

    def _draw_export_phase_overlays(self, ax, phase_artists, legend_artist, phase_overlays):
        debug_print("AnimationPlayer._draw_export_phase_overlays called")
        for artist in phase_artists:
            self._remove_overlay_artist(artist)
        if legend_artist is not None:
            legend_artist.remove()
        if not phase_overlays:
            debug_print("AnimationPlayer export phase overlays skipped")
            return [], None
        outside = _replaces_scalar(self._plot_type, phase_overlays)
        next_artists = []
        legend_handles = []
        for phase_overlay in phase_overlays:
            label = str(phase_overlay.get("label", "PhaseFraction"))
            color = phase_overlay.get("color", "#d62728")
            lo, hi = phase_overlay.get("range", (0.0, 1.0))
            values = np.asarray(phase_overlay.get("z"), dtype=float)
            mask = (values >= lo) & (values <= hi)
            debug_print(f"AnimationPlayer export phase label={label}")
            debug_print(f"AnimationPlayer export phase range={lo}..{hi}")
            debug_print(f"AnimationPlayer export phase visible count={int(np.count_nonzero(mask))}")
            masked = np.where(mask, 1.0, np.nan)
            next_artists.append(
                ax.contourf(
                    masked,
                    levels=[0.5, 1.5],
                    colors=[color],
                    alpha=1.0,
                    origin="lower",
                    antialiased=True,
                    zorder=_PHASE_OVERLAY_ZORDER,
                )
            )
            legend_handles.append(Patch(facecolor=color, edgecolor=color, label=label_to_matplotlib(label)))
        if outside:
            legend = ax.legend(
                handles=legend_handles,
                loc="upper left",
                bbox_to_anchor=(1.02, 1.0),
                fontsize=10,
                framealpha=0.86,
            )
        else:
            legend = ax.legend(handles=legend_handles, loc="upper right", fontsize=9, framealpha=0.86)
        return next_artists, legend

    @staticmethod
    def _remove_overlay_artist(overlay_artist):
        if overlay_artist is None:
            return
        try:
            overlay_artist.remove()
        except AttributeError:
            for collection in getattr(overlay_artist, "collections", []):
                collection.remove()

    def _default_export_name(self):
        stem = Path(self._file_paths[self._current]).stem if self._file_paths else "animation"
        return str(Path.cwd() / f"{stem}_animation.mp4")

    @staticmethod
    def _first_valid_index(frames):
        return next((i for i, frame in enumerate(frames) if frame is not None), None)

    @staticmethod
    def _valid_frame_indices(frames):
        return [i for i, frame in enumerate(frames) if frame is not None]

    @staticmethod
    def _next_valid_index(frames, start, direction=1):
        if not frames:
            return None
        step = 1 if direction >= 0 else -1
        n = len(frames)
        for offset in range(n):
            index = (start + (offset * step)) % n
            if frames[index] is not None:
                return index
        return None

    @classmethod
    def _nearest_valid_index(cls, frames, target, direction=1):
        if not frames:
            return None
        n = len(frames)
        target = max(0, min(target, n - 1))
        step = 1 if direction >= 0 else -1
        for offset in range(n):
            index = target + (offset * step)
            if 0 <= index < n and frames[index] is not None:
                return index
        return cls._next_valid_index(frames, target, -step)

    def _has_valid_frame_before(self, index):
        return any(frame is not None for frame in self._frames[:index])

    def _update_loading_status(self, index):
        total = len(self._file_paths)
        loaded = sum(frame is not None for frame in self._frames)
        failed = len(self._frame_errors)
        pending = max(0, total - loaded - failed)
        self._set_status(
            f"Loading frame {index + 1}/{total} - "
            f"{loaded} loaded, {failed} failed, {pending} pending."
        )

    def _summary_status(self, prefix=""):
        total = len(self._file_paths)
        loaded = sum(frame is not None for frame in self._frames)
        failed = len(self._frame_errors)
        pending = max(0, total - loaded - failed)
        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(f"{loaded}/{total} loaded")
        if failed:
            parts.append(f"{failed} failed")
        if pending:
            parts.append(f"{pending} pending")
        return " - ".join(parts) + "."

    def _set_status(self, message):
        if not self._closed:
            self._status_label.setText(message)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def _disconnect_fetcher_signals(self):
        if self._fetcher is None:
            return
        for signal, slot in (
            (self._fetcher.frame_ready, self._on_frame_ready),
            (self._fetcher.frame_error, self._on_frame_error),
            (self._fetcher.progress, self._progress_bar.setValue),
            (self._fetcher.finished, self._on_fetch_done),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def closeEvent(self, event):
        self._closed = True
        self._timer.stop()
        if self._export_worker is not None:
            self._export_worker.cancel()
        if self._export_thread is not None and self._export_thread.isRunning():
            self._export_thread.wait(5000)
        if self._fetcher is not None:
            self._fetcher.abort()
            self._disconnect_fetcher_signals()
        if self._thread is not None and self._thread.isRunning():
            self._thread.quit()
            stopped = self._thread.wait(2000)
            if not stopped:
                self._status_label.setText("Animation loader is still shutting down.")
        super().closeEvent(event)
