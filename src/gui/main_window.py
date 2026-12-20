from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import time
from typing import List, Optional, Tuple
import numpy as np
from PySide6.QtCore import QTimer, Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent, QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)
from src.barcode_engine import BarcodeEngine, DetectionResult
from src.batch_manager import BatchManager
from src.camera_stream import CameraDeviceInfo, CameraWorker, enumerate_cameras
from src.gui.batch_panel import BatchPanel
from src.gui.camera_controls import CameraControls
from src.gui.system_monitor_dialog import ResourceMonitorWindow
from src.gui.video_widget import VideoWidget
from src.gui.zoom_widget import ZoomWidget
from src.opc_server import OpcUaServerThread
from src.storage_manager import DEFAULT_MAX_CAPTURES, StorageManager
from src.system_monitor import SystemMonitor

logger = logging.getLogger("main_window")


class MainWindow(QMainWindow):
    """
    Główne okno aplikacji do kalibracji i monitorowania kodów kreskowych na liniach produkcyjnych
    z obsługą przemysłowych kamer Luxonis OAK oraz kamer internetowych USB (np. Logitech C270).
    """
    _sig_detection_done = Signal(object, object)          # (DetectionResult, Optional[np.ndarray])
    _sig_snapshot_saved = Signal(str, int, int, str, str) # (filename, session_cnt, dir_cnt, time_str, tag)
    _sig_captures_pruned = Signal(int)                    # (dir_cnt)
    _sig_sys_metrics_ready = Signal(object, int)          # (SystemMetricsSnapshot, captures_dir_count)

    def __init__(self, storage_manager: StorageManager):
        super().__init__()
        if QApplication.instance() is not None:
            QApplication.setStyle("Fusion")
        self.storage_manager = storage_manager
        self.config = self.storage_manager.load_config()
        if not getattr(self.storage_manager, "_max_captures_explicit", False):
            self.storage_manager.set_max_captures(self.config.get("max_captures", DEFAULT_MAX_CAPTURES))

        self.setWindowTitle("Barcode Verification System — Luxonis OAK / USB WebCam")
        target_w, target_h = 1520, 920
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(1540, max(1160, avail.width() - 28))
            target_h = min(940, max(720, avail.height() - 42))
        self._initial_size = (target_w, target_h)
        self.resize(target_w, target_h)
        self._apply_dark_theme()

        # Inicjalizacja modułów logicznych
        initial_roi = tuple(self.config.get("roi", [0.1, 0.2, 0.9, 0.8]))
        self.barcode_engine = BarcodeEngine(roi_normalized=initial_roi)
        self.batch_manager = BatchManager(
            confirmation_threshold=self.config.get("confirmation_threshold", 5),
            auto_switch_threshold=self.config.get("auto_switch_threshold", 10),
        )

        if self.config.get("baseline_code"):
            self.batch_manager.set_baseline(self.config.get("baseline_code"))

        # Wykrywanie dostępnych kamer (Luxonis OAK oraz kamery USB)
        self.available_cameras: List[CameraDeviceInfo] = enumerate_cameras()
        saved_cam_id = self.config.get("camera_device_id", "")
        saved_cam_name = self.config.get("camera_name", "")
        self._current_device_info = self._resolve_initial_camera(saved_cam_id, saved_cam_name)

        # Stan klatek, analizy i zapisu
        self._latest_4k_frame: Optional[np.ndarray] = None
        self._latest_detection_result: Optional[DetectionResult] = None
        self._last_decode_ms: float = 0.0
        self._current_fps: float = 0.0
        self._last_resolution_str: str = "-"
        self._last_opc_status_str: str = "Initializing..."
        self._camera_connected: bool = False
        self._camera_disconnected: bool = False
        self._is_detecting: bool = False
        self._is_saving_auto: bool = False
        self._last_scan_finished_mono: float = 0.0
        self._last_scan_was_heavy: bool = False
        self._is_collecting_sys_metrics: bool = False
        self._cached_captures_dir_count: int = 0
        self._manual_zoom_norm: Optional[Tuple[float, float]] = None

        self._auto_save_active: bool = bool(self.config.get("auto_save_on_detection", False))
        self._auto_save_mode: str = str(self.config.get("auto_save_mode", "interval"))

        # Monitor zasobów systemowych (CPU, RAM, wątki)
        self.system_monitor = SystemMonitor(watch_path=self.storage_manager.output_dir)
        self.resource_monitor_window: Optional[ResourceMonitorWindow] = None

        # Trwałe jednowątkowe pule robocze eliminują narzut tworzenia wątków na każdym skanie
        self._detect_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="BarcodeWorker",
        )
        self._snapshot_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="SnapshotSaveWorker",
        )
        self._monitor_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="SysMonitorWorker",
        )

        # Utworzenie widżetów GUI
        self._init_ui()

        # Timer cyklicznej detekcji kodów
        self.detect_timer = QTimer(self)
        self.detect_timer.timeout.connect(self._on_detection_tick)

        # Timer opóźnionego zapisu konfiguracji (debounce dla suwaków/pól liczbowych)
        self._config_save_timer = QTimer(self)
        self._config_save_timer.setSingleShot(True)
        self._config_save_timer.setInterval(350)
        self._config_save_timer.timeout.connect(self._save_current_config)

        # Timer lekkiej telemetrii systemowej (CPU / RAM / wątki)
        self.sys_mon_timer = QTimer(self)
        self.sys_mon_timer.setInterval(1500)
        self.sys_mon_timer.timeout.connect(self._on_sys_monitor_tick)

        # Inicjalizacja i uruchomienie wątku aktywnej kamery
        self.camera_worker: Optional[CameraWorker] = None
        self._start_camera_worker(self._current_device_info)
        self._connect_signals()

        # Initial UI refresh
        total_in_dir = self.storage_manager.get_total_files_in_dir()
        self._cached_captures_dir_count = total_in_dir
        self.batch_panel.set_max_captures_hint(self.storage_manager.max_captures)
        self.batch_panel.update_capture_status(
            0, total_in_dir, "-", "none", max_captures=self.storage_manager.max_captures
        )
        self.video_widget.set_photo_collection_status(self._auto_save_active, self._auto_save_mode, 0)

        self._apply_detection_interval(self.config.get("detection_interval_s", 1.0))

        # Inicjalizacja i uruchomienie serwera OPC UA (Ignition 8.3)
        self.opc_enabled = bool(self.config.get("opc_ua_enabled", True))
        env_opc_host = os.environ.get("OPC_UA_HOST", "").strip()
        env_opc_port = os.environ.get("OPC_UA_PORT", "").strip()
        env_opc_path = os.environ.get("OPC_UA_ENDPOINT_PATH", "").strip()

        raw_opc_host = env_opc_host or self.config.get("opc_ua_host") or "192.168.4.25"
        self.opc_host = str(raw_opc_host).strip() or "192.168.4.25"

        raw_opc_port = env_opc_port or self.config.get("opc_ua_port", 4840)
        try:
            self.opc_port = int(raw_opc_port)
        except (TypeError, ValueError):
            self.opc_port = 4840

        raw_opc_path = env_opc_path or self.config.get("opc_ua_endpoint_path") or "/barcode/server"
        self.opc_endpoint_path = str(raw_opc_path).strip() or "/barcode/server"
        self.opc_server: Optional[OpcUaServerThread] = None

        if self.opc_enabled:
            self.opc_server = OpcUaServerThread(
                port=self.opc_port,
                endpoint_path=self.opc_endpoint_path,
                host=self.opc_host,
                parent=None,
            )
            self.opc_server.update_camera_settings(
                auto_exposure=bool(self.camera_controls.auto_exp),
                exposure_us=int(self.camera_controls.exposure_us),
            )
            self.opc_server.update_captures_state(
                enabled=self._auto_save_active,
                mode=self._auto_save_mode,
                saved_count=self.storage_manager.session_saved_count,
                total_files=total_in_dir,
            )
            self.opc_server.status_changed.connect(self._on_opc_status_changed)
            self.opc_server.reset_baseline_requested.connect(self._on_reset_baseline)
            self.opc_server.set_baseline_requested.connect(self._on_opc_set_baseline)
            self.opc_server.clear_alarm_requested.connect(self._on_clear_alarm)
            self.opc_server.camera_exposure_control_requested.connect(self._on_opc_camera_exposure_control)
            self.opc_server.captures_control_requested.connect(self._on_opc_captures_control)
            self.opc_server.start()
        else:
            self._last_opc_status_str = "Disabled in config"
            self.batch_panel.update_opc_status(False, "Disabled in config")

        self.sys_mon_timer.start()
        self._on_sys_monitor_tick()

    def _resolve_initial_camera(self, saved_id: str, saved_name: str = "") -> CameraDeviceInfo:
        """Dobiera początkową kamerę na podstawie konfiguracji lub dostępności urządzeń."""
        if not self.available_cameras:
            return CameraDeviceInfo("luxonis", "luxonis:auto", "Luxonis OAK-1", is_available=False)

        clean_saved = saved_name.split("[")[0].strip().lower() if saved_name else ""

        # 1. Dokładne dopasowanie ID + nazwy z config.json
        if saved_id:
            for dev in self.available_cameras:
                if dev.device_id == saved_id and (not clean_saved or clean_saved in dev.name.lower()):
                    return dev

        # 1b. Jeśli indeks portu USB uległ zmianie (np. po przepięciu lub przeniesieniu na Orange Pi), dopasuj po nazwie
        if clean_saved:
            for dev in self.available_cameras:
                if clean_saved in dev.name.lower():
                    return dev

        # 2. Jeśli podłączony jest fizycznie Luxonis, preferuj Luxonis
        for dev in self.available_cameras:
            if dev.device_type == "luxonis" and dev.is_available:
                return dev

        # 3. Jeśli podłączona jest kamera zewnętrzna USB (np. Logitech C922 Pro, C920, C270), wybierz ją
        for dev in self.available_cameras:
            if dev.device_type == "opencv":
                name_l = dev.name.lower()
                if any(k in name_l for k in ["c922", "c920", "c270", "c310", "brio", "logi", "stream webcam"]) or dev.index == 1:
                    return dev

        # 4. Dowolna podłączona kamera USB
        for dev in self.available_cameras:
            if dev.device_type == "opencv" and dev.is_available:
                return dev

        # 5. Jeśli zapisano ID bez nazwy lub kamera nie ma zgodnej nazwy, sprawdź samo saved_id
        if saved_id:
            for dev in self.available_cameras:
                if dev.device_id == saved_id:
                    return dev

        # 6. Pierwsze urządzenie z listy
        return self.available_cameras[0]

    def _start_camera_worker(self, device_info: CameraDeviceInfo) -> None:
        """Czyste zatrzymanie starego i uruchomienie nowego wątku kamery."""
        if self.camera_worker is not None:
            try:
                self.camera_worker.frame_ready.disconnect(self._on_frame_ready)
                self.camera_worker.status_changed.disconnect(self._on_camera_status_changed)
                self.camera_worker.fps_updated.disconnect(self._on_fps_updated)
                self.camera_worker.error_occurred.disconnect(self._on_camera_error)
            except Exception:
                pass
            self.camera_worker.stop()
            self.camera_worker.deleteLater()
            self.camera_worker = None

        self._current_device_info = device_info
        self._latest_4k_frame = None
        self._latest_detection_result = None
        self._camera_connected = False
        self._camera_disconnected = False
        self._current_fps = 0.0
        self._last_resolution_str = "-"
        if hasattr(self, "video_widget"):
            self.video_widget.clear_stream("")
        if hasattr(self, "zoom_widget"):
            self.zoom_widget.update_zoom_frame(None)

        initial_exp = self.config.get("exposure_us", 20000)
        initial_iso = self.config.get("iso", 100)
        initial_auto = self.config.get("auto_exposure", True)
        initial_usb_af = bool(self.config.get("usb_autofocus", True))
        initial_usb_focus = int(self.config.get("usb_focus", 0))
        initial_usb_stream_mode = str(self.config.get("usb_stream_mode", "mjpg_15"))

        self.camera_worker = CameraWorker(
            device_info=device_info,
            exposure_us=initial_exp,
            iso=initial_iso,
            auto_exposure=initial_auto,
            usb_autofocus=initial_usb_af,
            usb_focus=initial_usb_focus,
            usb_stream_mode=initial_usb_stream_mode,
            parent=None
        )
        self.camera_worker.set_preview_coalescing(True)
        self.camera_worker.frame_ready.connect(self._on_frame_ready)
        self.camera_worker.status_changed.connect(self._on_camera_status_changed)
        self.camera_worker.fps_updated.connect(self._on_fps_updated)
        self.camera_worker.error_occurred.connect(self._on_camera_error)
        self.camera_worker.start()

    def _apply_dark_theme(self) -> None:
        """Aplikuje profesjonalny ciemny motyw przemysłowy o wysokim kontraście."""
        app = QApplication.instance()
        if app is not None:
            pal = QPalette()
            pal.setColor(QPalette.ColorRole.Window, QColor("#141414"))
            pal.setColor(QPalette.ColorRole.WindowText, QColor("#e6edf3"))
            pal.setColor(QPalette.ColorRole.Base, QColor("#1c2026"))
            pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#222730"))
            pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#1f242c"))
            pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#e6edf3"))
            pal.setColor(QPalette.ColorRole.Text, QColor("#e6edf3"))
            pal.setColor(QPalette.ColorRole.Button, QColor("#252b34"))
            pal.setColor(QPalette.ColorRole.ButtonText, QColor("#e6edf3"))
            pal.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
            pal.setColor(QPalette.ColorRole.Highlight, QColor("#0088cc"))
            pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
            pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#6d7681"))
            pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#6d7681"))
            app.setPalette(pal)

        self.setStyleSheet("""
            QMainWindow {
                background-color: #141414;
                color: #e6edf3;
            }
            QWidget {
                color: #e6edf3;
                font-family: 'Segoe UI', Arial, sans-serif;
            }
            QGroupBox {
                border: 1px solid #353d49;
                border-radius: 6px;
                margin-top: 8px;
                font-weight: bold;
                font-size: 12px;
                padding-top: 7px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                color: #00ddff;
            }
            QPushButton {
                background-color: #252b34;
                border: 1px solid #455162;
                border-radius: 4px;
                padding: 4px 10px;
                min-height: 24px;
                color: #f0f4f8;
            }
            QPushButton:hover {
                background-color: #303946;
                border-color: #00bbee;
            }
            QPushButton:pressed {
                background-color: #181d24;
            }
            QPushButton:disabled {
                background-color: #1a1d22;
                border-color: #2b3038;
                color: #666e7a;
            }
            QRadioButton {
                spacing: 7px;
                color: #e8eef4;
                font-size: 12px;
                padding: 2px 0px;
            }
            QRadioButton::indicator {
                width: 15px;
                height: 15px;
                border-radius: 9px;
                border: 2px solid #8899aa;
                background-color: #1b2028;
            }
            QRadioButton::indicator:hover {
                border-color: #00ddff;
            }
            QRadioButton::indicator:checked {
                border: 2px solid #00ddff;
                background-color: qradialgradient(
                    cx: 0.5, cy: 0.5, radius: 0.5, fx: 0.5, fy: 0.5,
                    stop: 0 #00ddff, stop: 0.48 #00ddff,
                    stop: 0.56 #1b2028, stop: 1 #1b2028
                );
            }
            QCheckBox {
                spacing: 8px;
                color: #e8eef4;
                font-size: 12px;
                padding: 2px 0px;
            }
            QCheckBox::indicator {
                width: 15px;
                height: 15px;
                border-radius: 3px;
                border: 2px solid #8899aa;
                background-color: #1b2028;
            }
            QCheckBox::indicator:hover {
                border-color: #00ddff;
            }
            QCheckBox::indicator:checked {
                border: 2px solid #00ddff;
                background-color: qradialgradient(
                    cx: 0.5, cy: 0.5, radius: 0.55, fx: 0.5, fy: 0.5,
                    stop: 0 #00ddff, stop: 0.55 #00ddff,
                    stop: 0.62 #1b2028, stop: 1 #1b2028
                );
            }
            QSlider::groove:horizontal {
                height: 6px;
                background: #2b313a;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: #00aaee;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal:disabled {
                background: #3b424c;
            }
            QSlider::handle:horizontal {
                background: #ffffff;
                border: 1px solid #555555;
                width: 14px;
                margin-top: -4px;
                margin-bottom: -4px;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:disabled {
                background: #6b7280;
                border-color: #374151;
            }
            QSpinBox, QDoubleSpinBox, QComboBox {
                background-color: #1f242c;
                border: 1px solid #455162;
                border-radius: 4px;
                padding: 2px 6px;
                min-height: 24px;
                color: #ffffff;
            }
            QSpinBox::up-button, QDoubleSpinBox::up-button {
                subcontrol-origin: border;
                subcontrol-position: top right;
                width: 18px;
                border-left: 1px solid #3c4654;
                border-bottom: 1px solid #3c4654;
                background-color: #2a323d;
                border-top-right-radius: 3px;
            }
            QSpinBox::down-button, QDoubleSpinBox::down-button {
                subcontrol-origin: border;
                subcontrol-position: bottom right;
                width: 18px;
                border-left: 1px solid #3c4654;
                background-color: #2a323d;
                border-bottom-right-radius: 3px;
            }
            QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
            QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
                background-color: #364556;
            }
            QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
                width: 0px;
                height: 0px;
                border-left: 4px solid transparent;
                border-right: 4px solid transparent;
                border-bottom: 5px solid #e6edf3;
            }
            QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
                width: 0px;
                height: 0px;
                border-left: 4px solid transparent;
                border-right: 4px solid transparent;
                border-top: 5px solid #e6edf3;
            }
            QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {
                border-bottom-color: #5a6370;
            }
            QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {
                border-top-color: #5a6370;
            }
            QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover {
                border-color: #00aadd;
            }
            QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
                background-color: #171a20;
                border-color: #2c323c;
                color: #6d7681;
            }
            QComboBox QAbstractItemView {
                background-color: #1f242c;
                color: #f0f4f8;
                border: 1px solid #0088aa;
                selection-background-color: #0e4a66;
                selection-color: #ffffff;
            }
            QScrollArea {
                background-color: transparent;
                border: none;
            }
            QScrollBar:vertical {
                background: #16191e;
                width: 10px;
                margin: 0;
            }
            QScrollBar::handle:vertical {
                background: #38414e;
                border-radius: 4px;
                min-height: 24px;
            }
            QScrollBar::handle:vertical:hover {
                background: #0099cc;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QSplitter::handle {
                background-color: #252b34;
            }
            QSplitter::handle:hover {
                background-color: #00aadd;
            }
            QStatusBar {
                background-color: #0d0d0d;
                color: #cccccc;
                border-top: 1px solid #222222;
                font-weight: bold;
            }
        """)

    def _init_ui(self) -> None:
        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        main_layout = QHBoxLayout(central_widget)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        # Lewy / Centralny kontener: Podgląd wideo + (Zoom + Sterowanie kamerą) w pionowym QSplitter
        left_container = QWidget()
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)

        left_splitter = QSplitter(Qt.Orientation.Vertical)
        left_splitter.setChildrenCollapsible(False)
        left_splitter.setHandleWidth(5)

        # Główny widżet wideo
        self.video_widget = VideoWidget()
        self.video_widget.setMinimumSize(480, 250)
        rx1, ry1, rx2, ry2 = self.barcode_engine.roi_normalized
        self.video_widget.set_roi(rx1, ry1, rx2, ry2)
        left_splitter.addWidget(self.video_widget)

        # Dolny pasek lewej sekcji: Zoom 1:1 + Wybór i parametry kamery
        bottom_widget = QWidget()
        bottom_box = QHBoxLayout(bottom_widget)
        bottom_box.setContentsMargins(0, 4, 0, 0)
        bottom_box.setSpacing(8)

        self.zoom_widget = ZoomWidget()
        bottom_box.addWidget(self.zoom_widget, 0, Qt.AlignmentFlag.AlignVCenter)

        self.camera_controls = CameraControls(
            available_cameras=self.available_cameras,
            selected_camera_id=self._current_device_info.device_id,
            initial_exp_us=self.config.get("exposure_us", 20000),
            initial_iso=self.config.get("iso", 100),
            initial_auto_exp=self.config.get("auto_exposure", True),
            initial_usb_autofocus=bool(self.config.get("usb_autofocus", True)),
            initial_usb_focus=int(self.config.get("usb_focus", 0)),
            initial_usb_stream_mode=str(self.config.get("usb_stream_mode", "mjpg_15")),
            initial_interval_s=self.config.get("detection_interval_s", 1.0),
            initial_roi=self.barcode_engine.roi_normalized
        )
        bottom_box.addWidget(self.camera_controls, stretch=1)
        left_splitter.addWidget(bottom_widget)

        target_w, target_h = self._initial_size
        bottom_h = min(430, max(380, int(target_h * 0.48)))
        video_h = max(250, target_h - bottom_h - 60)
        left_splitter.setStretchFactor(0, 3)
        left_splitter.setStretchFactor(1, 2)
        left_splitter.setSizes([video_h, bottom_h])

        left_layout.addWidget(left_splitter)

        # Right panel: Batch, Live Log, and Captures
        self.batch_panel = BatchPanel(self.batch_manager)
        self.batch_panel.btn_autosave.setChecked(self._auto_save_active)
        self.batch_panel.set_autosave_mode(self._auto_save_mode)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)
        splitter.addWidget(left_container)
        splitter.addWidget(self.batch_panel)
        splitter.setStretchFactor(0, 7)
        splitter.setStretchFactor(1, 3)
        right_w = max(390, min(470, int(target_w * 0.30)))
        splitter.setSizes([max(760, target_w - right_w - 24), right_w])

        main_layout.addWidget(splitter)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage(f"Initializing camera: {self._current_device_info.name}...")

    def _connect_signals(self) -> None:
        # Internal async signals
        self._sig_detection_done.connect(self._on_detection_done)
        self._sig_snapshot_saved.connect(self._on_snapshot_saved_ui)
        self._sig_captures_pruned.connect(self._on_captures_pruned_ui)
        self._sig_sys_metrics_ready.connect(self._on_sys_metrics_ready)

        # Video widget signals (mouse ROI and Zoom 1:1 target)
        self.video_widget.roi_changed.connect(self._on_roi_changed_from_video)
        self.video_widget.zoom_point_changed.connect(self._on_zoom_point_changed)

        # Camera control signals
        self.camera_controls.camera_source_changed.connect(self._on_camera_source_changed)
        self.camera_controls.refresh_cameras_requested.connect(self._on_refresh_cameras)
        self.camera_controls.exposure_changed.connect(self._on_exposure_changed)
        self.camera_controls.usb_focus_changed.connect(self._on_usb_focus_changed)
        self.camera_controls.usb_stream_mode_changed.connect(self._on_usb_stream_mode_changed)
        self.camera_controls.interval_changed.connect(self._on_interval_changed)
        self.camera_controls.trigger_detection_requested.connect(self._on_detection_tick)
        self.camera_controls.roi_inputs_changed.connect(self._on_roi_changed_from_inputs)

        # Sygnały z panelu partii i zapisu
        self.batch_panel.reset_baseline_requested.connect(self._on_reset_baseline)
        self.batch_panel.accept_baseline_requested.connect(self._on_accept_baseline)
        self.batch_panel.clear_alarm_requested.connect(self._on_clear_alarm)
        self.batch_panel.clear_log_requested.connect(self._on_clear_log)
        self.batch_panel.open_system_monitor_requested.connect(self._on_open_system_monitor)
        self.batch_panel.snapshot_requested.connect(self._on_manual_snapshot)
        self.batch_panel.auto_save_toggled.connect(self._on_auto_save_toggled)
        self.batch_panel.auto_save_mode_changed.connect(self._on_auto_save_mode_changed)
        self.batch_panel.threshold_changed.connect(self._on_threshold_changed)
        self.batch_panel.auto_switch_threshold_changed.connect(self._on_auto_switch_threshold_changed)

    # =========================================================================
    # OBSŁUGA ZMIANY I ODŚWIEŻANIA KAMERY
    # =========================================================================
    @Slot(object)
    def _on_camera_source_changed(self, device_info: CameraDeviceInfo) -> None:
        """Przełączenie aktywnego źródła wideo na inne urządzenie."""
        if self._current_device_info and self._current_device_info.device_id == device_info.device_id:
            return
        logger.info("Switching camera source to: %s (%s)", device_info.name, device_info.device_id)
        self.status_bar.showMessage(f"Switching to camera: {device_info.name}...", 3000)
        self._start_camera_worker(device_info)
        if self.opc_server:
            self.opc_server.update_camera(device_info.name)
        self._save_current_config()

    @Slot()
    def _on_refresh_cameras(self) -> None:
        """Re-scans connected video devices."""
        logger.info("Refreshing connected cameras list...")
        self.available_cameras = enumerate_cameras()
        cur_id = self._current_device_info.device_id if self._current_device_info else None
        self.camera_controls.set_camera_list(self.available_cameras, selected_id=cur_id)
        self.status_bar.showMessage(f"Detected {len(self.available_cameras)} video device(s).", 3000)

    # =========================================================================
    # OPC UA SERVER HANDLING (IGNITION 8.3)
    # =========================================================================
    @Slot(bool, str)
    def _on_opc_status_changed(self, running: bool, endpoint_or_err: str) -> None:
        self._last_opc_status_str = f"Active ({endpoint_or_err})" if running else endpoint_or_err
        self.batch_panel.update_opc_status(running, endpoint_or_err)
        if running:
            self.status_bar.showMessage(f"OPC UA server active for Ignition ({endpoint_or_err})", 4000)
            if self.opc_server and self._current_device_info:
                self.opc_server.update_camera(self._current_device_info.name)
            self._sync_opc_batch_state()
            self._sync_opc_camera_settings()
            self._sync_opc_captures_state()
            self._refresh_resource_monitor()
        else:
            self.status_bar.showMessage(f"OPC UA server: {endpoint_or_err}", 3000)

    @Slot(str)
    def _on_opc_set_baseline(self, new_code: str) -> None:
        """Applies a new baseline barcode requested from Ignition."""
        logger.info("Received new baseline code from Ignition: %s", new_code)
        self.batch_manager.set_baseline(new_code)
        self.batch_panel.update_batch_display()
        self._sync_opc_batch_state()
        self._schedule_config_save(immediate=True)
        self.status_bar.showMessage(f"Ignition set new batch baseline: {new_code}", 4000)

    def _sync_opc_batch_state(self) -> None:
        """Synchronizacja aktualnego stanu partii do OPC UA."""
        if self.opc_server:
            st = self.batch_manager.stats
            self.opc_server.update_batch_state(
                baseline_code=self.batch_manager.baseline_code,
                alarm=self.batch_manager.batch_change_alarm,
                mismatch_streak=self.batch_manager.mismatch_consecutive_count,
                total_scans=st.total_frames_analyzed,
                matched=st.matched_codes_count,
                mismatched=st.mismatched_codes_count
            )

    def _sync_opc_camera_settings(self) -> None:
        """Synchronizuje bieżące ustawienia trybu i czasu ekspozycji kamery do OPC UA."""
        if self.opc_server:
            self.opc_server.update_camera_settings(
                auto_exposure=bool(self.camera_controls.auto_exp),
                exposure_us=int(self.camera_controls.exposure_us),
            )

    def _sync_opc_captures_state(
        self,
        saved_count: Optional[int] = None,
        total_files: Optional[int] = None,
    ) -> None:
        """Synchronizuje stan zbierania zdjęć oraz liczniki zapisanych plików do OPC UA."""
        if self.opc_server:
            sess = self.storage_manager.session_saved_count if saved_count is None else int(saved_count)
            total = self.storage_manager.get_total_files_in_dir() if total_files is None else int(total_files)
            self.opc_server.update_captures_state(
                enabled=self._auto_save_active,
                mode=self._auto_save_mode,
                saved_count=sess,
                total_files=total,
            )

    @Slot(bool, int)
    def _on_opc_camera_exposure_control(self, auto_exp: bool, exposure_us: int) -> None:
        """Aplikuje zmianę trybu (Auto/Manual) oraz czasu ekspozycji wysłaną z Ignition."""
        self.camera_controls.apply_exposure_from_external(auto_exp, exposure_us)
        applied_auto = bool(self.camera_controls.auto_exp)
        applied_us = int(self.camera_controls.exposure_us)
        iso_val = int(self.camera_controls.iso)
        if self.camera_worker:
            self.camera_worker.update_exposure(applied_us, iso_val, applied_auto)
        self._schedule_config_save(immediate=True)
        if applied_auto:
            self.status_bar.showMessage("Ignition switched camera to Auto Exposure", 3500)
        else:
            self.status_bar.showMessage(
                f"Ignition set manual exposure: {applied_us / 1000.0:.3f} ms ({applied_us} µs)",
                3500,
            )

    @Slot(bool, bool)
    def _on_opc_captures_control(self, enabled: bool, detected_only: bool) -> None:
        """Applies image captures enable/mode changes sent from Ignition."""
        prev_active = self._auto_save_active
        self._auto_save_active = bool(enabled)
        self._auto_save_mode = "detection_only" if detected_only else "interval"
        self.batch_panel.set_autosave_state(self._auto_save_active, self._auto_save_mode, emit_signals=False)
        sess_cnt = self.storage_manager.session_saved_count
        self.video_widget.set_photo_collection_status(self._auto_save_active, self._auto_save_mode, sess_cnt)
        self._sync_opc_captures_state(saved_count=sess_cnt)
        self._schedule_config_save(immediate=True)
        if self._auto_save_active:
            self._prune_captures_async_if_needed()
            mode_desc = "only when barcode detected" if self._auto_save_mode == "detection_only" else "every scanned frame"
            self.status_bar.showMessage(f"🔴 Ignition ENABLED Captures ({mode_desc}).", 4000)
            if not prev_active and self._latest_4k_frame is not None:
                self._on_detection_tick()
        else:
            self.status_bar.showMessage("⚪ Ignition DISABLED Captures.", 3500)

    # =========================================================================
    # CAPTURE & ZOOM 1:1 VIEW
    # =========================================================================
    def _determine_zoom_focus_px(self, frame_w: int, frame_h: int) -> Tuple[Optional[Tuple[int, int]], str]:
        """Determines the center point for Zoom 1:1 view."""
        if self._manual_zoom_norm is not None:
            nx, ny = self._manual_zoom_norm
            return (int(nx * frame_w), int(ny * frame_h)), "Manual target"

        if self._latest_detection_result is not None:
            if self._latest_detection_result.barcodes:
                b0 = self._latest_detection_result.barcodes[0]
                x1, y1, x2, y2 = b0.rect_full
                return ((x1 + x2) // 2, (y1 + y2) // 2), "Detected code"
            if self._latest_detection_result.candidates:
                c0 = self._latest_detection_result.candidates[0]
                x1, y1, x2, y2 = c0.rect_full
                return ((x1 + x2) // 2, (y1 + y2) // 2), "Barcode candidate"

        return None, "ROI Center"

    @Slot(object, object)
    def _on_frame_ready(self, full_frame: np.ndarray, preview_frame: np.ndarray) -> None:
        """Odbiór nowej klatki z kamery (wywoływany w głównym wątku GUI)."""
        sender = self.sender()
        worker_to_ack = sender if hasattr(sender, "notify_preview_processed") else self.camera_worker
        try:
            if sender is not None and sender is not self.camera_worker:
                return
            if sender is self.camera_worker and self._camera_disconnected:
                return

            self._camera_connected = True
            self._camera_disconnected = False
            self._latest_4k_frame = full_frame
            h, w = full_frame.shape[:2]
            self._last_resolution_str = f"{w}×{h}"
            self.video_widget.set_full_resolution(w, h)

            focus_px, target_lbl = self._determine_zoom_focus_px(w, h)
            zoom_crop, zoom_bounds = self.barcode_engine.get_zoom_crop_with_bounds(
                full_frame, zoom_w=360, zoom_h=240, focus_px=focus_px
            )
            self.zoom_widget.update_zoom_frame(zoom_crop, target_label=target_lbl)
            self.video_widget.set_zoom_bounds_4k(zoom_bounds, pinned=(self._manual_zoom_norm is not None))

            # Aktualizacja głównego podglądu
            self.video_widget.update_frame(preview_frame, self._latest_detection_result)
        finally:
            if worker_to_ack is not None and hasattr(worker_to_ack, "notify_preview_processed"):
                worker_to_ack.notify_preview_processed()

    @Slot(object)
    def _on_zoom_point_changed(self, norm_pt: Optional[Tuple[float, float]]) -> None:
        self._manual_zoom_norm = norm_pt
        if norm_pt is None:
            self.status_bar.showMessage("Zoom 1:1: Restored automatic tracking (code / candidate / ROI center).", 3000)
        else:
            self.status_bar.showMessage(
                f"Zoom 1:1: Manual inspection target set ({norm_pt[0]*100:.1f}%, {norm_pt[1]*100:.1f}%). Double RMB resets.",
                4000
            )

    @Slot(bool, str, str, str)
    def _on_camera_status_changed(self, connected: bool, name: str, id_or_mxid: str, extra_info: str) -> None:
        sender = self.sender()
        if sender is not None and sender is not self.camera_worker:
            return

        self._camera_connected = bool(connected)
        self._camera_disconnected = not bool(connected)
        self.batch_panel.update_hardware_status(connected, name, id_or_mxid, extra_info)

        if connected:
            if self._current_device_info and name:
                self._current_device_info.name = name
            if self.opc_server and name:
                self.opc_server.update_camera(name)
            self.status_bar.showMessage(f"Active camera: {name} ({extra_info}, ID: {id_or_mxid})")
        else:
            self._latest_4k_frame = None
            self._latest_detection_result = None
            self._current_fps = 0.0
            self._last_resolution_str = "-"
            self.video_widget.clear_stream(
                f"⚠ No signal from camera: {name}\n({extra_info}) — auto-reconnecting..."
            )
            self.zoom_widget.update_zoom_frame(None)
            self.batch_panel.update_performance(0.0, self._last_decode_ms)
            self.batch_panel.update_scanner_live_status("⏸ Camera disconnected — scanning paused", "idle")
            self.status_bar.showMessage(f"No signal from camera: {name} ({extra_info})")

    @Slot(float)
    def _on_fps_updated(self, fps: float) -> None:
        self._current_fps = fps
        self.batch_panel.update_performance(fps, self._last_decode_ms)

    @Slot(str)
    def _on_camera_error(self, err: str) -> None:
        self.status_bar.showMessage(f"Camera error: {err}", 5000)

    @Slot(float, float, float, float)
    def _on_roi_changed_from_video(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.barcode_engine.set_roi(x1, y1, x2, y2)
        self.camera_controls.update_roi_values(x1, y1, x2, y2)
        self._schedule_config_save(immediate=True)
        self.status_bar.showMessage(
            f"Updated ROI: [{x1*100:.1f}%, {y1*100:.1f}%] - [{x2*100:.1f}%, {y2*100:.1f}%]", 3000
        )

    @Slot(float, float, float, float)
    def _on_roi_changed_from_inputs(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.barcode_engine.set_roi(x1, y1, x2, y2)
        self.video_widget.set_roi(x1, y1, x2, y2)
        self._schedule_config_save(immediate=False)

    @Slot(int, int, bool)
    def _on_exposure_changed(self, exposure_us: int, iso: int, auto_exp: bool) -> None:
        if self.camera_worker:
            self.camera_worker.update_exposure(exposure_us, iso, auto_exp)
        self._sync_opc_camera_settings()
        self._schedule_config_save(immediate=False)
        if auto_exp:
            self.status_bar.showMessage("Switched camera to Auto Exposure (recommended for desk testing)", 3000)
        else:
            self.status_bar.showMessage(f"Set manual exposure: {exposure_us} µs, ISO/Gain {iso}", 3000)

    @Slot(bool, int)
    def _on_usb_focus_changed(self, autofocus: bool, focus_val: int) -> None:
        if self.camera_worker:
            self.camera_worker.update_usb_focus(autofocus, focus_val)
        self._schedule_config_save(immediate=False)
        if autofocus:
            self.status_bar.showMessage("Switched USB camera to Auto Focus", 3000)
        else:
            self.status_bar.showMessage(f"Locked USB camera focus (focus={focus_val})", 3000)

    @Slot(str)
    def _on_usb_stream_mode_changed(self, stream_mode: str) -> None:
        if self.camera_worker:
            self.camera_worker.update_usb_stream_mode(stream_mode)
        self._schedule_config_save(immediate=True)
        self.status_bar.showMessage(f"Switched USB stream mode to: {stream_mode}", 3000)

    @Slot(float)
    def _on_interval_changed(self, interval_s: float) -> None:
        self._apply_detection_interval(interval_s)
        self._schedule_config_save(immediate=False)

    @Slot(float)
    def _apply_detection_interval(self, interval_s: float) -> None:
        self.video_widget.set_scanner_schedule_info(interval_s)
        # Keep fallback budget responsive in 5 FPS (0.2s) mode so scans stay smooth
        self.barcode_engine.set_max_fallback_ms(180.0 if 0.0 < interval_s <= 0.3 else 450.0)
        if interval_s <= 0.0:
            self.detect_timer.stop()
            self.batch_panel.update_scanner_live_status("⏸ Auto-scan disabled (manual mode)", "idle")
            self.status_bar.showMessage("Auto-detection disabled (manual mode)", 3000)
        else:
            interval_ms = int(interval_s * 1000)
            self.detect_timer.start(interval_ms)
            self.status_bar.showMessage(f"Detection interval: every {interval_s:.1f} s", 3000)

    @Slot()
    def _on_detection_tick(self) -> None:
        """Periodic or manual trigger of sharpest-frame selection and barcode decoding."""
        if self._latest_4k_frame is None or self._is_detecting or self._detect_executor is None:
            return

        # Short cooldown only after unusually slow scans (> 200 ms) to prevent CPU/GIL saturation
        if (
            self.sender() is self.detect_timer
            and self._last_scan_was_heavy
            and (time.monotonic() - self._last_scan_finished_mono) < 0.12
        ):
            return

        self._is_detecting = True
        recent_frames: List[np.ndarray] = []
        if self.camera_worker is not None:
            recent_frames = self.camera_worker.get_recent_frames(max_age_s=0.25, max_count=4)
        if not recent_frames:
            recent_frames = [self._latest_4k_frame]

        if self._auto_save_active:
            best_frame, _, _ = self.barcode_engine.select_sharpest_frame(recent_frames)
            chosen_full = best_frame if best_frame is not None else self._latest_4k_frame
            frame_copy: Optional[np.ndarray] = chosen_full.copy()
            roi_payload: Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]] = None
        else:
            frame_copy = None
            roi_crop, roi_bounds, _ = self.barcode_engine.select_sharpest_roi_crop(recent_frames)
            if roi_crop is None:
                roi_crop, roi_bounds = self.barcode_engine.crop_roi(self._latest_4k_frame)
            roi_payload = (roi_crop, roi_bounds)

        self.video_widget.notify_scan_started()
        self.batch_panel.update_scanner_live_status("⏳ Analyzing frame (Wiener deconvolution + zxing)...", "scanning")

        try:
            self._detect_executor.submit(self._worker_detect_and_verify, frame_copy, roi_payload)
        except Exception as e:
            self._is_detecting = False
            self.video_widget.notify_scan_finished(DetectionResult())
            logger.error("Failed to submit frame analysis task: %s", e)

    def _worker_detect_and_verify(
        self,
        frame: Optional[np.ndarray],
        roi_payload: Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]] = None,
    ) -> None:
        """Barcode detection worker task."""
        try:
            if roi_payload is not None:
                result = self.barcode_engine.detect_roi(roi_payload[0], roi_payload[1])
            elif frame is not None:
                result = self.barcode_engine.detect(frame)
            else:
                result = DetectionResult()
            self._sig_detection_done.emit(result, frame)
        except Exception as e:
            logger.error("Barcode detection error: %s", e)
            self._sig_detection_done.emit(DetectionResult(), frame)

    @Slot(object, object)
    def _on_detection_done(self, result: DetectionResult, analyzed_frame: Optional[np.ndarray]) -> None:
        """Receives detection results in the main GUI thread."""
        self._is_detecting = False
        self._last_scan_finished_mono = time.monotonic()
        self._last_scan_was_heavy = (result.duration_ms > 200.0)
        if self._camera_disconnected:
            return
        self._latest_detection_result = result
        self._last_decode_ms = result.duration_ms

        alarm = self.batch_manager.process_detection(result)
        self.video_widget.notify_scan_finished(result)
        detected_codes = [b.text for b in result.barcodes]
        is_match = any(b.is_match for b in result.barcodes)

        if detected_codes:
            first_code = result.barcodes[0]
            fmt_str = first_code.format
            txt_str = first_code.text

            if self.batch_manager.last_auto_switched_code:
                switched = self.batch_manager.last_auto_switched_code
                scan_msg = (
                    f"🔄 New baseline (auto after {self.batch_manager.auto_switch_threshold}x): "
                    f"{switched} [{fmt_str}] ({result.duration_ms:.1f} ms)"
                )
                state_str = "found"
                self.status_bar.showMessage(
                    f"🔄 Automatically locked new baseline after {self.batch_manager.auto_switch_threshold} detections: {switched}",
                    5000,
                )
                self._save_current_config()
            elif self.batch_manager.batch_change_alarm:
                scan_msg = f"🚨 ALARM! Mismatched code detected: {txt_str} [{fmt_str}]"
                state_str = "candidate"
            elif is_match:
                scan_msg = f"✓ Batch match: {txt_str} [{fmt_str}] ({result.duration_ms:.1f} ms)"
                state_str = "found"
            else:
                scan_msg = f"Detected code: {txt_str} [{fmt_str}] ({result.duration_ms:.1f} ms)"
                state_str = "found"
        else:
            if result.candidates:
                c0 = result.candidates[0]
                hints = []
                if c0.brightness < 55:
                    hints.append(f"too dark: {c0.brightness:.0f}")
                if c0.sharpness < 60:
                    hints.append(f"sharpness: {c0.sharpness:.0f}")
                hint_str = f" ({', '.join(hints)})" if hints else ""
                scan_msg = f"🔍 Stripe structure detected, digits unreadable{hint_str}"
                state_str = "candidate"
            else:
                scan_msg = f"No barcode in ROI ({result.duration_ms:.1f} ms)"
                state_str = "idle"

        self.batch_panel.update_batch_display()
        self.batch_panel.update_performance(self._current_fps, self._last_decode_ms)
        self.batch_panel.update_scanner_live_status(scan_msg, state_str)

        # Publikacja wyników detekcji do serwera OPC UA (Ignition 8.3)
        if self.opc_server:
            first_text = detected_codes[0] if detected_codes else ""
            first_fmt = result.barcodes[0].format if result.barcodes else ""
            self.opc_server.publish_detection(
                code=first_text,
                format_str=first_fmt,
                is_match=is_match,
                duration_ms=result.duration_ms
            )
            self._sync_opc_batch_state()

        # Obsługa Trybu Zbierania Zdjęć (Captures)
        should_save = False
        save_tag = "auto"

        if self._auto_save_active:
            if self._auto_save_mode == "interval":
                should_save = True
                save_tag = "interval"
            elif self._auto_save_mode == "detection_only" and detected_codes:
                should_save = True
                save_tag = "detected"

        if should_save:
            full_to_save = analyzed_frame if analyzed_frame is not None else self._latest_4k_frame
            if full_to_save is not None:
                roi_crop = result.roi_crop if result.roi_crop is not None else full_to_save
                self._save_snapshot_async(full_to_save, roi_crop, tag=save_tag)

        # Zwolnij odniesienie do wycinka ROI po obsłudze podglądu i ewentualnego zapisu
        result.roi_crop = None

    def _save_snapshot_async(self, full_frame: np.ndarray, roi_crop: np.ndarray, tag: str) -> None:
        """Asynchroniczny zapis klatki i ROI do folderu captures/."""
        is_auto = tag in ("interval", "detected")
        if is_auto and self._is_saving_auto:
            return
        if self._snapshot_executor is None:
            return

        if is_auto:
            self._is_saving_auto = True

        frame_copy = full_frame.copy()
        crop_copy = roi_crop.copy()
        exp_us = int(self.camera_worker.exposure_us) if self.camera_worker else int(self.config.get("exposure_us", 20000))
        iso = int(self.camera_worker.iso) if self.camera_worker else int(self.config.get("iso", 100))

        def _worker():
            try:
                full_path, _ = self.storage_manager.save_snapshot(
                    frame_copy,
                    crop_copy,
                    exposure_us=exp_us,
                    iso=iso,
                    tag=tag
                )
                dir_cnt = self.storage_manager.get_total_files_in_dir()
                self._sig_snapshot_saved.emit(
                    full_path.name,
                    self.storage_manager.session_saved_count,
                    dir_cnt,
                    self.storage_manager.last_saved_time,
                    tag
                )
            except Exception as e:
                logger.exception("Błąd podczas zapisu snapshotu: %s", e)
            finally:
                if is_auto:
                    self._is_saving_auto = False

        try:
            self._snapshot_executor.submit(_worker)
        except Exception as e:
            if is_auto:
                self._is_saving_auto = False
            logger.error("Nie udało się zlecić zapisu snapshotu: %s", e)

    @Slot(str, int, int, str, str)
    def _on_snapshot_saved_ui(self, filename: str, sess_cnt: int, dir_cnt: int, time_str: str, tag: str) -> None:
        self._cached_captures_dir_count = dir_cnt
        self.batch_panel.update_capture_status(
            sess_cnt, dir_cnt, time_str, filename, max_captures=self.storage_manager.max_captures
        )
        self.video_widget.notify_snapshot_saved(filename, sess_cnt, tag)
        self._sync_opc_captures_state(saved_count=sess_cnt, total_files=dir_cnt)

        mode_str = "Manual" if tag == "manual" else ("Interval" if tag == "interval" else "Detected")
        self.status_bar.showMessage(f"💾 [{mode_str}] Saved snapshot #{sess_cnt}: {filename}", 4000)

    def _prune_captures_async_if_needed(self) -> None:
        """Trims pre-existing captures above max_captures in the background when captures mode is enabled."""
        if (
            self._snapshot_executor is None
            or self.storage_manager.max_captures <= 0
            or self._cached_captures_dir_count <= self.storage_manager.max_captures
        ):
            return

        def _prune_worker():
            try:
                removed = self.storage_manager.prune_excess_captures()
                if removed > 0:
                    dir_cnt = self.storage_manager.get_total_files_in_dir()
                    self._sig_captures_pruned.emit(dir_cnt)
            except Exception as e:
                logger.debug("Background captures rotation failed: %s", e)

        try:
            self._snapshot_executor.submit(_prune_worker)
        except Exception:
            pass

    @Slot(int)
    def _on_captures_pruned_ui(self, dir_cnt: int) -> None:
        self._cached_captures_dir_count = dir_cnt
        sess_cnt = self.storage_manager.session_saved_count
        self.batch_panel.update_capture_status(
            sess_cnt,
            dir_cnt,
            self.storage_manager.last_saved_time,
            self.storage_manager.last_saved_name,
            max_captures=self.storage_manager.max_captures,
        )
        self._sync_opc_captures_state(saved_count=sess_cnt, total_files=dir_cnt)

    @Slot()
    def _on_reset_baseline(self) -> None:
        self.batch_manager.reset_baseline()
        self.batch_panel.update_batch_display()
        self._sync_opc_batch_state()
        self._schedule_config_save(immediate=True)
        self.status_bar.showMessage("Baseline reset. Auto-Lock is waiting for the next decoded barcode.", 4000)

    @Slot()
    def _on_accept_baseline(self) -> None:
        self.batch_manager.accept_candidate_as_new_baseline()
        self.batch_panel.update_batch_display()
        self._sync_opc_batch_state()
        self._schedule_config_save(immediate=True)
        self.status_bar.showMessage(f"New batch baseline set: {self.batch_manager.baseline_code}", 4000)

    @Slot()
    def _on_clear_alarm(self) -> None:
        self.batch_manager.clear_alarm()
        self.batch_panel.update_batch_display()
        self._sync_opc_batch_state()
        self.status_bar.showMessage("Lithography change alarm silenced.", 3000)

    @Slot()
    def _on_clear_log(self) -> None:
        """Immediately clears the Live Log table history."""
        self.batch_manager.clear_history()
        self.batch_panel.update_batch_display()
        self.status_bar.showMessage("Cleared Live Log history.", 3000)

    @Slot()
    def _on_open_system_monitor(self) -> None:
        """Opens or raises the System Resource Monitor window."""
        if self.resource_monitor_window is None:
            self.resource_monitor_window = ResourceMonitorWindow(parent=None)
            self.resource_monitor_window.refresh_requested.connect(self._refresh_resource_monitor)
        self.resource_monitor_window.show()
        self.resource_monitor_window.raise_()
        self.resource_monitor_window.activateWindow()
        self._refresh_resource_monitor()

    def _collect_app_telemetry(self) -> dict:
        opc_status = self._last_opc_status_str
        if self.opc_server is not None and self.opc_server.isRunning():
            diag = self.opc_server.get_diagnostics()
            opc_status = (
                f"{opc_status} | HB: {diag['heartbeat']}, "
                f"clients: {diag['clients']}, subscriptions: {diag['subscriptions']}"
            )
        return {
            "camera_name": self._current_device_info.name if self._current_device_info else "-",
            "fps": self._current_fps,
            "resolution": self._last_resolution_str,
            "decode_ms": self._last_decode_ms,
            "total_scans": self.batch_manager.stats.total_frames_analyzed,
            "interval_s": self.camera_controls.interval_s,
            "opc_status": opc_status,
            "captures_count": self._cached_captures_dir_count,
        }

    def _apply_sys_metrics_snapshot(self, snap, captures_dir_count: Optional[int] = None) -> None:
        if captures_dir_count is not None:
            self._cached_captures_dir_count = int(captures_dir_count)
        self.batch_panel.update_system_summary(
            snap.cpu_system_percent,
            snap.process_ram_mb,
            snap.os_thread_count,
        )
        if self.opc_server:
            self.opc_server.update_system_metrics(
                cpu_system_percent=snap.cpu_system_percent,
                cpu_process_percent=snap.cpu_process_percent,
                ram_percent=snap.ram_percent,
                ram_used_mb=snap.ram_used_mb,
                ram_total_mb=snap.ram_total_mb,
                process_ram_mb=snap.process_ram_mb,
                cpu_temp_c=snap.cpu_temp_c,
                os_thread_count=snap.os_thread_count,
            )
        if self.resource_monitor_window is not None and self.resource_monitor_window.isVisible():
            self.resource_monitor_window.update_metrics(snap, app_info=self._collect_app_telemetry())

    @Slot()
    def _refresh_resource_monitor(self) -> None:
        snap = self.system_monitor.collect(
            extra_workers=[
                ("CameraWorker", self.camera_worker),
                ("OpcUaServerThread", self.opc_server),
            ]
        )
        dir_cnt = self.storage_manager.get_total_files_in_dir()
        self._apply_sys_metrics_snapshot(snap, captures_dir_count=dir_cnt)

    @Slot(object, int)
    def _on_sys_metrics_ready(self, snap, dir_cnt: int) -> None:
        self._is_collecting_sys_metrics = False
        self._apply_sys_metrics_snapshot(snap, captures_dir_count=dir_cnt)

    @Slot()
    def _on_sys_monitor_tick(self) -> None:
        if self._is_collecting_sys_metrics or self._monitor_executor is None:
            return
        self._is_collecting_sys_metrics = True
        cam_running = bool(self.camera_worker is not None and self.camera_worker.isRunning())
        opc_running = bool(self.opc_server is not None and self.opc_server.isRunning())
        extra_workers = [
            ("CameraWorker", type("_StatusProxy", (), {"isRunning": staticmethod(lambda: cam_running)})()),
            ("OpcUaServerThread", type("_StatusProxy", (), {"isRunning": staticmethod(lambda: opc_running)})()),
        ]

        def _collect_worker():
            try:
                snap = self.system_monitor.collect(extra_workers=extra_workers)
                dir_cnt = self.storage_manager.get_total_files_in_dir()
                self._sig_sys_metrics_ready.emit(snap, dir_cnt)
            except Exception as e:
                self._is_collecting_sys_metrics = False
                logger.debug("Błąd zbierania telemetrii systemowej w tle: %s", e)

        try:
            self._monitor_executor.submit(_collect_worker)
        except Exception:
            self._is_collecting_sys_metrics = False

    @Slot()
    def _on_manual_snapshot(self) -> None:
        """Immediately saves a full frame + ROI snapshot to disk."""
        if self._latest_4k_frame is None:
            QMessageBox.warning(self, "No Frame", "The camera has not delivered a frame to save yet.")
            return

        roi_crop, _ = self.barcode_engine.crop_roi(self._latest_4k_frame)
        self._save_snapshot_async(self._latest_4k_frame, roi_crop, tag="manual")

    @Slot(bool)
    def _on_auto_save_toggled(self, active: bool) -> None:
        self._auto_save_active = active
        sess_cnt = self.storage_manager.session_saved_count
        self.video_widget.set_photo_collection_status(self._auto_save_active, self._auto_save_mode, sess_cnt)
        self._sync_opc_captures_state(saved_count=sess_cnt)
        self._schedule_config_save(immediate=True)
        if active:
            self._prune_captures_async_if_needed()
            mode_desc = "every scanned frame" if self._auto_save_mode == "interval" else "only on barcode detection"
            self.status_bar.showMessage(f"🔴 Captures Mode ENABLED ({mode_desc}).", 4000)
            if self._latest_4k_frame is not None:
                self._on_detection_tick()
        else:
            self.status_bar.showMessage("⚪ Captures Mode DISABLED.", 3000)

    @Slot(str)
    def _on_auto_save_mode_changed(self, mode: str) -> None:
        self._auto_save_mode = mode
        sess_cnt = self.storage_manager.session_saved_count
        self.video_widget.set_photo_collection_status(self._auto_save_active, self._auto_save_mode, sess_cnt)
        self._sync_opc_captures_state(saved_count=sess_cnt)
        self._schedule_config_save(immediate=True)
        mode_desc = "every scanned frame (interval)" if mode == "interval" else "only when barcode detected"
        self.status_bar.showMessage(f"Changed auto-save condition: {mode_desc}", 3000)

    @Slot(int)
    def _on_threshold_changed(self, threshold: int) -> None:
        self.batch_manager.confirmation_threshold = threshold
        self._schedule_config_save(immediate=False)
        self.status_bar.showMessage(f"Lithography change alarm threshold: {threshold}", 3000)

    @Slot(int)
    def _on_auto_switch_threshold_changed(self, threshold: int) -> None:
        self.batch_manager.auto_switch_threshold = threshold
        self.batch_panel.update_batch_display()
        self._schedule_config_save(immediate=False)
        if threshold <= 0:
            self.status_bar.showMessage("Automatic baseline switch disabled.", 3000)
        else:
            self.status_bar.showMessage(
                f"Auto-switch baseline after {threshold} consecutive identical detections.", 3500
            )

    def _schedule_config_save(self, immediate: bool = False) -> None:
        """Zapisuje konfigurację natychmiast lub z krótkim opóźnieniem (debounce)."""
        if immediate:
            self._config_save_timer.stop()
            self._save_current_config()
        else:
            self._config_save_timer.start()

    def _save_current_config(self) -> None:
        """Zapisuje bieżącą konfigurację roboczą do pliku config.json."""
        if hasattr(self, "_config_save_timer") and self._config_save_timer.isActive():
            self._config_save_timer.stop()

        exp_us = int(self.camera_controls.exposure_us)
        iso = int(self.camera_controls.iso)
        auto_exp = bool(self.camera_controls.auto_exp)
        usb_autofocus = bool(self.camera_controls.usb_autofocus)
        usb_focus = int(self.camera_controls.usb_focus)
        usb_stream_mode = str(self.camera_controls.usb_stream_mode)

        cfg_to_save = {
            "camera_device_id": self._current_device_info.device_id if self._current_device_info else "",
            "camera_type": self._current_device_info.device_type if self._current_device_info else "",
            "camera_name": self._current_device_info.name if self._current_device_info else "",
            "roi": list(self.barcode_engine.roi_normalized),
            "exposure_us": exp_us,
            "iso": iso,
            "auto_exposure": auto_exp,
            "usb_autofocus": usb_autofocus,
            "usb_focus": usb_focus,
            "usb_stream_mode": usb_stream_mode,
            "detection_interval_s": self.camera_controls.interval_s,
            "confirmation_threshold": self.batch_manager.confirmation_threshold,
            "auto_switch_threshold": self.batch_manager.auto_switch_threshold,
            "auto_save_on_detection": self._auto_save_active,
            "auto_save_mode": self._auto_save_mode,
            "max_captures": int(self.storage_manager.max_captures),
            "baseline_code": self.batch_manager.baseline_code,
            "opc_ua_enabled": self.opc_enabled,
            "opc_ua_host": self.opc_host,
            "opc_ua_port": self.opc_port
        }
        self.storage_manager.save_config(cfg_to_save)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Zapis konfiguracji i czyste zatrzymanie wątków przed zamknięciem aplikacji."""
        logger.info("Zamykanie aplikacji — zapisywanie konfiguracji...")
        self._save_current_config()
        self.detect_timer.stop()
        self.sys_mon_timer.stop()
        if self.resource_monitor_window is not None:
            self.resource_monitor_window.close()
        if self.camera_worker:
            self.camera_worker.stop()
        if self._detect_executor is not None:
            self._detect_executor.shutdown(wait=True, cancel_futures=True)
            self._detect_executor = None
        if self._snapshot_executor is not None:
            self._snapshot_executor.shutdown(wait=True, cancel_futures=True)
            self._snapshot_executor = None
        if self._monitor_executor is not None:
            self._monitor_executor.shutdown(wait=True, cancel_futures=True)
            self._monitor_executor = None
        if self.opc_server:
            self.opc_server.stop()
        event.accept()
