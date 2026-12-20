from __future__ import annotations

from collections import deque
import logging
import math
import os
import re
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Deque, List, Optional, Tuple
import cv2
import depthai as dai
import numpy as np
from PySide6.QtCore import QMutex, QObject, QThread, Signal

logger = logging.getLogger("camera_stream")

USB_STREAM_MODES = {
    "mjpg_15": ("MJPG", 1920, 1080, 15),
    "mjpg_30": ("MJPG", 1920, 1080, 30),
    "yuyv_5": ("YUYV", 1920, 1080, 5),
}


def normalize_usb_stream_mode(mode: str) -> str:
    """Normalizes USB stream mode identifier with safe fallback to mjpg_15."""
    val = str(mode or "").strip().lower()
    return val if val in USB_STREAM_MODES else "mjpg_15"


def _set_linux_v4l2_control(device_path: str, ctrl_id: int, value: int) -> bool:
    """Sets a V4L2 control via VIDIOC_S_CTRL ioctl without spawning subprocesses."""
    if not sys.platform.startswith("linux") or not device_path or not device_path.startswith("/dev/"):
        return False
    import fcntl

    VIDIOC_S_CTRL = 0xC008561C
    fd = None
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
        buf = bytearray(struct.pack("Ii", int(ctrl_id), int(value)))
        fcntl.ioctl(fd, VIDIOC_S_CTRL, buf)
        return True
    except OSError as e:
        logger.debug("V4L2 control 0x%x=%d unavailable on %s: %s", ctrl_id, value, device_path, e)
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


@dataclass
class CameraDeviceInfo:
    """Informacje o wykrytym urządzeniu wideo (Luxonis lub USB UVC)."""
    device_type: str      # 'luxonis' lub 'opencv'
    device_id: str        # np. 'luxonis:auto', 'opencv:1'
    name: str             # Czytelna nazwa dla interfejsu użytkownika
    index: int = 0        # Indeks urządzenia dla OpenCV cv2.VideoCapture
    mxid: str = ""        # Identyfikator MxID dla modułów Luxonis
    is_available: bool = True
    device_path: str = ""  # Ścieżka urządzenia w Linuksie, np. '/dev/video0'


def _enumerate_linux_v4l2_cameras() -> List[CameraDeviceInfo]:
    """
    Bezpośrednie wykrywanie kamer V4L2 w Linuksie przez /dev/video* oraz ioctl VIDIOC_QUERYCAP.
    Odfiltrowuje węzły metadanych UVC oraz sprzętowe kodeki VPU/ISP (np. RK3588 hantro/rkvdec),
    zwracając wyłącznie rzeczywiste urządzenia przechwytujące obraz (V4L2_CAP_VIDEO_CAPTURE).
    """
    import fcntl

    VIDIOC_QUERYCAP = 0x80685600
    V4L2_CAP_VIDEO_CAPTURE = 0x00000001
    V4L2_CAP_DEVICE_CAPS = 0x80000000

    uvc_devices: List[CameraDeviceInfo] = []
    other_devices: List[CameraDeviceInfo] = []

    video_nodes = sorted(
        Path("/dev").glob("video[0-9]*"),
        key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 9999
    )

    for node in video_nodes:
        idx_str = node.name[5:]
        if not idx_str.isdigit():
            continue
        idx = int(idx_str)
        dev_path = str(node)

        fd = None
        try:
            fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
            buf = bytearray(104)
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf)
            driver_b, card_b, _bus_b, _ver, caps, dev_caps = struct.unpack("16s32s32sIII", buf[:92])
            eff_caps = dev_caps if (caps & V4L2_CAP_DEVICE_CAPS) else caps

            if not (eff_caps & V4L2_CAP_VIDEO_CAPTURE):
                continue

            driver = driver_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            card = card_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip() or f"USB Camera #{idx}"

            info = CameraDeviceInfo(
                device_type="opencv",
                device_id=f"opencv:{idx}",
                name=f"{card} [USB #{idx}]",
                index=idx,
                is_available=True,
                device_path=dev_path
            )
            if driver == "uvcvideo":
                uvc_devices.append(info)
            else:
                other_devices.append(info)
        except OSError as e:
            logger.debug("Pominięto węzeł %s podczas skanowania V4L2: %s", dev_path, e)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    return uvc_devices + other_devices


