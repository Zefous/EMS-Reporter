"""Main Application Window for EMS Reporter."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional, Dict

from PySide6.QtCore import Qt, QTimer, QPoint
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QTabWidget,
    QLabel,
    QPushButton,
    QLineEdit,
    QFrame,
    QMessageBox,
    QFileDialog,
    QStatusBar,
    QSplitter,
    QMenu,
)

from app import __version__
from app.models import ReporterConfig, DepartmentTab, ReportField, FieldType
from app.storage import ConfigManager, ReportGenerator
from app.templates import create_default_config
from app.dialogs import EditTabDialog
from app.tab_page import TabPageWidget
from app.report_dialog import ReportPreviewDialog
from app.about_dialog import AboutDialog
from app.help_dialog import HelpDialog
from app.export_import_dialogs import ExportDialog, ImportOptionsDialog
from app.cloud_dialog import CloudUploadDialog
from app.cloud_common import PROVIDER_GDRIVE, PROVIDER_LABELS, PROVIDER_YADISK
from app.ui_state import load_last_cloud_provider, save_last_cloud_provider
from app.updater import CheckUpdateThread, is_newer_version
from app.update_dialog import UpdateDialog
from app.flow_layout import FlowLayout


class MainWindow(QMainWindow):
    """Main window with dynamic medical department tabs and live score counting."""

    def __init__(self, config_path: Optional[str] = None):
        super().__init__()
        self.config_manager = ConfigManager(config_path)
        self.config = self.config_manager.load()
        self.current_cloud_provider = load_last_cloud_provider()
        self.tab_widgets: Dict[str, TabPageWidget] = {}

        self.setWindowTitle("EMS Reporter - Majestic GTA V RP")
        self._centered_on_screen = False
        self.setup_ui()
        self.rebuild_tabs()
        self.update_totals()
        self.center_and_fit_screen()

        # Background auto-refresh timer for folder screenshot counts
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.auto_refresh_folders)
        if self.config.auto_refresh_seconds > 0:
            self.refresh_timer.start(self.config.auto_refresh_seconds * 1000)

        # Silent update check on launch
        self.update_checker_thread: Optional[CheckUpdateThread] = None
        QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered_on_screen:
            self._centered_on_screen = True
            self.center_and_fit_screen()

    def center_and_fit_screen(self):
        """Fit window cleanly within the screen work area and center it."""
        if QApplication.platformName() == "offscreen":
            self.resize(1200, 780)
            return

        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            self.resize(1160, 750)
            return

        avail = screen.availableGeometry()

        # Usable screen bounds with safe margins
        max_w = max(600, avail.width() - 40)
        max_h = max(400, avail.height() - 40)

        target_w = min(1160, max_w)
        target_h = min(750, max_h)

        self.setMinimumSize(min(760, max_w), min(480, max_h))
        self.resize(target_w, target_h)

        # Center firmly inside the visible screen bounds (never negative coordinates)
        x = avail.x() + max(0, (avail.width() - target_w) // 2)
        y = avail.y() + max(0, (avail.height() - target_h) // 2)
        self.setGeometry(max(avail.x(), x), max(avail.y(), y), target_w, target_h)

    def setup_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # 1. Header Banner (Medical Style)
        header = QFrame()
        header.setObjectName("headerBanner")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(18, 12, 18, 12)
        header_layout.setSpacing(16)

        # Hospital / EMS Identity
        title_box = QVBoxLayout()
        title_box.setSpacing(2)

        title_lbl = QLabel("🚑 EMERGENCY MEDICAL SERVICES • MAJESTIC RP")
        title_lbl.setObjectName("headerTitle")
        title_lbl.setWordWrap(True)

        subtitle_lbl = QLabel("Автоматический учёт баллов отчётов по скриншотам и ручным нормативам")
        subtitle_lbl.setObjectName("headerSubtitle")
        subtitle_lbl.setWordWrap(True)

        title_box.addWidget(title_lbl)
        title_box.addWidget(subtitle_lbl)
        header_layout.addLayout(title_box, 3)

        # Player profile inputs (Name & Static ID only, rank removed per Requirement 2)
        player_box = QHBoxLayout()
        player_box.setSpacing(6)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Имя Фамилия")
        self.name_edit.setText(self.config.player_name)
        self.name_edit.setFixedWidth(130)
        self.name_edit.textChanged.connect(self.on_player_info_changed)

        self.static_edit = QLineEdit()
        self.static_edit.setPlaceholderText("Статик #ID")
        self.static_edit.setText(self.config.player_static)
        self.static_edit.setFixedWidth(80)
        self.static_edit.textChanged.connect(self.on_player_info_changed)

        player_box.addWidget(QLabel("Сотрудник:"))
        player_box.addWidget(self.name_edit)
        player_box.addWidget(self.static_edit)
        header_layout.addLayout(player_box)

        # Summary Stats Badge (Total actions & Total points)
        stats_card = QFrame()
        stats_card.setObjectName("statsCard")
        stats_layout = QVBoxLayout(stats_card)
        stats_layout.setContentsMargins(12, 4, 12, 4)
        stats_layout.setSpacing(1)

        self.stats_title = QLabel("ОБЩИЙ ИТОГ")
        self.stats_title.setStyleSheet("font-size: 10px; font-weight: 700; color: #38bdf8; letter-spacing: 0.5px;")
        self.stats_title.setAlignment(Qt.AlignCenter)

        self.stats_badge = QLabel("0 шт • 0 б")
        self.stats_badge.setObjectName("statsTotalBadge")
        self.stats_badge.setAlignment(Qt.AlignCenter)

        stats_layout.addWidget(self.stats_title)
        stats_layout.addWidget(self.stats_badge)
        header_layout.addWidget(stats_card)

        main_layout.addWidget(header)

        # 2. Main Action Toolbar (Left: FlowLayout actions, Right: Settings & Info)
        toolbar = QFrame()
        toolbar.setObjectName("toolbarFrame")
        toolbar.setStyleSheet("#toolbarFrame { background-color: #0b1725; border-bottom: 1px solid #162a3f; }")
        toolbar_outer = QHBoxLayout(toolbar)
        toolbar_outer.setContentsMargins(16, 6, 16, 6)
        toolbar_outer.setSpacing(8)

        left_actions_widget = QWidget()
        left_actions_widget.setObjectName("leftActionsWidget")
        left_actions_widget.setStyleSheet("#leftActionsWidget { background: transparent; }")
        tool_layout = FlowLayout(left_actions_widget, margin=0, h_spacing=8, v_spacing=6)

        self.add_tab_btn = QPushButton("➕ Добавить вкладку")
        self.add_tab_btn.setObjectName("primaryButton")
        self.add_tab_btn.clicked.connect(self.create_tab)

        self.generate_report_btn = QPushButton("📝 Сформировать отчёт")
        self.generate_report_btn.setObjectName("successButton")
        self.generate_report_btn.clicked.connect(self.open_report_dialog)

        menu_qss = """
            QMenu {
                background-color: #0b1725;
                border: 1px solid #1e3a57;
                color: #f1f5f9;
                padding: 4px;
                font-size: 12px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #0284c7;
                color: #ffffff;
            }
        """

        # Split cloud button: primary half opens the last selected cloud,
        # arrow half shows the dropdown to switch between Google / Yandex.
        self.cloud_btn = QPushButton()
        self.cloud_btn.setObjectName("cloudPrimaryButton")
        self.cloud_btn.clicked.connect(self.on_cloud_primary_clicked)

        self.cloud_arrow_btn = QPushButton("▾")
        self.cloud_arrow_btn.setObjectName("cloudArrowButton")
        self.cloud_arrow_btn.setFixedWidth(26)
        self.cloud_arrow_btn.setToolTip("Выбрать облако (Google Диск / Яндекс Диск)")
        self.cloud_arrow_btn.clicked.connect(self.show_cloud_menu)

        self.cloud_menu = QMenu(self)
        self.cloud_menu.setStyleSheet(menu_qss)
        for provider_id in (PROVIDER_GDRIVE, PROVIDER_YADISK):
            act = self.cloud_menu.addAction(f"📤 {PROVIDER_LABELS[provider_id]}")
            act.triggered.connect(lambda checked=False, p=provider_id: self.select_cloud_provider(p))

        self.cloud_container = QWidget()
        self.cloud_container.setObjectName("cloudContainer")
        self.cloud_container.setStyleSheet("#cloudContainer { background: transparent; }")
        cloud_layout = QHBoxLayout(self.cloud_container)
        cloud_layout.setContentsMargins(0, 0, 0, 0)
        cloud_layout.setSpacing(0)
        cloud_layout.addWidget(self.cloud_btn)
        cloud_layout.addWidget(self.cloud_arrow_btn)

        self._refresh_cloud_button()

        tool_layout.addWidget(self.add_tab_btn)
        tool_layout.addWidget(self.generate_report_btn)
        tool_layout.addWidget(self.cloud_container)

        # Config Import / Export / Rescan / Reset grouped into Settings dropdown
        self.settings_btn = QPushButton("⚙ Настройки ▾")
        self.settings_btn.setObjectName("secondaryButton")
        self.settings_btn.setToolTip("Пересчёт папок, экспорт, импорт и сброс настроек")
        self.settings_menu = QMenu(self)
        self.settings_menu.setStyleSheet(menu_qss)

        rescan_act = self.settings_menu.addAction("🔄 Пересчитать папки")
        rescan_act.triggered.connect(self.force_refresh_all)

        self.settings_menu.addSeparator()

        export_act = self.settings_menu.addAction("📤 Экспорт настроек...")
        export_act.triggered.connect(self.export_config)

        import_act = self.settings_menu.addAction("📥 Импорт настроек...")
        import_act.triggered.connect(self.import_config)

        self.settings_menu.addSeparator()

        reset_act = self.settings_menu.addAction("↺ Сбросить все вкладки")
        reset_act.triggered.connect(self.reset_to_default)

        self.settings_btn.setMenu(self.settings_menu)

        # Info dropdown menu
        self.info_btn = QPushButton("ℹ Информация ▾")
        self.info_btn.setObjectName("secondaryButton")
        self.info_menu = QMenu(self)
        self.info_menu.setStyleSheet(menu_qss)

        about_act = self.info_menu.addAction("ℹ О программе")
        about_act.triggered.connect(self.open_about_dialog)

        guide_act = self.info_menu.addAction("📖 Руководство")
        guide_act.triggered.connect(self.open_help_dialog)

        self.info_menu.addSeparator()

        update_act = self.info_menu.addAction("🔄 Проверить обновления")
        update_act.triggered.connect(lambda: self.check_for_updates(manual=True))

        self.info_btn.setMenu(self.info_menu)

        right_actions_layout = QHBoxLayout()
        right_actions_layout.setContentsMargins(0, 0, 0, 0)
        right_actions_layout.setSpacing(8)
        right_actions_layout.addWidget(self.settings_btn)
        right_actions_layout.addWidget(self.info_btn)

        toolbar_outer.addWidget(left_actions_widget, 1)
        toolbar_outer.addLayout(right_actions_layout)
        toolbar_outer.setAlignment(right_actions_layout, Qt.AlignTop)

        main_layout.addWidget(toolbar)

        # 3. Tabs Container with Empty Placeholder
        body = QWidget()
        self.body_layout = QVBoxLayout(body)
        self.body_layout.setContentsMargins(10, 8, 10, 8)
        self.body_layout.setSpacing(6)

        # Empty Placeholder (Requirement 1)
        self.empty_placeholder = QFrame()
        self.empty_placeholder.setObjectName("emptyPlaceholder")
        ep_layout = QVBoxLayout(self.empty_placeholder)
        ep_layout.setAlignment(Qt.AlignCenter)
        ep_layout.setSpacing(10)

        ep_icon = QLabel("📑")
        ep_icon.setStyleSheet("font-size: 38px;")
        ep_icon.setAlignment(Qt.AlignCenter)

        ep_title = QLabel("Пока что здесь пусто")
        ep_title.setObjectName("emptyTitle")
        ep_title.setAlignment(Qt.AlignCenter)

        ep_desc = QLabel("Чтобы что-то появилось, нажмите «➕ Добавить вкладку» выше.")
        ep_desc.setObjectName("emptyDesc")
        ep_desc.setAlignment(Qt.AlignCenter)

        ep_btn = QPushButton("➕ Добавить первую вкладку")
        ep_btn.setObjectName("primaryButton")
        ep_btn.setFixedSize(210, 32)
        ep_btn.clicked.connect(self.create_tab)

        ep_layout.addWidget(ep_icon)
        ep_layout.addWidget(ep_title)
        ep_layout.addWidget(ep_desc)
        ep_layout.addWidget(ep_btn, 0, Qt.AlignCenter)

        self.tab_widget = QTabWidget()
        self.tab_widget.setMovable(True)
        self.tab_widget.currentChanged.connect(self.on_tab_switched)
        self.tab_widget.tabBar().tabMoved.connect(self.on_tab_moved)

        self.body_layout.addWidget(self.empty_placeholder)
        self.body_layout.addWidget(self.tab_widget)
        main_layout.addWidget(body, 1)

        # 4. Status Bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("EMS Reporter готов к работе")

    def rebuild_tabs(self):
        """Reconstruct tab widget from config and update placeholder visibility."""
        self.tab_widget.blockSignals(True)
        self.tab_widget.clear()
        self.tab_widgets.clear()

        if not self.config.tabs:
            self.empty_placeholder.show()
            self.tab_widget.hide()
            self.tab_widget.blockSignals(False)
            self.update_totals()
            return

        self.empty_placeholder.hide()
        self.tab_widget.show()

        selected_index = 0
        for idx, tab in enumerate(self.config.tabs):
            tab_page = TabPageWidget(tab, self.tab_widget)
            tab_page.tab_changed.connect(self.on_data_changed)
            tab_page.delete_tab_requested.connect(self.delete_tab)
            tab_page.edit_tab_requested.connect(self.edit_tab)

            title = tab.title.replace("&", "&&")

            self.tab_widget.addTab(tab_page, title)
            self.tab_widgets[tab.id] = tab_page

            if self.config.active_tab_id == tab.id:
                selected_index = idx

        if self.tab_widget.count() > 0:
            self.tab_widget.setCurrentIndex(selected_index)

        self.tab_widget.blockSignals(False)
        self.update_totals()

    def create_tab(self):
        dlg = EditTabDialog(self)
        if dlg.exec():
            rt = dlg.result_tab
            if rt:
                self.config.tabs.append(rt)
                self.config.active_tab_id = rt.id
                self.rebuild_tabs()
                self.save_current_config()
                self.status_bar.showMessage(f"Создана новая вкладка: {rt.title}", 4000)

    def edit_tab(self, tab_id: str):
        tab = next((t for t in self.config.tabs if t.id == tab_id), None)
        if not tab:
            return

        dlg = EditTabDialog(self, tab=tab)
        if dlg.exec():
            rt = dlg.result_tab
            if rt:
                tab.title = rt.title
                tab.code = rt.code
                tab.description = rt.description
                self.rebuild_tabs()
                self.save_current_config()
                self.status_bar.showMessage(f"Обновлены параметры вкладки: {tab.title}", 4000)

    def delete_tab(self, tab_id: str):
        tab = next((t for t in self.config.tabs if t.id == tab_id), None)
        if not tab:
            return

        reply = QMessageBox.question(
            self,
            "Удаление вкладки",
            f"Вы уверены, что хотите удалить вкладку «{tab.title}» со всеми настроенными полями?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.config.tabs = [t for t in self.config.tabs if t.id != tab_id]
            self.rebuild_tabs()
            self.save_current_config()
            self.status_bar.showMessage(f"Вкладка удалена", 3000)

    def on_tab_switched(self, index: int):
        if 0 <= index < len(self.config.tabs):
            self.config.active_tab_id = self.config.tabs[index].id
            self.save_current_config()
        self.update_totals()

    def on_tab_moved(self, from_idx: int, to_idx: int):
        if 0 <= from_idx < len(self.config.tabs) and 0 <= to_idx < len(self.config.tabs):
            moved = self.config.tabs.pop(from_idx)
            self.config.tabs.insert(to_idx, moved)
            self.save_current_config()
        self.update_totals()

    def on_player_info_changed(self):
        self.config.player_name = self.name_edit.text()
        self.config.player_static = self.static_edit.text()
        self.save_current_config()

    def on_data_changed(self):
        self.update_totals()
        self.save_current_config()

    def update_totals(self):
        current_idx = self.tab_widget.currentIndex()
        if 0 <= current_idx < len(self.config.tabs):
            active_tab = self.config.tabs[current_idx]
            count = active_tab.total_count()
            pts = active_tab.total_points()
        else:
            count = 0
            pts = 0.0
        pts_str = f"{int(pts)}" if pts.is_integer() else f"{pts:.1f}"
        self.stats_badge.setText(f"{count} шт • {pts_str} б")

    def auto_refresh_folders(self):
        """Silently refresh folder counters."""
        current_page = self.tab_widget.currentWidget()
        if isinstance(current_page, TabPageWidget):
            current_page.refresh_all_fields()
        self.update_totals()

    def force_refresh_all(self):
        """Manual full refresh of all tabs."""
        for page in self.tab_widgets.values():
            page.refresh_all_fields()
        self.update_totals()
        self.status_bar.showMessage("Все папки со скриншотами пересчитаны", 3000)

    def save_current_config(self):
        self.config_manager.save(self.config)

    def open_report_dialog(self):
        # Refresh all tabs before showing
        self.force_refresh_all()
        current_idx = self.tab_widget.currentIndex()
        active_tab = self.config.tabs[current_idx] if 0 <= current_idx < len(self.config.tabs) else None
        dlg = ReportPreviewDialog(self.config, tab=active_tab, parent=self)
        dlg.exec()

    def _refresh_cloud_button(self):
        label = PROVIDER_LABELS.get(self.current_cloud_provider, PROVIDER_LABELS[PROVIDER_GDRIVE])
        self.cloud_btn.setText(f"📤 {label}")
        self.cloud_btn.setToolTip(f"Выгрузить скриншоты активной вкладки на {label}")

    def show_cloud_menu(self):
        pos = self.cloud_arrow_btn.mapToGlobal(QPoint(0, self.cloud_arrow_btn.height()))
        self.cloud_menu.exec(pos)

    def on_cloud_primary_clicked(self):
        self.open_cloud_dialog(self.current_cloud_provider)

    def select_cloud_provider(self, provider: str):
        if provider not in PROVIDER_LABELS:
            provider = PROVIDER_GDRIVE
        self.current_cloud_provider = provider
        self._refresh_cloud_button()
        save_last_cloud_provider(provider)
        self.open_cloud_dialog(provider)

    def open_cloud_dialog(self, provider: str = PROVIDER_GDRIVE):
        current_idx = self.tab_widget.currentIndex()
        if not (0 <= current_idx < len(self.config.tabs)):
            QMessageBox.information(
                self,
                "Облако",
                "Сначала создайте или выберите вкладку для выгрузки скриншотов."
            )
            return
        active_tab = self.config.tabs[current_idx]
        try:
            dlg = CloudUploadDialog(self.config, tab=active_tab, provider=provider, parent=self)
            dlg.exec()
            self.save_current_config()
            if dlg.links_updated:
                self.status_bar.showMessage("Ссылки облака привязаны к полям отчёта", 4000)
        except Exception as e:
            QMessageBox.warning(
                self,
                "Ошибка облачной выгрузки",
                f"Не удалось открыть окно выгрузки в облако:\n{e}"
            )

    def open_about_dialog(self):
        dlg = AboutDialog(self)
        dlg.exec()

    def open_help_dialog(self):
        dlg = HelpDialog(self)
        dlg.exec()

    def check_for_updates(self, manual: bool = False):
        """Check for updates in a background thread."""
        if self.update_checker_thread and self.update_checker_thread.isRunning():
            if manual:
                self.status_bar.showMessage("Уже выполняется проверка обновлений...", 3000)
            return

        if manual:
            self.status_bar.showMessage("Проверка наличия обновлений на GitHub...", 3000)

        self.update_checker_thread = CheckUpdateThread(current_version=__version__, parent=self)
        self.update_checker_thread.finished_check.connect(lambda info: self.on_update_checked(info, manual))
        self.update_checker_thread.start()

    def on_update_checked(self, info, manual: bool):
        if info is not None and is_newer_version(__version__, info.version):
            self.status_bar.showMessage(f"Доступна новая версия: {info.tag_name}!", 5000)
            dlg = UpdateDialog(info, parent=self)
            dlg.exec()
        elif manual:
            self.status_bar.showMessage("Установлена актуальная версия программы", 3000)
            QMessageBox.information(
                self,
                "Обновление программы",
                f"У вас установлена последняя версия EMS Reporter (v{__version__}).\n"
                "Новых обновлений на GitHub не найдено."
            )

    def export_config(self):
        if not self.config.tabs:
            QMessageBox.information(
                self,
                "Экспорт",
                "В программе пока нет вкладок для экспорта.\nСоздайте хотя бы одну вкладку перед экспортом."
            )
            return

        current_idx = self.tab_widget.currentIndex()
        active_tab = self.config.tabs[current_idx] if 0 <= current_idx < len(self.config.tabs) else None
        dlg = ExportDialog(self.config, active_tab=active_tab, parent=self)
        dlg.exec()

    def import_config(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Импортировать настройки EMS Reporter",
            "",
            "JSON files (*.json);;All files (*.*)"
        )
        if not path:
            return

        try:
            imported = ConfigManager.import_from_file(path)
        except Exception as e:
            QMessageBox.warning(self, "Ошибка импорта", f"Не удалось прочитать файл настроек:\n{e}")
            return

        if not imported.tabs:
            QMessageBox.information(self, "Импорт", "В выбранном файле нет вкладок для импорта.")
            return

        dlg = ImportOptionsDialog(
            filename=path,
            imported_config=imported,
            current_tabs_count=len(self.config.tabs),
            parent=self
        )
        if dlg.exec():
            if dlg.selected_mode == "replace":
                self.config.tabs = imported.tabs
                if dlg.should_update_profile:
                    if imported.player_name:
                        self.config.player_name = imported.player_name
                        self.name_edit.setText(imported.player_name)
                    if imported.player_static:
                        self.config.player_static = imported.player_static
                        self.static_edit.setText(imported.player_static)
                self.config.active_tab_id = self.config.tabs[0].id if self.config.tabs else None
                self.rebuild_tabs()
                self.save_current_config()
                QMessageBox.information(self, "Импорт завершён", f"Успешно заменено. Загружено {len(imported.tabs)} вкладок.")
            else:
                # Append mode: ensure unique IDs so there is no collision
                added_count = 0
                existing_ids = {t.id for t in self.config.tabs}
                for tab in imported.tabs:
                    if tab.id in existing_ids:
                        cloned_tab = tab.clone_with_new_ids()
                    else:
                        cloned_tab = tab
                    self.config.tabs.append(cloned_tab)
                    existing_ids.add(cloned_tab.id)
                    added_count += 1

                if dlg.should_update_profile:
                    if imported.player_name:
                        self.config.player_name = imported.player_name
                        self.name_edit.setText(imported.player_name)
                    if imported.player_static:
                        self.config.player_static = imported.player_static
                        self.static_edit.setText(imported.player_static)

                self.rebuild_tabs()
                self.save_current_config()
                QMessageBox.information(self, "Импорт завершён", f"Успешно добавлено {added_count} новых вкладок к существующим!")

    def reset_to_default(self):
        reply = QMessageBox.question(
            self,
            "Сброс настроек",
            "Вы уверены, что хотите сбросить настройки?\n"
            "Все вкладки и поля будут удалены.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.config = create_default_config()
            self.name_edit.setText(self.config.player_name)
            self.static_edit.setText(self.config.player_static)
            self.rebuild_tabs()
            self.save_current_config()
            self.status_bar.showMessage("Настройки сброшены. Создайте нужные вкладки через «Добавить вкладку».", 4000)
