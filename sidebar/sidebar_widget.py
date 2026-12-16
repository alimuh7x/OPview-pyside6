"""Sidebar widget for project and panel actions."""

from pathlib import Path
from PySide6.QtCore import Qt, QSize, Signal, QEvent, QEventLoop, QRect, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QComboBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QAbstractItemView,
    QPushButton,
    QHBoxLayout,
    QVBoxLayout,
    QWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
)

from sidebar.spinner_icon import ButtonSpinner
from utils.ui_yield import set_yield_callback

_ASSETS = Path(__file__).parent.parent / "assets"
_RELOAD_MIN_SPIN_MS = 600  # keep the spinner visible long enough to notice on fast reloads
_SIDEBAR_LIST_ROW_HEIGHT = 32
_SIDEBAR_LIST_FRAME_PADDING = 8
_DATASET_LIST_MIN_ROWS = 8
_PROJECT_REMOVE_BUTTON_WIDTH = 24
_PROJECT_REMOVE_BUTTON_GAP = 8

from app.debug import debug_print
from app.theme import themed_icon
from config.constants import ALLOWED_TEXTDATA_EXTENSIONS
from config.tabs import TAB_CONFIGS
from config.dataset_registry import DatasetRegistry
from utils.combo_box_utils import update_combo_popup_width
from utils.project_scanner import get_textdata_files