def enumerate_cameras() -> List[CameraDeviceInfo]:
    """
    Wykrywa wszystkie podłączone kamery:
    1. Kamery Luxonis OAK (przez DepthAI)
    2. Standardowe kamery USB / UVC (Logitech C922/C270, kamery wbudowane przez V4L2 na Linuksie lub Qt/DirectShow na Windows)
    """
    devices: List[CameraDeviceInfo] = []

    # 1. Wykrywanie kamer Luxonis OAK
    try:
        lux_devices = dai.Device.getAllAvailableDevices()
        if lux_devices:
            for dev in lux_devices:
                name_str = dev.name or "OAK-1"
                short_mxid = dev.deviceId[:8] if dev.deviceId else "OAK"
                devices.append(CameraDeviceInfo(
                    device_type="luxonis",
                    device_id=f"luxonis:{dev.deviceId}",
                    name=f"Luxonis {name_str} ({short_mxid})",
                    mxid=dev.deviceId,
                    is_available=True
                ))
        else:
            # Add Luxonis Auto-Connect fallback even if no OAK device is currently attached
            devices.append(CameraDeviceInfo(
                device_type="luxonis",
                device_id="luxonis:auto",
                name="Luxonis OAK (DepthAI — Auto-Connect)",
                is_available=False
            ))
    except Exception as e:
        logger.warning("Luxonis DepthAI device discovery error: %s", e)
        devices.append(CameraDeviceInfo(
            device_type="luxonis",
            device_id="luxonis:auto",
            name="Luxonis OAK (DepthAI — Auto-Connect)",
            is_available=False
        ))

    # 2. Detect USB UVC cameras
    if sys.platform.startswith("linux"):
        v4l2_cams = _enumerate_linux_v4l2_cameras()
        if v4l2_cams:
            devices.extend(v4l2_cams)
            return devices

    try:
        from PySide6.QtMultimedia import QMediaDevices
        qt_devices = QMediaDevices.videoInputs()
        for idx, dev in enumerate(qt_devices):
            desc = dev.description().strip() or f"USB Camera #{idx}"
            dev_idx = idx
            dev_path = ""
            if sys.platform.startswith("linux"):
                raw_id = bytes(dev.id()).decode("utf-8", errors="ignore").strip()
                m = re.match(r"^/dev/video(\d+)$", raw_id)
                if m:
                    dev_idx = int(m.group(1))
                    dev_path = raw_id
            devices.append(CameraDeviceInfo(
                device_type="opencv",
                device_id=f"opencv:{dev_idx}",
                name=f"{desc} [USB #{dev_idx}]",
                index=dev_idx,
                is_available=True,
                device_path=dev_path
            ))
    except Exception as e:
        logger.warning("QMediaDevices discovery error (%s), probing OpenCV indices...", e)
        backend = cv2.CAP_DSHOW if sys.platform == "win32" else (cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY)
        for idx in range(4):
            cap = cv2.VideoCapture(idx, backend)
            if cap.isOpened():
                devices.append(CameraDeviceInfo(
                    device_type="opencv",
                    device_id=f"opencv:{idx}",
                    name=f"USB Camera #{idx}",
                    index=idx,
                    is_available=True,
                    device_path=f"/dev/video{idx}" if sys.platform.startswith("linux") else ""
                ))
                cap.release()

    return devices


