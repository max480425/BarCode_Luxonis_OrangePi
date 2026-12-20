import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from PySide6.QtWidgets import QApplication

from src.barcode_engine import BarcodeItem, DetectionResult
from src.batch_manager import BatchManager
from src.camera_stream import CameraDeviceInfo, CameraWorker
from src.gui.main_window import MainWindow
from src.storage_manager import StorageManager
from src.system_monitor import SystemMonitor


def test_batch_manager_clear_history():
    mgr = BatchManager(confirmation_threshold=3)
    res = DetectionResult(
        barcodes=[BarcodeItem("5901234567893", "EAN13", [], [], (0, 0, 10, 10), True)],
        duration_ms=12.5,
        timestamp=time.time(),
    )
    mgr.process_detection(res)
    mgr.process_detection(res)
    assert len(mgr.history) == 2
    assert mgr.baseline_code == "5901234567893"

    mgr.clear_history()
    assert len(mgr.history) == 0, "clear_history() powinno wyczyścić historię Live Log"
    assert mgr.baseline_code == "5901234567893", "clear_history() nie powinno kasować wzorca partii"
    assert mgr.stats.total_frames_analyzed == 2
    print("[OK] BatchManager.clear_history() czyści Live Log bez naruszania wzorca partii.")


def test_batch_manager_auto_switch_after_10_identical_codes():
    mgr = BatchManager(confirmation_threshold=5, auto_switch_threshold=10)
    mgr.set_baseline("5901111111110", "EAN13")

    def _scan(code: str, fmt: str = "CODE128") -> DetectionResult:
        r = DetectionResult(
            barcodes=[BarcodeItem(code, fmt, [], [], (0, 0, 20, 20), False)],
            duration_ms=10.0,
            timestamp=time.time(),
        )
        mgr.process_detection(r)
        return r

    # 9 kolejnych innych kodów nie powinno jeszcze zmienić bazy
    for i in range(1, 10):
        r = _scan("5902222222220", "EAN13")
        assert mgr.baseline_code == "5901111111110"
        assert mgr.mismatch_consecutive_count == i
        assert r.barcodes[0].is_match is False
        assert mgr.last_auto_switched_code is None
        if i >= 5:
            assert mgr.batch_change_alarm is True

    # Przerwanie serii innym kodem resetuje licznik kandydata do 1
    _scan("5903333333330", "EAN13")
    assert mgr.baseline_code == "5901111111110"
    assert mgr.candidate_mismatch_code == "5903333333330"
    assert mgr.mismatch_consecutive_count == 1

    # 9 razy nowy kod 5904444444440 -> jeszcze nie zmienia, 10. raz -> automatycznie ustawia bazę!
    for _ in range(9):
        _scan("5904444444440", "CODE128")
        assert mgr.baseline_code == "5901111111110"

    r10 = _scan("5904444444440", "CODE128")
    assert mgr.baseline_code == "5904444444440"
    assert mgr.baseline_format == "CODE128"
    assert mgr.batch_change_alarm is False
    assert mgr.mismatch_consecutive_count == 0
    assert mgr.candidate_mismatch_code is None
    assert mgr.last_auto_switched_code == "5904444444440"
    assert r10.barcodes[0].is_match is True

    # Kolejny skan tego samego kodu jest już zwykłym dopasowaniem
    r11 = _scan("5904444444440", "CODE128")
    assert mgr.last_auto_switched_code is None
    assert r11.barcodes[0].is_match is True

    # Gdy auto_switch_threshold = 0, automatyczna zmiana jest wyłączona
    mgr.auto_switch_threshold = 0
    for _ in range(15):
        _scan("5905555555550", "EAN13")
    assert mgr.baseline_code == "5904444444440"
    assert mgr.batch_change_alarm is True
    print("[OK] BatchManager automatycznie zmienia kod bazowy po 10 takich samych wykrytych kodach.")