class _ProjectRemoveDelegate(QStyledItemDelegate):
    """Draw a fixed right-side remove button while preserving native item checks."""

    def __init__(self, sidebar: "SidebarWidget") -> None:
        super().__init__(sidebar.project_list)
        self._sidebar = sidebar
        self.remove_button_width = _PROJECT_REMOVE_BUTTON_WIDTH
        debug_print("_ProjectRemoveDelegate.__init__ complete")

    def _remove_button_rect(self, item_rect: QRect) -> QRect:
        debug_print(f"_ProjectRemoveDelegate._remove_button_rect item_rect={item_rect}")
        top = item_rect.top() + max(0, (item_rect.height() - self.remove_button_width) // 2)
        rect = QRect(
            item_rect.right() - self.remove_button_width - 6,
            top,
            self.remove_button_width,
            self.remove_button_width,
        )
        debug_print(f"_ProjectRemoveDelegate remove rect={rect}")
        return rect

    def paint(self, painter, option, index) -> None:
        item_option = QStyleOptionViewItem(option)
        remove_rect = self._remove_button_rect(option.rect)
        item_option.rect.setRight(remove_rect.left() - _PROJECT_REMOVE_BUTTON_GAP)
        super().paint(painter, item_option, index)

        button_option = QStyleOptionButton()
        button_option.rect = remove_rect
        button_option.text = "X"
        button_option.state = QStyle.StateFlag.State_Enabled
        if option.state & QStyle.StateFlag.State_MouseOver:
            button_option.state |= QStyle.StateFlag.State_MouseOver
        widget = option.widget or self._sidebar.project_list
        debug_print(f"_ProjectRemoveDelegate.paint widget={widget.objectName()}")
        widget.style().drawControl(QStyle.ControlElement.CE_PushButton, button_option, painter, widget)

    def sizeHint(self, option, index) -> QSize:
        base = super().sizeHint(option, index)
        width = base.width() + self.remove_button_width + _PROJECT_REMOVE_BUTTON_GAP
        height = max(base.height(), _SIDEBAR_LIST_ROW_HEIGHT, self.remove_button_width)
        size = QSize(width, height)
        debug_print(f"_ProjectRemoveDelegate.sizeHint size={size}")
        return size

    def editorEvent(self, event, model, option, index) -> bool:
        debug_print(f"_ProjectRemoveDelegate.editorEvent type={event.type()}")
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            debug_print(f"_ProjectRemoveDelegate mouse pos={pos}")
            if self._remove_button_rect(option.rect).contains(pos):
                project_name = index.data(Qt.ItemDataRole.UserRole)
                debug_print(f"_ProjectRemoveDelegate remove clicked project={project_name}")
                self._sidebar.remove_project(project_name)
                return True
        return super().editorEvent(event, model, option, index)


class SidebarWidget(QWidget):
    """Sidebar with project overview and add-panel controls."""

    add_panel_requested = Signal(dict)
    projects_changed = Signal(dict)
    custom_graph_project_scope_changed = Signal(list)
    reload_requested = Signal()
    add_folder_requested = Signal()
    text_files_add_requested = Signal(list)

    def __init__(self, project_path: Path | None = None) -> None:
        debug_print("SidebarWidget.__init__ start")
        super().__init__()
        self._project_path = Path(project_path).expanduser() if project_path is not None else None
        debug_print(f"SidebarWidget startup project path={self._project_path}")
        self._projects: dict[str, dict] = {}
        self._manual_projects: dict[str, dict] = {}
        self._hidden_projects: set[str] = set()
        self._dataset_registry: DatasetRegistry | None = None
        self._mode = "vtk"
        self._project_check_state_by_mode: dict[str, dict[str, Qt.CheckState]] = {
            "vtk": {},
            "custom_graph": {},
        }
        self._build_ui()
        self._connect_signals()
        debug_print("SidebarWidget.__init__ complete")

    def _build_ui(self) -> None:
        debug_print("SidebarWidget._build_ui called")
        self.setObjectName("sidebarShell")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMinimumWidth(260)
        self.setMaximumWidth(320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(16)

        self.projects_group = QGroupBox("PROJECTS")
        self.projects_group.setObjectName("sidebarCard")
        self.projects_group.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        projects_layout = QVBoxLayout(self.projects_group)
        self.project_status_label = QLabel("No project loaded")
        self.project_status_label.setObjectName("sidebarMuted")
        self.project_status_label.setWordWrap(True)
        projects_layout.addWidget(self.project_status_label)

        self.project_list = QListWidget()
        self.project_list.setObjectName("projectList")
        self.project_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.project_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._project_remove_delegate = _ProjectRemoveDelegate(self)
        self.project_list.setItemDelegate(self._project_remove_delegate)
        self._resize_project_list()
        projects_layout.addWidget(self.project_list)

        btn_row = QHBoxLayout()
        self.add_folder_button = QPushButton(themed_icon(_ASSETS / "folder.png"), "Add Folder")
        self.add_folder_button.setIconSize(QSize(22, 22))
        self.add_folder_button.setProperty("accent", True)
        btn_row.addWidget(self.add_folder_button)
        self.reload_projects_button = QPushButton("Reload")
        self.reload_projects_button.setProperty("accent", True)
        self._reload_spinner = ButtonSpinner(self.reload_projects_button)
        btn_row.addWidget(self.reload_projects_button)
        projects_layout.addLayout(btn_row)
        layout.addWidget(self.projects_group)

        self.panel_group = QGroupBox("ADD PANEL")
        self.panel_group.setObjectName("sidebarCard")
        self.panel_group.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        panel_layout = QVBoxLayout(self.panel_group)
        self.dataset_filter = QLineEdit()
        self.dataset_filter.setObjectName("sidebarLineEdit")
        self.dataset_filter.setPlaceholderText("Filter data types")
        panel_layout.addWidget(self.dataset_filter)
        self.dataset_list = QListWidget()
        self.dataset_list.setObjectName("datasetList")
        self.dataset_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.dataset_list.setMinimumHeight(self._list_height_for_rows(_DATASET_LIST_MIN_ROWS))
        panel_layout.addWidget(self.dataset_list)
        self.dataset_combo = QComboBox()
        self.dataset_combo.setObjectName("sidebarCombo")
        self.dataset_combo.addItem("Select a data type", None)
        update_combo_popup_width(self.dataset_combo)
        self.dataset_combo.hide()
        self.add_panel_button = QPushButton(
            themed_icon(_ASSETS / "plus.png"), "Add Panel"
        )
        self.add_panel_button.setIconSize(QSize(16, 16))
        self.add_panel_button.setProperty("accent", True)
        panel_layout.addWidget(self.add_panel_button)
        self.dataset_status_label = QLabel("No dataset detected yet")
        self.dataset_status_label.setObjectName("sidebarMuted")
        self.dataset_status_label.setWordWrap(True)
        panel_layout.addWidget(self.dataset_status_label)
        layout.addWidget(self.panel_group)

        self.text_files_group = QGroupBox("TEXT DATA")
        self.text_files_group.setObjectName("sidebarCard")
        self.text_files_group.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        text_layout = QVBoxLayout(self.text_files_group)
        self.text_file_filter = QLineEdit()
        self.text_file_filter.setObjectName("sidebarLineEdit")
        self.text_file_filter.setPlaceholderText("Filter text files")
        text_layout.addWidget(self.text_file_filter)
        self.text_file_list = QListWidget()
        self.text_file_list.setObjectName("textFileList")
        self.text_file_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        text_layout.addWidget(self.text_file_list)
        self.add_external_text_file_button = QPushButton("Add External Text File")
        self.add_external_text_file_button.setProperty("accent", True)
        text_layout.addWidget(self.add_external_text_file_button)
        self.text_file_status_label = QLabel("Check a project to browse text files")
        self.text_file_status_label.setObjectName("sidebarMuted")
        self.text_file_status_label.setWordWrap(True)
        text_layout.addWidget(self.text_file_status_label)
        layout.addWidget(self.text_files_group)
        self.text_files_group.hide()
        layout.addStretch(1)
        debug_print("SidebarWidget UI ready")

    def _connect_signals(self) -> None:
        debug_print("SidebarWidget._connect_signals called")
        self.add_panel_button.clicked.connect(self._emit_add_panel_request)
        self.dataset_filter.textChanged.connect(self._apply_dataset_filter)
        self.dataset_list.currentItemChanged.connect(self._sync_dataset_combo_to_list)
        self.dataset_list.itemDoubleClicked.connect(lambda *_: self._emit_add_panel_request())
        self.project_list.itemChanged.connect(self._on_project_check_changed)
        self.project_list.itemClicked.connect(self._toggle_project_item_from_row_click)
        self.reload_projects_button.clicked.connect(self.reload_from_cwd)
        self.add_folder_button.clicked.connect(self.add_folder_requested.emit)
        self.text_file_filter.textChanged.connect(self._refresh_text_file_list)
        self.text_file_list.itemChanged.connect(self._on_text_file_check_changed)
        self.add_external_text_file_button.clicked.connect(self._open_external_text_files)
        debug_print("SidebarWidget signals connected")

    def mode(self) -> str:
        debug_print(f"SidebarWidget.mode mode={self._mode}")
        return self._mode

    def set_mode(self, mode: str) -> None:
        debug_print(f"SidebarWidget.set_mode mode={mode}")
        self._save_project_check_state()
        self._mode = "custom_graph" if mode == "custom_graph" else "vtk"
        self.panel_group.setVisible(self._mode != "custom_graph")
        self.text_files_group.hide()
        self._populate_project_list()
        debug_print(f"SidebarWidget.set_mode complete mode={self._mode}")

    def set_projects(self, projects: dict[str, dict]) -> None:
        debug_print("SidebarWidget.set_projects called")
        debug_print(f"SidebarWidget received {len(projects)} projects")
        self._projects = dict(projects)
        debug_print(f"SidebarWidget stored projects count={len(self._projects)}")
        count = sum(
            1
            for name, info in self._projects.items()
            if self._is_project_visible_for_mode(name, info)
        )
        debug_print(f"SidebarWidget visible project count={count}")
        self.project_status_label.setText(f"{count} project(s) found")
        self._populate_project_list()
        self.projects_changed.emit(self._projects)
        debug_print("SidebarWidget emitted projects_changed")

    def reload_from_cwd(self) -> None:
        """Reload the startup folder (or working directory), preserving manual projects."""
        debug_print("SidebarWidget.reload_from_cwd called")
        from utils.project_scanner import scan_project_folders
        if self._reload_spinner.is_spinning():
            debug_print("SidebarWidget.reload_from_cwd ignored: reload already running")
            return
        self.reload_projects_button.setEnabled(False)
        self._reload_spinner.start()
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)  # paint the first frame
        # long scan/read loops call maybe_yield(), which keeps the spinner turning
        set_yield_callback(self._repaint_during_reload)
        try:
            scan_path = self._project_path if self._project_path is not None else Path.cwd()
            debug_print(f"SidebarWidget reload scan path={scan_path}")
            scanned = scan_project_folders(scan_path, quick_scan=True)
            debug_print(f"SidebarWidget reload scanned projects count={len(scanned)}")
            debug_print(f"SidebarWidget reload preserving manual projects count={len(self._manual_projects)}")
            self.set_projects({**scanned, **self._manual_projects})
            debug_print(f"SidebarWidget reload retained projects count={len(self._projects)}")
            self.reload_requested.emit()
        finally:
            set_yield_callback(None)
            QTimer.singleShot(_RELOAD_MIN_SPIN_MS, self._finish_reload_spinner)
        debug_print("SidebarWidget.reload_from_cwd complete")

    @staticmethod
    def _repaint_during_reload() -> None:
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def _finish_reload_spinner(self) -> None:
        self._reload_spinner.stop()
        self.reload_projects_button.setEnabled(True)

    def add_manual_project(self, name: str, info: dict) -> None:
        """Register a manually added project (survives reload)."""
        debug_print(f"SidebarWidget.add_manual_project: {name}")
        self._hidden_projects.discard(name)
        debug_print(f"SidebarWidget manual project unhidden: {name}")
        self._manual_projects[name] = info
        debug_print(f"SidebarWidget manual projects count={len(self._manual_projects)}")
        self.set_projects({**self._projects, **self._manual_projects})

    def remove_project(self, project_name: str) -> None:
        """Remove a project from the visible OPView list without deleting files."""
        debug_print(f"SidebarWidget.remove_project called name={project_name}")
        if not project_name:
            debug_print("SidebarWidget.remove_project skipped: empty project name")
            return
        related_names = self._related_project_names(project_name)
        debug_print(f"SidebarWidget.remove_project related_names={sorted(related_names)}")
        for name in related_names:
            was_manual = name in self._manual_projects
            debug_print(f"SidebarWidget.remove_project name={name} was_manual={was_manual}")
            if was_manual:
                self._manual_projects.pop(name, None)
                debug_print(f"SidebarWidget removed manual project: {name}")
            else:
                self._hidden_projects.add(name)
                debug_print(f"SidebarWidget hid scanned project: {name}")
            self._projects.pop(name, None)
            debug_print(f"SidebarWidget projects count after pop={len(self._projects)}")
            for mode, state in self._project_check_state_by_mode.items():
                state.pop(name, None)
                debug_print(f"SidebarWidget cleared check state mode={mode} project={name}")
        self.set_projects({**self._projects, **self._manual_projects})
        debug_print("SidebarWidget.remove_project complete")

    def _emit_add_panel_request(self) -> None:
        debug_print("SidebarWidget._emit_add_panel_request called")
        current_item = self.dataset_list.currentItem()
        dataset_info = current_item.data(Qt.ItemDataRole.UserRole) if current_item else self.dataset_combo.currentData()
        debug_print(f"Current dataset_info present={dataset_info is not None}")
        if not dataset_info:
            debug_print("No dataset selected, aborting add panel emit")
            return
        self.add_panel_requested.emit(dataset_info)
        debug_print(f"SidebarWidget emitted add_panel_requested for {dataset_info.get('label')}")

    def _apply_dataset_filter(self) -> None:
        debug_print("SidebarWidget._apply_dataset_filter called")
        filter_text = self.dataset_filter.text().strip().lower()
        visible_count = 0
        first_visible = None
        for i in range(self.dataset_list.count()):
            item = self.dataset_list.item(i)
            haystack = f"{item.text()} {item.toolTip()}".lower()
            hidden = bool(filter_text and filter_text not in haystack)
            item.setHidden(hidden)
            if not hidden:
                visible_count += 1
                if first_visible is None:
                    first_visible = item
        if first_visible is not None and (self.dataset_list.currentItem() is None or self.dataset_list.currentItem().isHidden()):
            self.dataset_list.setCurrentItem(first_visible)
        debug_print(f"SidebarWidget dataset visible count={visible_count}")

    def _sync_dataset_combo_to_list(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None = None) -> None:
        if current is None:
            return
        dataset_info = current.data(Qt.ItemDataRole.UserRole)
        for i in range(self.dataset_combo.count()):
            if self.dataset_combo.itemData(i) is dataset_info:
                self.dataset_combo.setCurrentIndex(i)
                return

    def _populate_project_list(self) -> None:
        debug_print("SidebarWidget._populate_project_list called")
        self._save_project_check_state()
        self.project_list.blockSignals(True)
        self.project_list.clear()
        mode_state = self._project_check_state_by_mode.setdefault(self._mode, {})
        for project_name, project_info in sorted(self._projects.items()):
            if not self._is_project_visible_for_mode(project_name, project_info):
                continue
            item = QListWidgetItem(project_name)
            item.setData(Qt.ItemDataRole.UserRole, project_name)
            item.setToolTip(project_name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(mode_state.get(project_name, Qt.CheckState.Unchecked))
            item.setSizeHint(QSize(0, _SIDEBAR_LIST_ROW_HEIGHT))
            self.project_list.addItem(item)
            debug_print(f"SidebarWidget added native project item={project_name}")
        self.project_list.blockSignals(False)
        self._resize_project_list()
        debug_print(f"SidebarWidget project list count={self.project_list.count()}")
        if self._mode == "custom_graph":
            self._emit_custom_graph_project_scope()
            self._refresh_text_file_list()
        else:
            self._refresh_dataset_combo()

    def _on_project_check_changed(self, item: QListWidgetItem) -> None:
        project_name = item.data(Qt.ItemDataRole.UserRole)
        debug_print(f"SidebarWidget project check changed: {project_name} -> {item.checkState()}")
        self._project_check_state_by_mode.setdefault(self._mode, {})[
            item.data(Qt.ItemDataRole.UserRole)
        ] = item.checkState()
        if self._mode == "custom_graph":
            self._emit_custom_graph_project_scope()
            self._refresh_text_file_list()
        else:
            self._refresh_dataset_combo()

    def _toggle_project_item_from_row_click(self, item: QListWidgetItem) -> None:
        if item is None:
            return
        current = item.checkState()
        item.setCheckState(
            Qt.CheckState.Unchecked
            if current == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )

    def _save_project_check_state(self) -> None:
        if not hasattr(self, "project_list"):
            return
        mode_state = self._project_check_state_by_mode.setdefault(self._mode, {})
        for i in range(self.project_list.count()):
            item = self.project_list.item(i)
            project_name = item.data(Qt.ItemDataRole.UserRole)
            if project_name:
                mode_state[project_name] = item.checkState()

    def _refresh_dataset_combo(self) -> None:
        """Rebuild dataset combo — one entry per unique dataset type across all checked projects."""
        debug_print("SidebarWidget._refresh_dataset_combo called")
        self.dataset_combo.blockSignals(True)
        self.dataset_combo.clear()
        self.dataset_combo.addItem("Select a data type", None)
        self.dataset_list.clear()

        # Group by dataset_id so same dataset type from multiple folders merges into one entry
        dataset_groups: dict[str, dict] = {}

        for i in range(self.project_list.count()):
            item = self.project_list.item(i)
            if item.checkState() != Qt.CheckState.Checked:
                continue
            project_key = item.data(Qt.ItemDataRole.UserRole)
            project_info = self._projects.get(project_key)
            if not project_info:
                continue
            vtk_folder = project_info.get("vtk_path") or project_info.get("path")
            if not vtk_folder or not Path(vtk_folder).exists():
                continue
            registry = DatasetRegistry(Path(vtk_folder), TAB_CONFIGS)
            registry.detect(verbose=False)
            for option in registry.get_dropdown_options():
                ds_id = option["value"]["id"]
                if ds_id not in dataset_groups:
                    dataset_groups[ds_id] = {
                        "id": ds_id,
                        "label": option["value"]["label"],
                        "module_label": option["value"]["module_label"],
                        "available_projects": [],
                    }
                dataset_groups[ds_id]["available_projects"].append({
                    "project_name": project_key,
                    "project_path": str(project_info.get("path")),
                    "vtk_folder": str(vtk_folder),
                    "files": option["value"]["files"],
                    "file_count": option["value"].get("file_count", len(option["value"]["files"])),
                    "files_limited": option["value"].get("files_limited", False),
                    "dataset_config": option["value"]["dataset_config"],
                    "module_id": option["value"]["module_id"],
                })

        for group in dataset_groups.values():
            label = self._dataset_display_label(group)
            self.dataset_combo.addItem(label, group)
            item = QListWidgetItem(label)
            item.setToolTip(self._dataset_tooltip(group))
            item.setData(Qt.ItemDataRole.UserRole, group)
            self.dataset_list.addItem(item)

        total_datasets = len(dataset_groups)
        self.dataset_combo.blockSignals(False)
        update_combo_popup_width(self.dataset_combo)
        if self.dataset_list.count() > 0:
            self.dataset_list.setCurrentRow(0)
        self.dataset_list.setMinimumHeight(self._list_height_for_rows(_DATASET_LIST_MIN_ROWS))
        self._apply_dataset_filter()

        if total_datasets > 0:
            self.dataset_status_label.setText(f"{total_datasets} dataset(s) detected")
        else:
            self.dataset_status_label.setText("Check a project to load datasets")
        debug_print(f"SidebarWidget dataset combo rebuilt with {total_datasets} options")

    def _dataset_display_label(self, group: dict) -> str:
        debug_print("SidebarWidget._dataset_display_label called")
        module_label = str(group.get("module_label", "")).strip()
        label = str(group.get("label", "")).strip()
        display = f"{module_label}: {label}" if module_label else label
        debug_print(f"SidebarWidget dataset display label={display}")
        return display

    def _dataset_tooltip(self, group: dict) -> str:
        projects = [
            project.get("project_name", "")
            for project in group.get("available_projects", [])
            if project.get("project_name")
        ]
        project_text = ", ".join(projects)
        total_files = sum(project.get("file_count", len(project.get("files", []))) for project in group.get("available_projects", []))
        shown_files = sum(len(project.get("files", [])) for project in group.get("available_projects", []))
        limit_text = f"\nShowing first {shown_files} of {total_files} files" if shown_files < total_files else f"\n{total_files} files"
        label = self._dataset_display_label(group)
        return f"{label}\n{project_text}{limit_text}".strip()

    def _is_text_project(self, project_info: dict) -> bool:
        debug_print("SidebarWidget._is_text_project called")
        is_text = bool(
            project_info.get("has_textdata")
            or project_info.get("textdata_path")
            or (project_info.get("path") and not project_info.get("has_vtk"))
        )
        debug_print(f"SidebarWidget._is_text_project result={is_text}")
        return is_text

    def _is_project_visible_for_mode(self, project_name: str, project_info: dict) -> bool:
        debug_print(f"SidebarWidget._is_project_visible_for_mode name={project_name}")
        if project_name in self._hidden_projects:
            debug_print("SidebarWidget project hidden: removed by user")
            return False
        if self._mode == "custom_graph":
            visible = self._is_text_project(project_info)
            debug_print(f"SidebarWidget project visible={visible} mode={self._mode}")
            return visible
        if not project_info.get("has_vtk"):
            debug_print("SidebarWidget project hidden: no VTK")
            return False
        if not project_info.get("is_subdirectory") and f"{project_name}/VTK" in self._projects:
            debug_print("SidebarWidget project hidden: parent has VTK subentry")
            return False
        debug_print(f"SidebarWidget project visible=True mode={self._mode}")
        return True

    def _related_project_names(self, project_name: str) -> set[str]:
        debug_print(f"SidebarWidget._related_project_names name={project_name}")
        names = {project_name}
        info = self._projects.get(project_name, {})
        parent = info.get("parent_folder")
        if parent:
            names.add(parent)
            debug_print(f"SidebarWidget related parent={parent}")
        child = f"{project_name}/VTK"
        if child in self._projects:
            names.add(child)
            debug_print(f"SidebarWidget related child={child}")
        debug_print(f"SidebarWidget._related_project_names result={sorted(names)}")
        return names

    def _checked_project_names(self) -> list[str]:
        debug_print("SidebarWidget._checked_project_names called")
        names = [
            self.project_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.project_list.count())
            if self.project_list.item(i).checkState() == Qt.CheckState.Checked
        ]
        debug_print(f"SidebarWidget._checked_project_names names={names}")
        return names

    def _emit_custom_graph_project_scope(self) -> None:
        if self._mode != "custom_graph":
            return
        names = self._checked_project_names()
        self.custom_graph_project_scope_changed.emit(names)
        debug_print(f"SidebarWidget emitted custom_graph_project_scope_changed count={len(names)}")

    def _refresh_text_file_list(self) -> None:
        debug_print("SidebarWidget._refresh_text_file_list called")
        if self._mode != "custom_graph":
            debug_print("SidebarWidget._refresh_text_file_list skipped non-custom mode")
            return
        selected_project_names = self._checked_project_names()
        files = get_textdata_files(self._projects, selected_project_names) if selected_project_names else []
        filter_text = self.text_file_filter.text().strip().lower()
        debug_print(f"SidebarWidget._refresh_text_file_list filter={filter_text}")
        debug_print("SidebarWidget blocking text file list signals for rebuild")
        self.text_file_list.blockSignals(True)
        self.text_file_list.clear()
        for file_path in files:
            path = Path(file_path)
            label = path.name
            if filter_text and filter_text not in label.lower() and filter_text not in str(path).lower():
                continue
            item = QListWidgetItem(label)
            item.setToolTip(str(path))
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            debug_print(f"SidebarWidget text file item checkable path={path}")
            self.text_file_list.addItem(item)
        self.text_file_list.blockSignals(False)
        debug_print("SidebarWidget unblocked text file list signals after rebuild")
        count = self.text_file_list.count()
        if selected_project_names:
            self.text_file_status_label.setText(f"{count} text file(s) found")
        else:
            self.text_file_status_label.setText("Check a project to browse text files")
        debug_print(f"SidebarWidget._refresh_text_file_list count={count}")

    def _on_text_file_check_changed(self, item: QListWidgetItem) -> None:
        debug_print("SidebarWidget._on_text_file_check_changed called")
        file_path = item.data(Qt.ItemDataRole.UserRole)
        debug_print(f"SidebarWidget text file check path={file_path}")
        debug_print(f"SidebarWidget text file check state={item.checkState()}")
        if item.checkState() != Qt.CheckState.Checked:
            debug_print("SidebarWidget text file unchecked; no add emitted")
            return
        if not file_path:
            debug_print("SidebarWidget text file check missing path")
            return
        self.text_files_add_requested.emit([file_path])
        debug_print(f"SidebarWidget emitted text_files_add_requested file={file_path}")

    def _selected_text_files(self) -> list[str]:
        debug_print("SidebarWidget._selected_text_files called")
        selected = [
            item.data(Qt.ItemDataRole.UserRole)
            for item in self.text_file_list.selectedItems()
            if item.data(Qt.ItemDataRole.UserRole)
        ]
        debug_print(f"SidebarWidget._selected_text_files selected={selected}")
        return selected

    def _emit_text_files_add_request(self) -> None:
        debug_print("SidebarWidget._emit_text_files_add_request called")
        files = self._selected_text_files()
        if not files:
            debug_print("SidebarWidget._emit_text_files_add_request no selection")
            return
        self.text_files_add_requested.emit(files)
        debug_print(f"SidebarWidget emitted text_files_add_requested count={len(files)}")

    def _open_external_text_files(self) -> None:
        debug_print("SidebarWidget._open_external_text_files called")
        patterns = " ".join(f"*{ext}" for ext in sorted(ALLOWED_TEXTDATA_EXTENSIONS))
        files, _ = QFileDialog.getOpenFileNames(self, "Select Text Data Files", "", f"Text Data ({patterns})")
        if not files:
            debug_print("SidebarWidget._open_external_text_files no files")
            return
        self.text_files_add_requested.emit(files)
        debug_print(f"SidebarWidget._open_external_text_files emitted count={len(files)}")

    def _checked_count(self) -> int:
        return sum(
            1 for i in range(self.project_list.count())
            if self.project_list.item(i).checkState() == Qt.CheckState.Checked
        )

    def _resize_project_list(self) -> None:
        if not hasattr(self, "project_list"):
            return
        row_count = self.project_list.count()
        if row_count <= 0:
            height = self._list_height_for_rows(1)
        else:
            row_height = 0
            for row in range(row_count):
                row_height += max(_SIDEBAR_LIST_ROW_HEIGHT, self.project_list.sizeHintForRow(row))
            height = row_height + _SIDEBAR_LIST_FRAME_PADDING
        self.project_list.setMinimumHeight(height)
        self.project_list.setMaximumHeight(height)

    def _list_height_for_rows(self, rows: int) -> int:
        return int(rows) * _SIDEBAR_LIST_ROW_HEIGHT + _SIDEBAR_LIST_FRAME_PADDING