class CameraWorker(QThread):
    """
    Uniwersalny wątek roboczy akwizycji wideo obsługujący:
    - Przemysłowe kamery Luxonis OAK (DepthAI v3 API, matryca IMX378 12MP/4K)
    - Kamery internetowe USB UVC (np. Logitech C270, C310, C920, DirectShow/OpenCV)
    """
    # Sygnały do komunikacji z wątkiem głównym GUI
    frame_ready = Signal(object, object)          # (full_frame, preview_scaled_frame)
    status_changed = Signal(bool, str, str, str)  # (connected, model_name, device_id, backend_info)
    fps_updated = Signal(float)                    # Bieżący FPS kamery
    error_occurred = Signal(str)                  # Komunikat o błędzie

    def __init__(
        self,
        device_info: Optional[CameraDeviceInfo] = None,
        camera_type: str = "luxonis",
        device_index: int = 0,
        device_name: str = "",
        exposure_us: int = 20000,
        iso: int = 100,
        auto_exposure: bool = True,
        usb_autofocus: bool = True,
        usb_focus: int = 0,
        usb_stream_mode: str = "mjpg_15",
        parent: Optional[QObject] = None
    ) -> None:
        super().__init__(parent)
        if device_info is not None:
            self.device_info = device_info
            self.camera_type = device_info.device_type
            self.device_index = device_info.index
            self.device_name = device_info.name
        else:
            self.camera_type = camera_type
            self.device_index = device_index
            self.device_name = device_name or ("Luxonis OAK" if camera_type == "luxonis" else f"USB Camera #{device_index}")
            self.device_info = CameraDeviceInfo(
                device_type=camera_type,
                device_id=f"{camera_type}:{device_index}",
                name=self.device_name,
                index=device_index
            )

        self.exposure_us = exposure_us
        self.iso = iso
        self.auto_exposure = auto_exposure
        self.usb_autofocus = bool(usb_autofocus)
        self.usb_focus = max(0, min(255, int(usb_focus)))
        self.usb_stream_mode = normalize_usb_stream_mode(usb_stream_mode)

        self._running = False
        self._mutex = QMutex()

        # Pending parameter updates from GUI
        self._pending_exposure_update = False
        self._new_exposure_us = exposure_us
        self._new_iso = iso
        self._new_auto_exposure = auto_exposure
        self._pending_focus_update = False
        self._new_usb_autofocus = self.usb_autofocus
        self._new_usb_focus = self.usb_focus
        self._pending_stream_reopen = False
        self._new_usb_stream_mode = self.usb_stream_mode

        # Preview coalescing (prevents Qt event queue buildup on high FPS)
        self._preview_mutex = QMutex()
        self._coalesce_preview = False
        self._preview_in_flight = False
        self._preview_in_flight_count = 0
        self._preview_emitted_at = 0.0
        self._preview_min_interval_s = 1.0 / 15.0  # Smooth GUI preview max ~15 FPS; detector keeps full camera FPS

        # Latest frame and ring buffer of recent frames for sharpest-frame selection
        self._latest_full_frame: Optional[np.ndarray] = None
        self._recent_frames: Deque[Tuple[float, np.ndarray]] = deque(maxlen=4)
        self._latest_frame_mutex = QMutex()

        # OpenCV handle for clean release on stop()
        self._cap: Optional[cv2.VideoCapture] = None

        # Luxonis resources
        self._pipeline: Optional[dai.Pipeline] = None
        self._device: Optional[dai.Device] = None

    def get_latest_frame(self) -> Optional[np.ndarray]:
        """Thread-safe copy of the most recent full frame."""
        self._latest_frame_mutex.lock()
        try:
            if self._latest_full_frame is not None:
                return self._latest_full_frame.copy()
            return None
        finally:
            self._latest_frame_mutex.unlock()

    def get_recent_frames(self, max_age_s: float = 0.25, max_count: int = 4) -> List[np.ndarray]:
        """
        Returns references to recent frames within `max_age_s` (oldest -> newest)
        for sharpest-frame selection without copying full frames prematurely.
        Falls back to the latest frame if all buffered frames are older than `max_age_s`.
        """
        now_mono = time.monotonic()
        self._latest_frame_mutex.lock()
        try:
            fresh = [frm for ts, frm in self._recent_frames if (now_mono - ts) <= max_age_s]
            if not fresh and self._latest_full_frame is not None:
                fresh = [self._latest_full_frame]
            if max_count > 0 and len(fresh) > max_count:
                fresh = fresh[-max_count:]
            return fresh
        finally:
            self._latest_frame_mutex.unlock()

    def _clear_latest_frame(self) -> None:
        """Clears cached frames after camera disconnect."""
        self._latest_frame_mutex.lock()
        try:
            self._latest_full_frame = None
            self._recent_frames.clear()
        finally:
            self._latest_frame_mutex.unlock()

    def _sleep_interruptible(self, seconds: float) -> None:
        """Usypia wątek w krótkich krokach, aby stop() przerywał oczekiwanie natychmiast."""
        deadline = time.monotonic() + max(0.0, seconds)
        while self._running and time.monotonic() < deadline:
            time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))

    def set_preview_coalescing(self, enabled: bool) -> None:
        """Włącza tryb zrzucania nadmiarowych klatek podglądu, gdy wątek GUI jeszcze przetwarza poprzednią."""
        self._preview_mutex.lock()
        self._coalesce_preview = bool(enabled)
        self._preview_in_flight = False
        self._preview_in_flight_count = 0
        self._preview_mutex.unlock()

    def notify_preview_processed(self) -> None:
        """Potwierdza zakończenie przetwarzania klatki podglądu w wątku GUI."""
        self._preview_mutex.lock()
        if self._preview_in_flight_count > 0:
            self._preview_in_flight_count -= 1
        self._preview_in_flight = (self._preview_in_flight_count > 0)
        self._preview_mutex.unlock()

    def _try_acquire_preview_slot(self) -> bool:
        """Zwraca True, jeśli wolno wyemitować kolejną klatkę podglądu do kolejki zdarzeń GUI."""
        self._preview_mutex.lock()
        try:
            if not self._coalesce_preview:
                return True
            now_mono = time.monotonic()
            # Watchdog 2.0 s chroni przed zablokowaniem przy ukrytym widżecie,
            # nie zrywając koalescencji podczas krótkich zawieszeń GUI/X11 (< 2.0 s).
            if self._preview_in_flight_count > 0 and (now_mono - self._preview_emitted_at) < 2.0:
                return False
            self._preview_in_flight_count = min(2, self._preview_in_flight_count + 1)
            self._preview_in_flight = True
            self._preview_emitted_at = now_mono
            return True
        finally:
            self._preview_mutex.unlock()

    def _emit_preview_if_ready(self, full_frame: np.ndarray, last_preview_mono: float) -> float:
        """Emituje klatkę podglądu z ograniczeniem do ~15 FPS i poszanowaniem backpressure GUI."""
        now_mono = time.monotonic()
        if self._coalesce_preview and (now_mono - last_preview_mono) < self._preview_min_interval_s:
            return last_preview_mono
        if not self._try_acquire_preview_slot():
            return last_preview_mono

        fh, fw = full_frame.shape[:2]
        if fw > 960:
            prev_w = 960
            prev_h = int(round(prev_w * (fh / float(fw))))
            preview_frame = cv2.resize(full_frame, (prev_w, prev_h), interpolation=cv2.INTER_LINEAR)
        else:
            preview_frame = full_frame.copy()

        self.frame_ready.emit(full_frame, preview_frame)
        return now_mono

    def update_exposure(self, exposure_us: int, iso: int, auto_exposure: bool = False) -> None:
        """Asynchroniczne zlecenie aktualizacji parametrów naświetlania kamery."""
        self._mutex.lock()
        self._new_exposure_us = exposure_us
        self._new_iso = iso
        self._new_auto_exposure = auto_exposure
        self._pending_exposure_update = True
        self._mutex.unlock()

    def update_usb_focus(self, autofocus: bool, focus_val: int) -> None:
        """Asynchronously requests USB autofocus or manual focus update."""
        self._mutex.lock()
        self._new_usb_autofocus = bool(autofocus)
        self._new_usb_focus = max(0, min(255, int(focus_val)))
        self._pending_focus_update = True
        self._mutex.unlock()

    def update_usb_stream_mode(self, stream_mode: str) -> None:
        """Asynchronously switches USB stream format/FPS and reopens VideoCapture."""
        norm = normalize_usb_stream_mode(stream_mode)
        self._mutex.lock()
        self._new_usb_stream_mode = norm
        self._pending_stream_reopen = True
        self._mutex.unlock()

    def stop(self) -> None:
        """Bezpieczne zatrzymanie wątku akwizycji."""
        self._running = False
        self.wait(4000)

    def run(self) -> None:
        self._running = True
        if self.camera_type == "opencv":
            self._run_opencv()
        else:
            self._run_luxonis()

    # =========================================================================
    # POTOK: KAMERA USB UVC (np. Logitech C922 / C270, DirectShow / V4L2)
    # =========================================================================
    def _apply_opencv_stream_settings(self, cap: cv2.VideoCapture, device_path: str = "") -> None:
        """Configures FOURCC, resolution, FPS, low-latency buffer, and UVC motion-friendly controls."""
        fourcc_str, req_w, req_h, req_fps = USB_STREAM_MODES[normalize_usb_stream_mode(self.usb_stream_mode)]
        is_linux = sys.platform.startswith("linux")

        try:
            if is_linux:
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc_str))
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            elif fourcc_str == "MJPG":
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            else:
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"YUY2"))
        except Exception:
            pass

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, req_w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, req_h)
        try:
            cap.set(cv2.CAP_PROP_FPS, float(req_fps))
        except Exception:
            pass

        # Disable backlight compensation and V4L2 dynamic framerate (prevents C922 from dropping FPS and adding motion blur)
        try:
            cap.set(cv2.CAP_PROP_BACKLIGHT, 0)
        except Exception:
            pass

        if is_linux and device_path:
            # V4L2_CID_EXPOSURE_AUTO_PRIORITY = 0x009a0903, V4L2_CID_BACKLIGHT_COMPENSATION = 0x0098091c
            _set_linux_v4l2_control(device_path, 0x009A0903, 0)
            _set_linux_v4l2_control(device_path, 0x0098091C, 0)

        logger.info(
            "USB stream configured [%s]: mode=%s (%s %dx%d @ %d FPS)",
            self.device_name, self.usb_stream_mode, fourcc_str, req_w, req_h, req_fps
        )

    def _apply_opencv_exposure(self, cap: cv2.VideoCapture) -> None:
        """Controls USB camera exposure and gain (DirectShow / V4L2)."""
        try:
            if sys.platform.startswith("linux"):
                if self.auto_exposure:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3)
                    logger.info("USB V4L2 [%s]: Auto Exposure ENABLED", self.device_name)
                else:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
                    v4l2_exp = max(1, round(self.exposure_us / 100.0))
                    cap.set(cv2.CAP_PROP_EXPOSURE, float(v4l2_exp))
                    gain_val = max(0, min(255, int(round((self.iso - 100) / 1500.0 * 255.0))))
                    cap.set(cv2.CAP_PROP_GAIN, float(gain_val))
                    logger.info(
                        "USB V4L2 [%s]: Manual Exp=%d us -> CAP_PROP_EXPOSURE=%d, Gain=%d",
                        self.device_name, self.exposure_us, v4l2_exp, gain_val
                    )
            else:
                if self.auto_exposure:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3)
                    logger.info("USB [%s]: Auto Exposure ENABLED", self.device_name)
                else:
                    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
                    sec = max(1e-6, self.exposure_us / 1_000_000.0)
                    exp_val = max(-13, min(-1, round(math.log2(sec))))
                    cap.set(cv2.CAP_PROP_EXPOSURE, float(exp_val))
                    gain_val = max(0, min(255, int(round((self.iso - 100) / 1500.0 * 255.0))))
                    cap.set(cv2.CAP_PROP_GAIN, float(gain_val))
                    logger.info(
                        "USB [%s]: Manual Exp=%d us -> CAP_PROP_EXPOSURE=%.1f, Gain=%d",
                        self.device_name, self.exposure_us, exp_val, gain_val
                    )
        except Exception as e:
            logger.debug("USB exposure control unsupported by driver: %s", e)

    def _apply_opencv_focus(self, cap: cv2.VideoCapture) -> None:
        """Controls USB camera autofocus or manual lens focus (e.g., Logitech C922)."""
        try:
            if self.usb_autofocus:
                cap.set(cv2.CAP_PROP_AUTOFOCUS, 1)
                logger.info("USB [%s]: Auto Focus ENABLED", self.device_name)
            else:
                cap.set(cv2.CAP_PROP_AUTOFOCUS, 0)
                cap.set(cv2.CAP_PROP_FOCUS, float(self.usb_focus))
                logger.info("USB [%s]: Manual Focus=%d (Autofocus DISABLED)", self.device_name, self.usb_focus)
        except Exception as e:
            logger.debug("USB focus control unsupported by driver: %s", e)

    def _resolve_opencv_target(self) -> Optional[Tuple[object, int, str]]:
        """
        Resolves the current USB camera target on Linux (tracks hot-plug /dev/videoN renumbering by V4L2 card name).
        """
        if not sys.platform.startswith("linux"):
            return (self.device_index, self.device_index, self.device_name)

        base_name = self.device_name.split("[")[0].strip().lower()
        is_generic = not base_name or base_name.startswith("usb camera") or base_name.startswith("kamera usb")
        v4l2_cams = _enumerate_linux_v4l2_cameras()

        wanted_path = self.device_info.device_path or f"/dev/video{self.device_index}"
        for cam in v4l2_cams:
            if cam.device_path == wanted_path:
                cam_base = cam.name.split("[")[0].strip().lower()
                if is_generic or base_name == cam_base:
                    return (cam.device_path, cam.index, cam.name)

        if not is_generic:
            for cam in v4l2_cams:
                cam_base = cam.name.split("[")[0].strip().lower()
                if base_name == cam_base or base_name in cam_base:
                    self.device_info.device_path = cam.device_path
                    self.device_info.index = cam.index
                    self.device_info.device_id = cam.device_id
                    self.device_info.name = cam.name
                    self.device_index = cam.index
                    self.device_name = cam.name
                    logger.info(
                        "USB camera re-enumerated on new node: %s (%s)",
                        cam.name, cam.device_path
                    )
                    return (cam.device_path, cam.index, cam.name)
            return None

        if os.path.exists(wanted_path):
            return (wanted_path, self.device_index, self.device_name)
        return None

    def _run_opencv(self) -> None:
        is_linux = sys.platform.startswith("linux")
        logger.info("Starting OpenCV capture loop (auto-reconnect) for: %s...", self.device_name)

        while self._running:
            resolved = self._resolve_opencv_target()
            if resolved is None:
                self._clear_latest_frame()
                self.fps_updated.emit(0.0)
                self.status_changed.emit(
                    False,
                    self.device_name,
                    f"USB #{self.device_index}",
                    "Disconnected — waiting for reconnection"
                )
                self._sleep_interruptible(1.5)
                continue

            target, active_idx, active_name = resolved
            target_path = str(target) if isinstance(target, str) else ""
            logger.info("Opening USB camera: %s (target=%s)...", active_name, target)

            if is_linux:
                self._cap = cv2.VideoCapture(target, cv2.CAP_V4L2)
                if not self._cap.isOpened():
                    logger.warning("Failed to open with CAP_V4L2 backend, trying default backend...")
                    self._cap = cv2.VideoCapture(target)
            elif sys.platform == "win32":
                self._cap = cv2.VideoCapture(active_idx, cv2.CAP_DSHOW)
                if not self._cap.isOpened():
                    logger.warning("Failed to open with CAP_DSHOW backend, trying default backend...")
                    self._cap = cv2.VideoCapture(active_idx)
            else:
                self._cap = cv2.VideoCapture(active_idx)

            cap = self._cap
            if not cap.isOpened():
                try:
                    cap.release()
                except Exception:
                    pass
                self._cap = None
                self._clear_latest_frame()
                self.fps_updated.emit(0.0)
                logger.warning("Cannot open USB camera: %s (%s) — retrying in 1.5 s.", active_name, target)
                self.status_changed.emit(False, active_name, f"USB #{active_idx}", "Waiting for camera...")
                self._sleep_interruptible(1.5)
                continue

            self._apply_opencv_stream_settings(cap, target_path)

            actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

            # Apply initial exposure & focus
            self._apply_opencv_exposure(cap)
            self._apply_opencv_focus(cap)

            fps_start = time.monotonic()
            fps_counter = 0
            last_preview_mono = 0.0
            first_frame_seen = False
            consecutive_failures = 0
            fail_started_at: Optional[float] = None
            disconnected_reason = ""
            reopen_requested = False

            try:
                while self._running and cap.isOpened():
                    self._mutex.lock()
                    apply_exp = False
                    apply_focus = False
                    if self._pending_stream_reopen:
                        self.usb_stream_mode = self._new_usb_stream_mode
                        self._pending_stream_reopen = False
                        reopen_requested = True
                    if self._pending_exposure_update:
                        self.exposure_us = self._new_exposure_us
                        self.iso = self._new_iso
                        self.auto_exposure = self._new_auto_exposure
                        self._pending_exposure_update = False
                        apply_exp = True
                    if self._pending_focus_update:
                        self.usb_autofocus = self._new_usb_autofocus
                        self.usb_focus = self._new_usb_focus
                        self._pending_focus_update = False
                        apply_focus = True
                    self._mutex.unlock()
                    if reopen_requested:
                        disconnected_reason = "Switching stream format/FPS..."
                        break
                    if apply_exp:
                        self._apply_opencv_exposure(cap)
                    if apply_focus:
                        self._apply_opencv_focus(cap)

                    read_t0 = time.monotonic()
                    ret, full_frame = cap.read()
                    if not ret or full_frame is None or full_frame.size == 0:
                        now_fail = time.monotonic()
                        read_dt = now_fail - read_t0
                        if fail_started_at is None:
                            fail_started_at = now_fail
                        consecutive_failures += 1
                        fail_elapsed = now_fail - fail_started_at

                        node_missing = (
                            is_linux
                            and isinstance(target, str)
                            and target.startswith("/dev/")
                            and not os.path.exists(target)
                        )
                        lost_after_stream = first_frame_seen and (
                            consecutive_failures >= 15
                            or (consecutive_failures >= 3 and fail_elapsed >= 1.2)
                            or read_dt >= 2.0
                        )
                        failed_at_start = (not first_frame_seen) and (
                            consecutive_failures >= 30 or (consecutive_failures >= 5 and fail_elapsed >= 2.5)
                        )
                        if node_missing or lost_after_stream or failed_at_start:
                            disconnected_reason = "Signal lost / camera disconnected"
                            logger.warning(
                                "Lost connection to USB camera %s (%s): failures=%d, elapsed=%.2fs, node_missing=%s",
                                active_name, target, consecutive_failures, fail_elapsed, node_missing
                            )
                            break

                        time.sleep(0.02)
                        continue

                    consecutive_failures = 0
                    fail_started_at = None

                    if not first_frame_seen:
                        first_frame_seen = True
                        logger.info("USB camera %s connected. Active resolution: %dx%d", active_name, actual_w, actual_h)
                        self.status_changed.emit(True, active_name, f"USB #{active_idx}", f"{actual_w}×{actual_h}")
                        if is_linux and not self.auto_exposure:
                            self._apply_opencv_exposure(cap)
                        if not self.usb_autofocus:
                            self._apply_opencv_focus(cap)

                    # Store frame in latest & ring buffer for sharpest-frame selection
                    self._latest_frame_mutex.lock()
                    self._latest_full_frame = full_frame
                    self._recent_frames.append((time.monotonic(), full_frame))
                    self._latest_frame_mutex.unlock()

                    last_preview_mono = self._emit_preview_if_ready(full_frame, last_preview_mono)

                    fps_counter += 1
                    elapsed = time.monotonic() - fps_start
                    if elapsed >= 1.0:
                        cur_fps = fps_counter / elapsed
                        self.fps_updated.emit(cur_fps)
                        fps_counter = 0
                        fps_start = time.monotonic()

            except Exception as e:
                disconnected_reason = f"Stream error: {str(e)}"
                logger.error("USB camera stream error %s: %s", active_name, e)
                self.error_occurred.emit(disconnected_reason)
            finally:
                if self._cap is not None:
                    try:
                        self._cap.release()
                    except Exception:
                        pass
                    self._cap = None
                self._clear_latest_frame()
                self.fps_updated.emit(0.0)
                status_msg = "Disconnected" if not self._running else (disconnected_reason or "Reconnecting...")
                logger.info("USB camera %s released (%s).", active_name, status_msg)
                if not reopen_requested:
                    self.status_changed.emit(False, active_name, f"USB #{active_idx}", status_msg)

            if self._running and not reopen_requested:
                self._sleep_interruptible(1.2)

        logger.info("OpenCV capture thread for %s stopped.", self.device_name)

    # =========================================================================
    # POTOK: LUXONIS OAK (DepthAI v3)
    # =========================================================================
    def _send_luxonis_camera_control(self, ctrl_queue: dai.InputQueue) -> None:
        """Wysyła obiekt CameraControl do kamery Luxonis."""
        ctrl = dai.CameraControl()
        try:
            ctrl.setSharpness(4)
            ctrl.setLumaDenoise(0)
        except Exception:
            pass

        if self.auto_exposure:
            ctrl.setAutoExposureEnable()
            logger.info("Luxonis CameraControl: Auto Exposure ENABLE (Sharpness=4, LumaDenoise=0)")
        else:
            ctrl.setManualExposure(int(self.exposure_us), int(self.iso))
            logger.info("Luxonis CameraControl: Manual Exp=%d µs, ISO=%d (Sharpness=4, LumaDenoise=0)", self.exposure_us, self.iso)
        ctrl_queue.send(ctrl)

    def _run_luxonis(self) -> None:
        logger.info("Uruchamianie wątku akwizycji kamery Luxonis DepthAI...")

        device: Optional[dai.Device] = None
        pipeline: Optional[dai.Pipeline] = None

        while self._running:
            devices = dai.Device.getAllAvailableDevices()
            if not devices:
                self.status_changed.emit(False, "No Luxonis camera", "-", "-")
                for _ in range(10):
                    if not self._running:
                        break
                    time.sleep(0.1)
                continue

            wanted_mxid = getattr(self.device_info, "mxid", "")
            target_info = None
            if wanted_mxid:
                for d in devices:
                    if d.deviceId == wanted_mxid:
                        target_info = d
                        break
                if target_info is None:
                    self.status_changed.emit(False, f"Waiting for OAK ({wanted_mxid[:8]})", wanted_mxid, "-")
                    for _ in range(10):
                        if not self._running:
                            break
                        time.sleep(0.1)
                    continue
            else:
                target_info = devices[0]

            logger.info("Connecting to Luxonis device: %s (MxID: %s)", target_info.name, target_info.deviceId)

            try:
                device = dai.Device(target_info)
                self._device = device
                usb_speed_str = str(device.getUsbSpeed()).replace("UsbSpeed.", "")
                if "HIGH" in usb_speed_str and "SUPER" not in usb_speed_str:
                    logger.warning("Kamera OAK podłączona przez USB 2.0 (%s)! Dla 12MP zalecany jest port i kabel USB 3.0.", usb_speed_str)
                device_name = device.getDeviceName()
                mxid = target_info.deviceId

                logger.info("Połączono z %s (USB: %s, MxID: %s)", device_name, usb_speed_str, mxid)
                self.status_changed.emit(True, device_name, mxid, usb_speed_str)

                # Budowa potoku DepthAI v3
                pipeline = dai.Pipeline(device)
                self._pipeline = pipeline
                cam = pipeline.create(dai.node.Camera).build(dai.CameraBoardSocket.CAM_A)

                # Pełna natywna rozdzielczość matrycy IMX378 (12 MP: 4000x3000) w formacie NV12
                out_stream = cam.requestFullResolutionOutput(type=dai.ImgFrame.Type.NV12, fps=15.0)
                video_queue = out_stream.createOutputQueue(maxSize=2, blocking=False)
                ctrl_queue = cam.inputControl.createInputQueue()

                pipeline.start()
                logger.info("Pipeline DepthAI v3 wystartował.")

                # Ustawienie początkowej ekspozycji
                self._send_luxonis_camera_control(ctrl_queue)

                fps_start = time.monotonic()
                fps_counter = 0
                total_frames = 0
                last_frame_mono = time.monotonic()
                last_preview_mono = 0.0

                while self._running and pipeline.isRunning():
                    if device.isClosed():
                        logger.warning("Urządzenie Luxonis OAK zostało zamknięte/odłączone.")
                        break

                    self._mutex.lock()
                    if self._pending_exposure_update:
                        self.exposure_us = self._new_exposure_us
                        self.iso = self._new_iso
                        self.auto_exposure = self._new_auto_exposure
                        self._pending_exposure_update = False
                        self._mutex.unlock()
                        self._send_luxonis_camera_control(ctrl_queue)
                    else:
                        self._mutex.unlock()

                    msg = video_queue.tryGet()
                    if msg is None:
                        if total_frames > 0 and (time.monotonic() - last_frame_mono) > 5.0:
                            logger.warning("Timeout strumienia Luxonis OAK (>5 s bez klatki) — restart połączenia...")
                            break
                        time.sleep(0.005)
                        continue

                    last_frame_mono = time.monotonic()
                    full_frame = msg.getCvFrame()
                    total_frames += 1

                    if total_frames in (2, 6):
                        self._send_luxonis_camera_control(ctrl_queue)

                    self._latest_frame_mutex.lock()
                    self._latest_full_frame = full_frame
                    self._recent_frames.append((time.monotonic(), full_frame))
                    self._latest_frame_mutex.unlock()

                    last_preview_mono = self._emit_preview_if_ready(full_frame, last_preview_mono)

                    fps_counter += 1
                    elapsed = time.monotonic() - fps_start
                    if elapsed >= 1.0:
                        cur_fps = fps_counter / elapsed
                        self.fps_updated.emit(cur_fps)
                        fps_counter = 0
                        fps_start = time.monotonic()

            except Exception as e:
                err_msg = f"Luxonis connection error: {str(e)}"
                logger.error(err_msg)
                self.error_occurred.emit(err_msg)
                self.status_changed.emit(False, "Luxonis Error", "-", "-")
                time.sleep(2.0)

            finally:
                if pipeline is not None:
                    try:
                        pipeline.stop()
                    except Exception:
                        pass
                    pipeline = None
                    self._pipeline = None
                if device is not None:
                    try:
                        device.close()
                    except Exception:
                        pass
                    device = None
                    self._device = None
                self._clear_latest_frame()
                self.fps_updated.emit(0.0)
                self.status_changed.emit(False, self.device_name, "-", "Disconnected")

        logger.info("Wątek akwizycji Luxonis został zatrzymany.")