def test_system_monitor_metrics():
    mon = SystemMonitor(watch_path=".")
    stop_evt = threading.Event()

    def _dummy():
        stop_evt.wait(2.0)

    t = threading.Thread(target=_dummy, name="BarcodeWorker", daemon=True)
    t.start()
    try:
        time.sleep(0.15)
        snap = mon.collect()
        assert snap.cpu_count_logical >= 1
        assert 0.0 <= snap.cpu_system_percent <= 100.0
        assert snap.ram_total_mb > 0.0
        assert snap.process_ram_mb > 0.0
        assert snap.os_thread_count >= snap.python_thread_count >= 2
        assert snap.disk_total_gb > 0.0
        names = [ti.name for ti in snap.threads]
        assert "MainThread" in names
        assert "BarcodeWorker" in names
        print(
            f"[OK] SystemMonitor ({snap.backend_name}): CPU={snap.cpu_system_percent:.1f}%, "
            f"ProcRAM={snap.process_ram_mb:.1f} MB, OSThreads={snap.os_thread_count}"
        )
    finally:
        stop_evt.set()
        t.join(timeout=1.0)


def test_ui_clear_log_resource_monitor_and_widget_visibility():
    app = QApplication.instance() or QApplication(sys.argv)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "exposure_us": 10000,
            "iso": 100,
            "auto_exposure": False,
            "baseline_code": "5701598026926",
        })
        fake_cam = CameraDeviceInfo(
            device_type="opencv",
            device_id="opencv:0",
            name="Integrated Camera [USB #0]",
            index=0,
            is_available=True,
        )

        with patch("src.gui.main_window.enumerate_cameras", return_value=[fake_cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            win.resize(1420, 820)
            win.show()
            app.processEvents()

            # 1. Weryfikacja, że kontrolki nie są zgniecione pionowo
            cc = win.camera_controls
            for widget_name, w in [
                ("combo_cameras", cc.combo_cameras),
                ("btn_refresh_cameras", cc.btn_refresh_cameras),
                ("radio_manual", cc.radio_manual),
                ("radio_auto", cc.radio_auto),
                ("spin_exp", cc.spin_exp),
                ("spin_iso", cc.spin_iso),
                ("combo_interval", cc.combo_interval),
                ("btn_scan_now", cc.btn_scan_now),
                ("spin_x1", cc.spin_x1),
                ("btn_reset_roi", cc.btn_reset_roi),
                ("btn_clear_log", win.batch_panel.btn_clear_log),
                ("btn_system_monitor", win.batch_panel.btn_system_monitor),
            ]:
                assert w.height() >= 20, f"{widget_name} ma zbyt małą wysokość: {w.height()}"
                assert w.width() >= 40, f"{widget_name} ma zbyt małą szerokość: {w.width()}"

            for val, btn in cc._preset_buttons.items():
                assert btn.height() >= 22, f"Przycisk presetu {val} zgnieciony: h={btn.height()}"

            assert "Barcode Verification System" in win.windowTitle()
            assert "Save Snapshot" in win.batch_panel.btn_snapshot.text()
            assert "Resource Monitor" in win.batch_panel.btn_system_monitor.text()
            assert "Scan Now" in win.camera_controls.btn_scan_now.text()
            assert cc.usb_stream_container.isHidden() is False
            assert cc.combo_usb_stream.height() >= 20

            # 2. Weryfikacja natychmiastowego kasowania Live Log
            res = DetectionResult(
                barcodes=[BarcodeItem("5701598026926", "EAN13", [], [], (0, 0, 20, 20), True)],
                duration_ms=18.2,
                timestamp=time.time(),
            )
            win._on_detection_done(res, __import__("numpy").zeros((480, 640, 3), dtype="uint8"))
            app.processEvents()
            assert win.batch_panel.table.rowCount() == 1
            assert win.batch_panel.table.item(0, 3).text() == "MATCH"
            assert len(win.batch_manager.history) == 1

            win.batch_panel.btn_clear_log.click()
            app.processEvents()
            assert len(win.batch_manager.history) == 0, "Kliknięcie przycisku powinno od razu skasować Live Log"
            assert win.batch_panel.table.rowCount() == 0, "Tabela Live Log powinna być pusta po skasowaniu"

            # 3. Weryfikacja auto-zmiany kodu bazowego w MainWindow po 10 odczytach
            assert win.batch_panel.spin_auto_switch.value() == 10
            dummy_img = __import__("numpy").zeros((480, 640, 3), dtype="uint8")
            for idx in range(10):
                new_res = DetectionResult(
                    barcodes=[BarcodeItem("5909998887771", "EAN13", [], [], (0, 0, 20, 20), False)],
                    duration_ms=14.0,
                    timestamp=time.time(),
                    scan_id=idx + 10,
                )
                win._on_detection_done(new_res, dummy_img)
                app.processEvents()

            assert win.batch_manager.baseline_code == "5909998887771"
            assert "5909998887771" in win.batch_panel.lbl_batch_code.text()
            assert win.batch_panel.alarm_box.isVisible() is False

            # 4. Weryfikacja okna monitora zasobów (CPU / RAM / wątki)
            win.batch_panel.btn_system_monitor.click()
            app.processEvents()
            assert win.resource_monitor_window is not None
            assert win.resource_monitor_window.isVisible() is True
            assert "System Resources" in win.resource_monitor_window.windowTitle()
            assert win.resource_monitor_window.tbl_threads.rowCount() >= 1
            assert "MB" in win.resource_monitor_window.lbl_ram_proc.text()

            win.close()
            app.processEvents()
            assert win.resource_monitor_window.isVisible() is False

    print("[OK] Test GUI kasowania Live Log, auto-zmiany bazy (10x), monitora zasobów oraz wymiarów kontrolek zakończony pomyślnie.")


def test_usb_disconnect_clears_frame_stops_scanning_and_reconnects():
    """Weryfikuje czyszczenie zamrożonej klatki po odpięciu USB oraz automatyczne ponowne połączenie."""
    import numpy as np

    app = QApplication.instance() or QApplication(sys.argv)

    # 1. Test automatycznego ponownego połączenia w CameraWorker._run_opencv
    cam = CameraDeviceInfo("opencv", "opencv:0", "C922 Pro Stream Webcam [USB #0]", index=0)
    worker = CameraWorker(device_info=cam, auto_exposure=True)

    statuses = []
    frames_cnt = [0]
    worker.status_changed.connect(lambda conn, *_: statuses.append(conn))
    worker.frame_ready.connect(lambda *_: frames_cnt.__setitem__(0, frames_cnt[0] + 1))

    good_frame = np.full((480, 640, 3), 120, dtype=np.uint8)
    attempt_num = [0]

    class FakeCap:
        def __init__(self, attempt: int):
            self.attempt = attempt
            self.reads = 0
            self.released = False

        def isOpened(self):
            return not self.released

        def set(self, *_args):
            return True

        def get(self, prop):
            import cv2
            if prop == cv2.CAP_PROP_FRAME_WIDTH:
                return 640.0
            if prop == cv2.CAP_PROP_FRAME_HEIGHT:
                return 480.0
            return 0.0

        def read(self):
            self.reads += 1
            if self.attempt == 1:
                # 3 dobre klatki, a potem symulacja odpięcia kamery (zwraca False)
                if self.reads <= 3:
                    return True, good_frame
                return False, None
            # Po ponownym podpięciu dostarcza z powrotem klatki, po 2 zatrzymujemy test
            if self.reads <= 2:
                return True, good_frame
            worker._running = False
            return True, good_frame

        def release(self):
            self.released = True

    def fake_video_capture(*_args):
        attempt_num[0] += 1
        return FakeCap(attempt_num[0])

    with patch("src.camera_stream.sys.platform", "win32"), \
         patch("src.camera_stream.cv2.VideoCapture", side_effect=fake_video_capture), \
         patch.object(worker, "_sleep_interruptible", lambda _s: time.sleep(0.05)):
        worker._running = True
        worker._run_opencv()

    app.processEvents()
    assert attempt_num[0] >= 2, f"CameraWorker powinien podjąć ponowną próbę połączenia, prób={attempt_num[0]}"
    assert True in statuses and False in statuses, f"Oczekiwano sekwencji True -> False -> True, było: {statuses}"
    assert statuses.count(True) >= 2, f"Po ponownym podpięciu powinien ponownie wyemitować connected=True: {statuses}"
    assert frames_cnt[0] >= 4

    # 2. Test zmiany numeru /dev/videoN po hot-plugu na Linuksie
    cam_linux = CameraDeviceInfo(
        "opencv", "opencv:2", "C922 Pro Stream Webcam [USB #2]", index=2, device_path="/dev/video2"
    )
    worker_linux = CameraWorker(device_info=cam_linux)
    replugged_list = [
        CameraDeviceInfo(
            "opencv", "opencv:4", "C922 Pro Stream Webcam [USB #4]", index=4, device_path="/dev/video4"
        )
    ]
    with patch("src.camera_stream.sys.platform", "linux"), \
         patch("src.camera_stream._enumerate_linux_v4l2_cameras", return_value=replugged_list):
        resolved = worker_linux._resolve_opencv_target()
        assert resolved is not None
        assert resolved[0] == "/dev/video4" and resolved[1] == 4

    # 3. Test w MainWindow: po odpięciu znika zamrożony kadr i detekcja NIE skanuje starej klatki
    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "config.json")
        storage.save_config({"opc_ua_enabled": False, "detection_interval_s": 0.0})
        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            win._on_camera_status_changed(True, cam.name, "USB #0", "640×480")
            win._on_frame_ready(good_frame, good_frame)
            assert win._latest_4k_frame is not None
            assert win.video_widget._image is not None
            assert win.zoom_widget._image is not None

            # Symulacja odpięcia kamery
            win._on_camera_status_changed(False, cam.name, "USB #0", "Utracono sygnał")
            assert win._latest_4k_frame is None, "Po odłączeniu kamery ostatnia klatka musi zostać wyczyszczona"
            assert win.video_widget._image is None, "Podgląd wideo powinien zostać wyczyszczony"
            assert win.zoom_widget._image is None, "Podgląd Zoom 1:1 powinien zostać wyczyszczony"
            assert win._is_detecting is False

            # Wywołanie tyknięcia skanera nie powinno uruchamiać detekcji
            win._on_detection_tick()
            assert win._is_detecting is False

            # Ponowne podłączenie kamery przywraca strumień i możliwość skanowania
            win._on_camera_status_changed(True, cam.name, "USB #0", "640×480")
            win._on_frame_ready(good_frame, good_frame)
            assert win._latest_4k_frame is not None
            assert win.video_widget._image is not None

            win.close()
            app.processEvents()

    print("[OK] Test odpięcia/podpięcia kamery USB (czyszczenie klatki + auto-reconnect + zmiana /dev/videoN) zaliczony!")


def test_roi_and_settings_persist_immediately_without_close():
    """Weryfikuje, że zmiana ROI myszką lub polami X/Y zapisuje config.json od razu (nawet przed restartem bez close)."""
    app = QApplication.instance() or QApplication(sys.argv)
    cam = CameraDeviceInfo("opencv", "opencv:0", "Integrated Camera [USB #0]", index=0)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "data" / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "roi": [0.1, 0.2, 0.9, 0.8],
            "exposure_us": 5000,
            "auto_exposure": False,
        })

        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)

            # 1. Zmiana ROI myszką -> natychmiastowy zapis do config.json bez wywoływania win.close()
            win.video_widget.roi_changed.emit(0.15, 0.30, 0.75, 0.85)
            app.processEvents()

            loaded1 = storage.load_config()
            assert [round(v, 3) for v in loaded1["roi"]] == [0.15, 0.30, 0.75, 0.85], (
                f"ROI z myszki nie zapisało się od razu w config.json: {loaded1['roi']}"
            )

            # 2. Zmiana ROI z kontrolek numerycznych + ekspozycji -> zapis po krótkim debounce (<0.5s)
            win.camera_controls.spin_x1.setValue(25.0)
            win.camera_controls.set_exposure_us(2000)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                app.processEvents()
                loaded2 = storage.load_config()
                if round(loaded2["roi"][0], 3) == 0.25 and loaded2["exposure_us"] == 2000:
                    break
                time.sleep(0.03)

            loaded2 = storage.load_config()
            assert round(loaded2["roi"][0], 3) == 0.25, f"ROI ze spinboxa nie zapisało się: {loaded2['roi']}"
            assert loaded2["exposure_us"] == 2000, f"Ekspozycja nie zapisała się: {loaded2['exposure_us']}"

            win.close()
            app.processEvents()

    print("[OK] Zmiana ROI i parametrów zapisuje się natychmiast do config.json (odporne na twardy restart).")


