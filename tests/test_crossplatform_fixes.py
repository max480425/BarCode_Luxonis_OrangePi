import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

import numpy as np
from PySide6.QtWidgets import QApplication

from src.barcode_engine import DetectionResult
from src.camera_stream import CameraDeviceInfo, CameraWorker
from src.gui.main_window import MainWindow
from src.network_utils import resolve_novnc_host_with_wait, select_novnc_bind_host, wait_until_bindable
from src.storage_manager import StorageManager


def test_storage_manager_nested_config_path():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg_path = tmp_path / "nested_data" / "config.json"
        cap_dir = tmp_path / "captures"
        storage = StorageManager(output_dir=cap_dir, config_path=cfg_path)
        assert cfg_path.parent.is_dir(), "Katalog nadrzędny config.json powinien zostać utworzony"

        storage.save_config({"exposure_us": 500, "opc_ua_port": 4840})
        loaded = storage.load_config()
        assert loaded["exposure_us"] == 500
        assert loaded["opc_ua_port"] == 4840
        assert loaded["opc_ua_host"] == "192.168.4.25"
        assert loaded["opc_ua_enabled"] is True
    print("[OK] StorageManager poprawnie obsługuje zagnieżdżoną ścieżkę config.json.")


def test_mainwindow_snapshot_and_scan_finished_fixes():
    app = QApplication.instance() or QApplication(sys.argv)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        storage = StorageManager(output_dir=tmp_path / "captures", config_path=tmp_path / "data" / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "exposure_us": 1200,
            "iso": 400,
            "auto_exposure": False,
        })

        fake_cam = CameraDeviceInfo(
            device_type="opencv",
            device_id="opencv:2",
            name="C922 Pro Stream Webcam [USB #2]",
            index=2,
            is_available=True,
            device_path="/dev/video2",
        )

        with patch("src.gui.main_window.enumerate_cameras", return_value=[fake_cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            window = MainWindow(storage_manager=storage)

            # 1. Test naprawy notify_scan_finished w _on_detection_done
            window.video_widget.notify_scan_started()
            assert window.video_widget._is_scanning_now is True

            dummy_frame = np.full((1080, 1920, 3), 128, dtype=np.uint8)
            det_res = DetectionResult(
                duration_ms=23.5,
                timestamp=time.time(),
                roi_brightness=128.0,
                roi_sharpness=85.0,
                scan_id=7,
            )
            window._on_detection_done(det_res, dummy_frame)
            assert window.video_widget._is_scanning_now is False, "notify_scan_finished powinno wyłączyć flagę _is_scanning_now"
            assert window.video_widget._last_scan_id == 7
            assert abs(window.video_widget._last_scan_ms - 23.5) < 0.01

            # 2. Test naprawy _save_snapshot_async + notify_snapshot_saved
            window._latest_4k_frame = dummy_frame
            window._on_manual_snapshot()

            deadline = time.monotonic() + 5.0
            while window.video_widget._saved_count_session < 1 and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()

            assert storage.session_saved_count == 1, "Snapshot powinien zostać zapisany na dysk"
            full_files = list((tmp_path / "captures").glob("*_full.png"))
            roi_files = list((tmp_path / "captures").glob("*_roi.png"))
            assert len(full_files) == 1 and len(roi_files) == 1
            assert "exp1200us_iso400_manual" in full_files[0].name
            assert window.video_widget._saved_count_session == 1
            assert "MANUAL" in window.video_widget._last_saved_toast_text

            # 3. Dynamic host and port in BatchPanel OPC UA status
            window.batch_panel.update_opc_status(True, "opc.tcp://0.0.0.0:4855/barcode/server")
            assert "4855" in window.batch_panel.lbl_opc_status.text()
            window.batch_panel.update_opc_status(True, "opc.tcp://192.168.4.25:4840/barcode/server")
            assert "192.168.4.25:4840" in window.batch_panel.lbl_opc_status.text()
            window.batch_panel.update_opc_status(False, "Waiting for 192.168.4.25:4840...")
            assert "192.168.4.25:4840" in window.batch_panel.lbl_opc_status.text()

            window.close()
            app.processEvents()

    print("[OK] MainWindow poprawnie wykonuje asynchroniczny snapshot i notify_scan_finished.")


def test_usb_stream_mode_and_uvc_controls():
    from unittest.mock import patch as _patch
    cam = CameraDeviceInfo("opencv", "opencv:2", "C922 Pro Stream Webcam [USB #2]", index=2, device_path="/dev/video2")
    worker = CameraWorker(device_info=cam, usb_stream_mode="mjpg_15")
    assert worker.usb_stream_mode == "mjpg_15"

    fake_cap = MagicMock()
    v4l2_calls = []
    with _patch("src.camera_stream.sys.platform", "linux"), \
         _patch("src.camera_stream._set_linux_v4l2_control", side_effect=lambda p, cid, v: v4l2_calls.append((p, cid, v)) or True):
        worker._apply_opencv_stream_settings(fake_cap, "/dev/video2")

    prop_calls = [c.args for c in fake_cap.set.call_args_list]
    import cv2
    assert (cv2.CAP_PROP_FPS, 15.0) in prop_calls
    assert (cv2.CAP_PROP_FRAME_WIDTH, 1920) in prop_calls
    assert (cv2.CAP_PROP_FRAME_HEIGHT, 1080) in prop_calls
    assert (cv2.CAP_PROP_BACKLIGHT, 0) in prop_calls
    assert ("/dev/video2", 0x009A0903, 0) in v4l2_calls, "Should disable exposure_auto_priority"
    assert ("/dev/video2", 0x0098091C, 0) in v4l2_calls, "Should disable backlight_compensation"

    worker.update_usb_stream_mode("yuyv_5")
    assert worker._pending_stream_reopen is True
    assert worker._new_usb_stream_mode == "yuyv_5"
    print("[OK] USB stream mode (15 FPS MJPG / 5 FPS YUYV) and V4L2 anti-blur controls work.")


def test_camera_resolution_migration_from_windows_config():
    app = QApplication.instance() or QApplication(sys.argv)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        storage = StorageManager(output_dir=tmp_path / "captures", config_path=tmp_path / "config.json")
        storage.save_config({
            "opc_ua_enabled": False,
            "detection_interval_s": 0.0,
            "camera_device_id": "opencv:0",
            "camera_name": "Integrated Camera [USB #0]",
        })

        opi_cams = [
            CameraDeviceInfo("luxonis", "luxonis:auto", "Luxonis OAK (Auto)", is_available=False),
            CameraDeviceInfo("opencv", "opencv:0", "rkisp_mainpath [USB #0]", index=0, device_path="/dev/video0"),
            CameraDeviceInfo("opencv", "opencv:2", "C922 Pro Stream Webcam [USB #2]", index=2, device_path="/dev/video2"),
        ]

        with patch("src.gui.main_window.enumerate_cameras", return_value=opi_cams), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None):
            window = MainWindow(storage_manager=storage)
            assert window._current_device_info.device_id == "opencv:2", (
                f"Powinien wybrać Logitech C922 zamiast obcego indeksu 0 z Windows, wybrano: {window._current_device_info}"
            )
            window.close()
            app.processEvents()

    print("[OK] Dobór kamery poprawnie ignoruje starą nazwę z Windows i wybiera C922.")


def test_linux_v4l2_exposure_calculation():
    cam = CameraDeviceInfo("opencv", "opencv:2", "C922 Pro Stream Webcam [USB #2]", index=2, device_path="/dev/video2")
    worker = CameraWorker(device_info=cam, exposure_us=10000, auto_exposure=False)
    fake_cap = MagicMock()

    with patch("src.camera_stream.sys.platform", "linux"):
        worker._apply_opencv_exposure(fake_cap)

    calls = [c.args for c in fake_cap.set.call_args_list]
    assert any(prop_val == 1.0 or prop_val == 1 for _, prop_val in calls)
    # 10000 us / 100 = 100 w jednostkach V4L2
    assert any(prop_val == 100.0 for _, prop_val in calls), f"Oczekiwano V4L2 exp=100.0, otrzymano: {calls}"

    fake_cap.reset_mock()
    with patch("src.camera_stream.sys.platform", "win32"):
        worker._apply_opencv_exposure(fake_cap)
    win_calls = [c.args for c in fake_cap.set.call_args_list]
    assert any(prop_val == -7.0 for _, prop_val in win_calls), f"Oczekiwano DirectShow exp=-7.0, otrzymano: {win_calls}"

    print("[OK] Sterowanie ekspozycją poprawnie rozróżnia V4L2 (Linux) i DirectShow (Windows).")


def test_opc_ua_host_configuration_and_env_override():
    app = QApplication.instance() or QApplication(sys.argv)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        storage = StorageManager(output_dir=tp / "captures", config_path=tp / "config.json")
        # Brak zapisanego opc_ua_host -> domyślnie 192.168.4.25
        storage.save_config({"detection_interval_s": 0.0})

        fake_cam = CameraDeviceInfo("opencv", "opencv:0", "Integrated Camera [USB #0]", index=0)

        with patch("src.gui.main_window.enumerate_cameras", return_value=[fake_cam]), \
             patch.object(CameraWorker, "start", return_value=None), \
             patch.object(CameraWorker, "stop", return_value=None), \
             patch("src.gui.main_window.OpcUaServerThread") as mock_opc_cls:
            mock_srv = MagicMock()
            mock_opc_cls.return_value = mock_srv
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OPC_UA_HOST", None)
                os.environ.pop("OPC_UA_PORT", None)
                win = MainWindow(storage_manager=storage)
                mock_opc_cls.assert_called_once_with(
                    port=4840,
                    endpoint_path="/barcode/server",
                    host="192.168.4.25",
                    parent=None,
                )
                assert win.opc_host == "192.168.4.25"
                win.close()
                app.processEvents()

            saved = storage.load_config()
            assert saved["opc_ua_host"] == "192.168.4.25"

            # Nadpisanie przez zmienne środowiskowe (np. z docker-compose.yml)
            mock_opc_cls.reset_mock()
            with patch.dict(os.environ, {"OPC_UA_HOST": "192.168.4.99", "OPC_UA_PORT": "4844"}):
                win2 = MainWindow(storage_manager=storage)
                mock_opc_cls.assert_called_once_with(
                    port=4844,
                    endpoint_path="/barcode/server",
                    host="192.168.4.99",
                    parent=None,
                )
                assert win2.opc_host == "192.168.4.99"
                assert win2.opc_port == 4844
                win2.close()
                app.processEvents()

    print("[OK] MainWindow poprawnie przekazuje opc_ua_host (domyślnie 192.168.4.25) i respektuje OPC_UA_HOST.")


def test_novnc_host_isolation_selection():
    # 1. Jawny adres 0.0.0.0 lub pusty -> nasłuch na wszystkich interfejsach
    assert select_novnc_bind_host("0.0.0.0", exclude_hosts=["192.168.4.25"]) is None
    assert select_novnc_bind_host("", exclude_hosts=["192.168.4.25"]) is None
    assert resolve_novnc_host_with_wait("0.0.0.0", exclude_hosts=["192.168.4.25"]) == ""

    # 2. Jawny adres pierwszego portu
    assert select_novnc_bind_host("192.168.1.50", exclude_hosts=["192.168.4.25"]) == "192.168.1.50"

    # 3. Tryb auto na Orange Pi: omija lo, docker0 i port OPC UA (192.168.4.25), wybiera 1. port przewodowy
    # nawet jeśli Wi-Fi ma trasę domyślną
    addrs = [
        ("lo", "127.0.0.1"),
        ("docker0", "172.17.0.1"),
        ("enP3p49s0", "192.168.4.25"),
        ("enP4p65s0", "192.168.50.10"),
        ("wlan0", "192.168.0.88"),
    ]
    chosen = select_novnc_bind_host(
        "auto",
        exclude_hosts=["192.168.4.25"],
        iface_addrs=addrs,
        default_route_metrics={"wlan0": 600},
        operstates={"enP4p65s0": "up", "enP3p49s0": "up", "wlan0": "up"},
    )
    assert chosen == "192.168.50.10", f"Oczekiwano IP pierwszego portu Ethernet, wybrano: {chosen}"

    # 3b. wait_until_bindable: 127.0.0.1 działa od razu, brakujący adres zwraca False po limicie, zajęty port zwraca False od razu
    import socket as _sock
    assert wait_until_bindable("127.0.0.1", 5909, poll_interval_s=0.05, max_wait_s=0.5) is True
    assert wait_until_bindable("192.0.2.25", 5909, poll_interval_s=0.05, max_wait_s=0.15) is False

    occupied = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    try:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occ_port = occupied.getsockname()[1]
        t0 = time.monotonic()
        assert wait_until_bindable("127.0.0.1", occ_port, poll_interval_s=0.5, max_wait_s=2.0) is False
        assert time.monotonic() - t0 < 0.5, "Zajęty port (EADDRINUSE) powinien zwrócić False natychmiast"
    finally:
        occupied.close()

    # 4. Gdy w systemie jest wyłącznie port OPC UA (192.168.4.25), tryb auto nie może wystawić noVNC na 192.168.4.25
    only_opc = [("lo", "127.0.0.1"), ("eth1", "192.168.4.25")]
    assert select_novnc_bind_host(
        "auto",
        exclude_hosts=["192.168.4.25"],
        iface_addrs=only_opc,
        default_route_metrics={},
        operstates={"eth1": "up"},
    ) is None

    with patch("src.network_utils.select_novnc_bind_host", return_value=None):
        assert resolve_novnc_host_with_wait("auto", exclude_hosts=["192.168.4.25"], wait_seconds=0.0) == "127.0.0.1"

    print("[OK] Wybór adresu noVNC poprawnie omija drugi port OPC UA (192.168.4.25).")


def test_host_timezone_override():
    from src.app import configure_host_timezone

    with tempfile.TemporaryDirectory() as tmp:
        fake_lt = Path(tmp) / "localtime"
        fake_lt.write_bytes(b"TZif2")

        with patch.dict(os.environ, {"TZ": ":/etc/localtime"}, clear=False):
            configure_host_timezone(localtime_path=str(fake_lt))
            assert "TZ" not in os.environ

        with patch.dict(os.environ, {"TZ": "Europe/Warsaw"}, clear=False):
            configure_host_timezone(localtime_path=str(fake_lt))
            assert os.environ.get("TZ") == "Europe/Warsaw"

    print("[OK] Konfiguracja strefy czasowej z hosta (/etc/localtime) działa poprawnie.")


if __name__ == "__main__":
    test_storage_manager_nested_config_path()
    test_mainwindow_snapshot_and_scan_finished_fixes()
    test_camera_resolution_migration_from_windows_config()
    test_linux_v4l2_exposure_calculation()
    test_opc_ua_host_configuration_and_env_override()
    test_novnc_host_isolation_selection()
    test_host_timezone_override()
    test_usb_stream_mode_and_uvc_controls()
    print("\n=== WSZYSTKIE TESTY NAPRAW I PRZENOŚNOŚCI ZAKOŃCZONE SUKCESEM! ===")