def test_executor_reuse_preview_coalescing_and_usb_focus_persistence():
    """Weryfikuje trwałą pulę wątków, backpressure podglądu GUI oraz zapis focusa USB."""
    import numpy as np

    app = QApplication.instance() or QApplication(sys.argv)
    cam = CameraDeviceInfo("opencv", "opencv:0", "C922 Pro Stream Webcam [USB #0]", index=0)
    good_frame = np.full((720, 1280, 3), 120, dtype=np.uint8)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "data" / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "usb_autofocus": True,
            "usb_focus": 25,
        })

        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            assert win._detect_executor is not None
            assert win._snapshot_executor is not None

            # 1. Backpressure podglądu zapobiega kolejkowaniu klatek w GUI
            worker = win.camera_worker
            assert worker is not None
            assert worker._coalesce_preview is True
            assert worker._try_acquire_preview_slot() is True
            assert worker._try_acquire_preview_slot() is False, "Druga klatka przed obróbką w GUI powinna zostać zrzucona"
            worker.notify_preview_processed()
            assert worker._try_acquire_preview_slot() is True

            # _on_frame_ready automatycznie zwalnia slot w bloku finally
            win._on_camera_status_changed(True, cam.name, "USB #0", "1280×720")
            win._on_frame_ready(good_frame, good_frame)
            assert worker._try_acquire_preview_slot() is True
            worker.notify_preview_processed()

            # 2. Wielokrotne skany współdzielą pojedynczy trwały wątek BarcodeWorker
            counts_after_scan = []
            for _ in range(4):
                win._on_detection_tick()
                assert win._is_detecting is True
                deadline = time.monotonic() + 4.0
                while win._is_detecting and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.01)
                app.processEvents()
                assert win._is_detecting is False
                counts_after_scan.append(threading.active_count())

            barcode_threads = [t for t in threading.enumerate() if t.name.startswith("BarcodeWorker")]
            assert len(barcode_threads) == 1, f"Oczekiwano dokładnie 1 wątku puli, było: {len(barcode_threads)}"
            assert counts_after_scan[-1] <= counts_after_scan[0], (
                f"Wykryto przyrost wątków między kolejnymi skanami: {counts_after_scan}"
            )

            # 3. Kontrola Auto Focus / Focus USB i zapis do config.json
            win.camera_controls.chk_usb_autofocus.setChecked(False)
            win.camera_controls.spin_usb_focus.setValue(42)
            yuyv_idx = win.camera_controls.combo_usb_stream.findData("yuyv_5")
            assert yuyv_idx >= 0
            win.camera_controls.combo_usb_stream.setCurrentIndex(yuyv_idx)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                app.processEvents()
                loaded = storage.load_config()
                if loaded.get("usb_autofocus") is False and loaded.get("usb_focus") == 42 and loaded.get("usb_stream_mode") == "yuyv_5":
                    break
                time.sleep(0.03)

            loaded = storage.load_config()
            assert loaded["usb_autofocus"] is False
            assert loaded["usb_focus"] == 42
            assert loaded["usb_stream_mode"] == "yuyv_5"
            assert worker._pending_focus_update is True
            assert worker._new_usb_autofocus is False
            assert worker._new_usb_focus == 42
            assert worker._pending_stream_reopen is True
            assert worker._new_usb_stream_mode == "yuyv_5"

            win.close()
            app.processEvents()
            assert win._detect_executor is None
            assert win._snapshot_executor is None

    print("[OK] Pula wątków skanera, backpressure podglądu i sterowanie focusem USB działają poprawnie.")


def test_mainwindow_opc_exposure_captures_and_sysmon_sync():
    """Weryfikuje sterowanie ekspozycją i captures z OPC UA oraz synchronizację metryk CPU/RAM."""
    from unittest.mock import MagicMock

    app = QApplication.instance() or QApplication(sys.argv)
    cam = CameraDeviceInfo("opencv", "opencv:0", "C922 Pro Stream Webcam [USB #0]", index=0)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "data" / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "auto_exposure": True,
            "exposure_us": 20000,
            "auto_save_on_detection": False,
            "auto_save_mode": "interval",
        })

        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            mock_opc = MagicMock()
            win.opc_server = mock_opc

            # 1. Zdalne przełączenie na Manual i 5.0 ms (5000 µs) z OPC UA
            win._on_opc_camera_exposure_control(False, 5000)
            app.processEvents()
            assert win.camera_controls.auto_exp is False
            assert win.camera_controls.radio_manual.isChecked() is True
            assert win.camera_controls.exposure_us == 5000
            assert win.camera_controls.spin_exp.value() == 5000
            assert win.camera_worker._new_auto_exposure is False
            assert win.camera_worker._new_exposure_us == 5000
            loaded1 = storage.load_config()
            assert loaded1["auto_exposure"] is False
            assert loaded1["exposure_us"] == 5000

            # 2. Zdalne włączenie Captures w trybie detection_only
            win._on_opc_captures_control(True, True)
            app.processEvents()
            assert win._auto_save_active is True
            assert win._auto_save_mode == "detection_only"
            assert win.batch_panel.btn_autosave.isChecked() is True
            assert win.batch_panel.combo_autosave_mode.currentData() == "detection_only"
            loaded2 = storage.load_config()
            assert loaded2["auto_save_on_detection"] is True
            assert loaded2["auto_save_mode"] == "detection_only"
            assert mock_opc.update_captures_state.called

            # 3. Publikacja metryk CPU / RAM do OPC UA podczas odświeżenia monitora zasobów
            win._refresh_resource_monitor()
            assert mock_opc.update_system_metrics.called
            kw = mock_opc.update_system_metrics.call_args.kwargs
            assert kw["ram_total_mb"] > 0
            assert kw["process_ram_mb"] > 0
            assert kw["os_thread_count"] >= 1

            win.opc_server = None
            win.close()
            app.processEvents()

    print("[OK] Integracja MainWindow <-> OPC UA (ekspozycja ms, captures detection_only, CPU/RAM) zaliczona!")


def test_interval_switching_anti_stutter_and_ui_optimizations():
    """Weryfikuje odporność na przycinanie po przełączaniu interwałów 1/2/5 FPS i powrocie do 1s."""
    import numpy as np
    from PySide6.QtGui import QImage

    app = QApplication.instance() or QApplication(sys.argv)
    cam = CameraDeviceInfo("opencv", "opencv:0", "C922 Pro Stream Webcam [USB #0]", index=0)
    full_1080 = np.full((1080, 1920, 3), 120, dtype=np.uint8)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "data" / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 1.0,
            "auto_save_on_detection": False,
        })

        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            win.show()
            app.processEvents()

            # 1. Szybkie przełączanie między 1.0s, 0.5s, 0.2s i powrót do 1.0s
            for target_s in (0.5, 0.2, 0.5, 0.2, 1.0):
                for idx in range(win.camera_controls.combo_interval.count()):
                    if abs(win.camera_controls.combo_interval.itemData(idx) - target_s) < 0.05:
                        win.camera_controls.combo_interval.setCurrentIndex(idx)
                        break
                app.processEvents()

            assert win.detect_timer.interval() == 1000
            assert abs(win.video_widget._scan_interval_s - 1.0) < 1e-6
            assert win.barcode_engine.max_fallback_ms == 450.0
            win._apply_detection_interval(0.2)
            assert win.barcode_engine.max_fallback_ms == 180.0
            win._apply_detection_interval(1.0)
            assert win.barcode_engine.max_fallback_ms == 450.0

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                app.processEvents()
                if abs(storage.load_config().get("detection_interval_s", 0.0) - 1.0) < 1e-6:
                    break
                time.sleep(0.03)
            assert abs(storage.load_config()["detection_interval_s"] - 1.0) < 1e-6

            # 2. Pacing podglądu ~15 FPS i watchdog 2.0 s koalescencji (brak zalewania przy zawieszeniu < 2s)
            worker = win.camera_worker
            assert worker is not None
            emitted_previews = []
            worker.frame_ready.disconnect(win._on_frame_ready)
            worker.frame_ready.connect(lambda f, p: emitted_previews.append(p))

            last_mono = worker._emit_preview_if_ready(full_1080, 0.0)
            assert len(emitted_previews) == 1
            assert emitted_previews[0].shape[1] <= 960
            # Zbyt szybka kolejna klatka (< 66 ms) i brak potwierdzenia z GUI nie emituje duplikatu
            same_mono = worker._emit_preview_if_ready(full_1080, last_mono)
            assert same_mono == last_mono and len(emitted_previews) == 1
            # Nawet po upływie 0.5 s (< watchdog 2.0 s) slot pozostaje zablokowany dopóki GUI nie potwierdzi
            worker._preview_emitted_at = time.monotonic() - 0.5
            assert worker._try_acquire_preview_slot() is False
            worker.notify_preview_processed()
            worker.frame_ready.connect(win._on_frame_ready)

            # 3. VideoWidget: pre-skalowany Format_RGB32 + brak ponownego startu animacji po ciężkim skanie
            win.video_widget.update_frame(emitted_previews[0])
            app.processEvents()
            assert win.video_widget._image is not None
            assert win.video_widget._image.format() == QImage.Format.Format_RGB32
            assert win.video_widget._image.size() == win.video_widget._get_target_rect().size()

            win.video_widget.notify_scan_started()
            while win.video_widget._scan_line_progress >= 0.0:
                win.video_widget._on_anim_step()
            assert win.video_widget._anim_timer.isActive() is False
            win.video_widget.notify_scan_finished(DetectionResult(duration_ms=420.0, timestamp=time.time(), scan_id=1))
            assert win.video_widget._anim_timer.isActive() is False, (
                "Zakończenie wolnego skanu nie powinno uruchamiać drugiej pętli animacji"
            )

            # 4. BatchPanel pomija przebudowę tabeli QTableWidget, gdy historia się nie zmieniła
            with patch.object(win.batch_panel.table, "setRowCount", wraps=win.batch_panel.table.setRowCount) as spy_rows:
                win._on_detection_done(DetectionResult(duration_ms=40.0, timestamp=time.time(), scan_id=2), None)
                win._on_detection_done(DetectionResult(duration_ms=40.0, timestamp=time.time(), scan_id=3), None)
                assert spy_rows.call_count <= 1, f"Niepotrzebna przebudowa tabeli przy pustych skanach: {spy_rows.call_count}"

            # 5. Przy wyłączonym auto-zapisie detekcja kopiuje wyłącznie wycinek ROI (bez pełnej klatki 1080p/4K)
            win._latest_4k_frame = full_1080
            submitted = []
            with patch.object(win._detect_executor, "submit", side_effect=lambda fn, *a: submitted.append(a)):
                win._auto_save_active = False
                win._last_scan_was_heavy = False
                win._on_detection_tick()
                assert len(submitted) == 1
                assert submitted[0][0] is None and submitted[0][1] is not None
                win._is_detecting = False

                win._auto_save_active = True
                win._on_detection_tick()
                assert len(submitted) == 2
                assert submitted[1][0] is not None and submitted[1][1] is None
                win._is_detecting = False

            # 6. Asynchroniczny monitor zasobów w tle aktualizuje etykietę bez blokowania GUI
            win.batch_panel.lbl_sys_perf.setText("INIT")
            win._on_sys_monitor_tick()
            deadline_mon = time.monotonic() + 2.0
            while win.batch_panel.lbl_sys_perf.text() == "INIT" and time.monotonic() < deadline_mon:
                app.processEvents()
                time.sleep(0.02)
            assert "CPU:" in win.batch_panel.lbl_sys_perf.text()

            # 7. Lucky Imaging: spośród buforowanych klatek wybiera najostrzejszy wycinek ROI
            blurry_1080 = full_1080.copy()
            sharp_1080 = full_1080.copy()
            import cv2 as _cv2
            _cv2.rectangle(sharp_1080, (500, 400), (700, 520), (255, 255, 255), -1)
            for sx in range(520, 680, 10):
                _cv2.line(sharp_1080, (sx, 415), (sx, 505), (0, 0, 0), 3)
            blurry_1080[400:520, 500:700] = _cv2.GaussianBlur(sharp_1080[400:520, 500:700], (15, 15), 4.0)

            now_m = time.monotonic()
            worker._latest_frame_mutex.lock()
            worker._latest_full_frame = blurry_1080
            worker._recent_frames.clear()
            worker._recent_frames.append((now_m - 0.08, sharp_1080))
            worker._recent_frames.append((now_m - 0.02, blurry_1080))
            worker._latest_frame_mutex.unlock()
            win._latest_4k_frame = blurry_1080

            lucky_submitted = []
            with patch.object(win._detect_executor, "submit", side_effect=lambda fn, *a: lucky_submitted.append(a)):
                win._auto_save_active = False
                win._last_scan_was_heavy = False
                win._on_detection_tick()
                assert len(lucky_submitted) == 1
                chosen_roi = lucky_submitted[0][1][0]
                expected_roi, _ = win.barcode_engine.crop_roi(sharp_1080)
                assert win.barcode_engine.compute_raw_sharpness(chosen_roi) == win.barcode_engine.compute_raw_sharpness(expected_roi)
                win._is_detecting = False

            win.close()
            app.processEvents()
            assert win._monitor_executor is None

    print("[OK] Test odporności na przełączanie 1/2/5 FPS, backpressure podglądu i optymalizacji GUI zaliczony!")


def test_mainwindow_captures_overwrite_limit():
    """Weryfikuje automatyczne nadpisywanie najstarszych zdjęć po przekroczeniu limitu w trybie zbierania zdjęć."""
    from unittest.mock import MagicMock
    import numpy as np

    app = QApplication.instance() or QApplication(sys.argv)
    cam = CameraDeviceInfo("opencv", "opencv:0", "C922 Pro Stream Webcam [USB #0]", index=0)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        cap_dir = tp / "captures"
        cap_dir.mkdir(parents=True, exist_ok=True)

        # Wstępnie 4 stare pliki na dysku (ponad limit 3)
        for idx in range(1, 5):
            f = cap_dir / f"snap_20261201_00000{idx}_000_n00{idx}_exp1000us_iso100_interval_full.png"
            r = cap_dir / f"snap_20261201_00000{idx}_000_n00{idx}_exp1000us_iso100_interval_roi.png"
            f.write_bytes(b"old")
            r.write_bytes(b"oldroi")

        storage = StorageManager(output_dir=cap_dir, config_path=tp / "data" / "config.json", max_captures=3)
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "auto_save_on_detection": False,
            "auto_save_mode": "interval",
        })

        with patch("src.gui.main_window.enumerate_cameras", return_value=[cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            win = MainWindow(storage_manager=storage)
            mock_opc = MagicMock()
            win.opc_server = mock_opc
            assert "4/3" in win.batch_panel.lbl_capture_status.text()

            frame = np.zeros((240, 320, 3), dtype=np.uint8)
            win._latest_4k_frame = frame

            # Włączenie trybu Captures (detection_only) powinno przyciąć stary nadmiar do 3
            win.batch_panel.set_autosave_state(True, "detection_only", emit_signals=True)
            deadline = time.monotonic() + 2.0
            while storage.get_total_files_in_dir() > 3 and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            assert storage.get_total_files_in_dir() == 3
            assert "3/3" in win.batch_panel.lbl_capture_status.text()

            # Kolejne 4 zapisy w trybie interval utrzymują dokładnie 3 zdjęcia i nadpisują najstarsze
            win.batch_panel.set_autosave_state(True, "interval", emit_signals=True)
            for _ in range(4):
                prev_sess = storage.session_saved_count
                res = DetectionResult(barcodes=[], candidates=[], duration_ms=10.0, roi_crop=frame[20:100, 20:120].copy())
                win._on_detection_done(res, frame)
                d2 = time.monotonic() + 2.0
                while (storage.session_saved_count == prev_sess or win._is_saving_auto) and time.monotonic() < d2:
                    app.processEvents()
                    time.sleep(0.02)
                app.processEvents()

            assert storage.session_saved_count == 4
            assert storage.get_total_files_in_dir() == 3
            assert "3/3" in win.batch_panel.lbl_capture_status.text()
            assert mock_opc.update_captures_state.call_args.kwargs["total_files"] == 3

            win.opc_server = None
            win.close()
            app.processEvents()

    print("[OK] MainWindow automatycznie nadpisuje najstarsze zdjęcia po przekroczeniu limitu Captures.")


if __name__ == "__main__":
    test_batch_manager_clear_history()
    test_batch_manager_auto_switch_after_10_identical_codes()
    test_system_monitor_metrics()
    test_ui_clear_log_resource_monitor_and_widget_visibility()
    test_usb_disconnect_clears_frame_stops_scanning_and_reconnects()
    test_roi_and_settings_persist_immediately_without_close()
    test_executor_reuse_preview_coalescing_and_usb_focus_persistence()
    test_mainwindow_opc_exposure_captures_and_sysmon_sync()
    test_interval_switching_anti_stutter_and_ui_optimizations()
    test_mainwindow_captures_overwrite_limit()
    print("\n=== WSZYSTKIE NOWE TESTY UI I MONITORA ZASOBÓW ZAKOŃCZONE SUKCESEM! ===")
