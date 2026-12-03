from __future__ import annotations

import asyncio
import logging
import math
import socket
import sys
import time
from datetime import datetime, timezone
from typing import Dict, Optional, Set, Tuple
from asyncua import Server, ua
from PySide6.QtCore import QThread, Signal

logger = logging.getLogger("opc_server")


class OpcUaServerThread(QThread):
    """
    Wątek serwera OPC UA przeznaczony do integracji z systemem SCADA Ignition 8.3.
    Wystawia odczytane kody kreskowe, stan partii, alarmy litografii, czasy analizy,
    telemetrię CPU/RAM oraz komendy sterujące (partia, ekspozycja kamery, captures).
    """
    MIN_EXPOSURE_US = 50
    MAX_EXPOSURE_US = 33000

    status_changed = Signal(bool, str)                     # (running, endpoint_or_error)
    reset_baseline_requested = Signal()                   # Zlecenie resetu wzorca z Ignition
    set_baseline_requested = Signal(str)                  # Zlecenie ustawienia nowego kodu z Ignition
    clear_alarm_requested = Signal()                      # Zlecenie wyciszenia alarmu z Ignition
    camera_exposure_control_requested = Signal(bool, int) # (auto_exposure, exposure_us)
    captures_control_requested = Signal(bool, bool)       # (enabled, detected_only)

    def __init__(
        self,
        port: int = 4840,
        endpoint_path: str = "/barcode/server",
        host: str = "192.168.4.25",
        bind_retry_interval_s: float = 3.0,
        parent=None
    ) -> None:
        super().__init__(parent)
        clean_host = (host or "192.168.4.25").strip().strip("[]") or "192.168.4.25"
        self.host = clean_host
        self.port = int(port)
        norm_path = endpoint_path if endpoint_path.startswith("/") else f"/{endpoint_path}"
        self.endpoint_path = norm_path
        url_host = f"[{self.host}]" if ":" in self.host else self.host
        self.endpoint = f"opc.tcp://{url_host}:{self.port}{self.endpoint_path}"
        self._bind_retry_interval_s = max(0.05, float(bind_retry_interval_s))
        self.server_name = "CanLine Barcode Verifier OPC UA Server"
        self.namespace_uri = "http://canline.vision/barcode"

        self._running = False
        self._ready = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[Server] = None
        self._stop_event: Optional[asyncio.Event] = None

        # Węzły OPC UA — detekcja i partia
        self._node_code = None
        self._node_last_detected_code = None
        self._node_last_detected_code_time = None
        self._node_format = None
        self._node_is_match = None
        self._node_baseline = None
        self._node_alarm = None
        self._node_mismatch_streak = None
        self._node_duration = None
        self._node_total_scans = None
        self._node_matched_count = None
        self._node_mismatched_count = None
        self._node_camera = None
        self._node_trigger = None
        self._node_heartbeat = None
        self._node_timestamp = None

        # Węzły OPC UA — monitoring zasobów (Read-Only)
        self._node_cpu_percent = None
        self._node_process_cpu_percent = None
        self._node_ram_percent = None
        self._node_ram_used_mb = None
        self._node_ram_total_mb = None
        self._node_process_ram_mb = None
        self._node_cpu_temp_c = None
        self._node_thread_count = None

        # Węzły komend i nastaw (Writable z poziomu Ignition)
        self._node_cmd_reset = None
        self._node_cmd_set_baseline = None
        self._node_cmd_clear_alarm = None

        self._node_cam_auto_exp = None
        self._node_cam_exp_ms = None
        self._node_cam_exp_us = None

        self._node_captures_enabled = None
        self._node_captures_detected_only = None
        self._node_captures_mode = None
        self._node_captures_saved_count = None
        self._node_captures_total_files = None

        # Bieżące wartości nastaw po stronie serwera OPC (ochrona przed zapętleniem odczyt/zapis)
        self._shadow_auto_exposure: bool = True
        self._shadow_exposure_us: int = 20000
        self._shadow_exposure_ms: float = 20.0
        self._shadow_captures_enabled: bool = False
        self._shadow_captures_detected_only: bool = False
        self._shadow_captures_saved_count: int = 0
        self._shadow_captures_total_files: int = 0

        # Liczniki wewnętrzne i diagnostyka sesji/subskrypcji
        self._scan_trigger_counter = 0
        self._heartbeat_counter = 0
        self._diag_clients_count = 0
        self._diag_subs_count = 0

    @classmethod
    def _clamp_exposure_us(cls, val_us: int) -> int:
        return max(cls.MIN_EXPOSURE_US, min(cls.MAX_EXPOSURE_US, int(val_us)))

    @classmethod
    def _us_to_ms(cls, val_us: int) -> float:
        return round(cls._clamp_exposure_us(val_us) / 1000.0, 3)

    @classmethod
    def _ms_to_us(cls, val_ms: float) -> int:
        return cls._clamp_exposure_us(int(round(float(val_ms) * 1000.0)))

    @staticmethod
    def _make_data_value(value, variant_type: ua.VariantType) -> ua.DataValue:
        """Tworzy obiekt DataValue z jawnym statusem Good i znacznikiem czasu UTC."""
        return ua.DataValue(
            ua.Variant(value, variant_type),
            StatusCode=ua.StatusCode(ua.StatusCodes.Good),
            SourceTimestamp=datetime.now(timezone.utc),
        )

    def get_diagnostics(self) -> Dict[str, int]:
        """Zwraca bezpieczny wątkowo migawkowy stan licznika Heartbeat oraz aktywnych klientów/subskrypcji."""
        return {
            "heartbeat": int(self._heartbeat_counter),
            "clients": int(self._diag_clients_count),
            "subscriptions": int(self._diag_subs_count),
        }

    @staticmethod
    def _probe_bind(host: str, port: int) -> Optional[str]:
        """Sprawdza lokalną dostępność adresu IP:port bez uruchamiania pełnego serwera asyncua."""
        if not host or host in ("0.0.0.0", "::"):
            return None
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            return str(e)

        last_err: Optional[str] = None
        for family, socktype, proto, _, sockaddr in infos:
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                if sys.platform != "win32" and hasattr(socket, "SO_REUSEADDR"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(sockaddr)
                return None
            except OSError as e:
                last_err = str(e)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        return last_err or f"Adres {host}:{port} jest niedostępny"

    def _clear_node_refs(self) -> None:
        self._node_code = None
        self._node_last_detected_code = None
        self._node_last_detected_code_time = None
        self._node_format = None
        self._node_is_match = None
        self._node_baseline = None
        self._node_alarm = None
        self._node_mismatch_streak = None
        self._node_duration = None
        self._node_total_scans = None
        self._node_matched_count = None
        self._node_mismatched_count = None
        self._node_camera = None
        self._node_trigger = None
        self._node_heartbeat = None
        self._node_timestamp = None
        self._node_cpu_percent = None
        self._node_process_cpu_percent = None
        self._node_ram_percent = None
        self._node_ram_used_mb = None
        self._node_ram_total_mb = None
        self._node_process_ram_mb = None
        self._node_cpu_temp_c = None
        self._node_thread_count = None
        self._node_cmd_reset = None
        self._node_cmd_set_baseline = None
        self._node_cmd_clear_alarm = None
        self._node_cam_auto_exp = None
        self._node_cam_exp_ms = None
        self._node_cam_exp_us = None
        self._node_captures_enabled = None
        self._node_captures_detected_only = None
        self._node_captures_mode = None
        self._node_captures_saved_count = None
        self._node_captures_total_files = None

    def run(self) -> None:
        """Pętla główna wątku serwera OPC UA z własną pętlą zdarzeń asyncio."""
        self._running = True
        self._ready = False
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        had_error = False

        try:
            self._loop.run_until_complete(self._run_server())
        except Exception as e:
            had_error = True
            logger.error("Błąd krytyczny serwera OPC UA: %s", e)
            self.status_changed.emit(False, f"Błąd: {str(e)}")
        finally:
            self._ready = False
            self._clear_node_refs()
            self._cleanup_loop()
            self._running = False
            if not had_error:
                self.status_changed.emit(False, "Serwer zatrzymany")

    async def _init_and_start_server(self) -> Server:
        """Konfiguruje strukturę węzłów OPC UA i uruchamia serwer na skonfigurowanym endpointcie."""
        server = Server()
        await server.init()
        server.set_endpoint(self.endpoint)
        server.set_server_name(self.server_name)
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        server.iserver.max_session_timeout_ms = 3_600_000

        # Rejestracja dedykowanej przestrzeni nazw dla czytnika linii puszkarskiej
        idx = await server.register_namespace(self.namespace_uri)

        # Utworzenie głównego obiektu nadrzędnego BarcodeScanner
        obj_scanner = await server.nodes.objects.add_object(idx, "BarcodeScanner")

        # ---------------------------------------------------------------------
        # 1. TAGI STATUSU I WYNIKÓW DETEKCJI (Read-Only dla Ignition)
        # ---------------------------------------------------------------------
        self._node_code = await obj_scanner.add_variable(idx, "CurrentCode", "", ua.VariantType.String)
        self._node_last_detected_code = await obj_scanner.add_variable(idx, "LastDetectedCode", "", ua.VariantType.String)
        self._node_last_detected_code_time = await obj_scanner.add_variable(idx, "LastDetectedCodeTime", "-", ua.VariantType.String)
        self._node_format = await obj_scanner.add_variable(idx, "Format", "", ua.VariantType.String)
        self._node_is_match = await obj_scanner.add_variable(idx, "IsMatch", False, ua.VariantType.Boolean)
        self._node_baseline = await obj_scanner.add_variable(idx, "BaselineCode", "", ua.VariantType.String)
        self._node_alarm = await obj_scanner.add_variable(idx, "BatchAlarm", False, ua.VariantType.Boolean)
        self._node_mismatch_streak = await obj_scanner.add_variable(idx, "MismatchStreak", 0, ua.VariantType.Int32)
        self._node_duration = await obj_scanner.add_variable(idx, "ScanDurationMs", 0.0, ua.VariantType.Double)
        self._node_total_scans = await obj_scanner.add_variable(idx, "TotalScans", 0, ua.VariantType.UInt32)
        self._node_matched_count = await obj_scanner.add_variable(idx, "MatchedCount", 0, ua.VariantType.UInt32)
        self._node_mismatched_count = await obj_scanner.add_variable(idx, "MismatchedCount", 0, ua.VariantType.UInt32)
        self._node_camera = await obj_scanner.add_variable(idx, "ActiveCamera", "Inicjalizacja...", ua.VariantType.String)
        self._node_trigger = await obj_scanner.add_variable(idx, "NewScanTrigger", 0, ua.VariantType.UInt32)
        self._node_heartbeat = await obj_scanner.add_variable(idx, "Heartbeat", 0, ua.VariantType.UInt32)
        self._node_timestamp = await obj_scanner.add_variable(idx, "LastScanTimestamp", "-", ua.VariantType.String)

        # ---------------------------------------------------------------------
        # 1b. MONITORING ZASOBÓW SYSTEMU I PROCESU (Read-Only dla Ignition)
        # ---------------------------------------------------------------------
        self._node_cpu_percent = await obj_scanner.add_variable(idx, "CpuUsagePercent", 0.0, ua.VariantType.Double)
        self._node_process_cpu_percent = await obj_scanner.add_variable(idx, "ProcessCpuUsagePercent", 0.0, ua.VariantType.Double)
        self._node_ram_percent = await obj_scanner.add_variable(idx, "RamUsagePercent", 0.0, ua.VariantType.Double)
        self._node_ram_used_mb = await obj_scanner.add_variable(idx, "RamUsedMb", 0.0, ua.VariantType.Double)
        self._node_ram_total_mb = await obj_scanner.add_variable(idx, "RamTotalMb", 0.0, ua.VariantType.Double)
        self._node_process_ram_mb = await obj_scanner.add_variable(idx, "ProcessRamMb", 0.0, ua.VariantType.Double)
        self._node_cpu_temp_c = await obj_scanner.add_variable(idx, "CpuTempC", 0.0, ua.VariantType.Double)
        self._node_thread_count = await obj_scanner.add_variable(idx, "ThreadCount", 0, ua.VariantType.UInt32)

        init_cap_mode = "detection_only" if self._shadow_captures_detected_only else "interval"
        self._node_captures_mode = await obj_scanner.add_variable(idx, "CapturesMode", init_cap_mode, ua.VariantType.String)
        self._node_captures_saved_count = await obj_scanner.add_variable(
            idx, "CapturesSavedCount", int(self._shadow_captures_saved_count), ua.VariantType.UInt32
        )
        self._node_captures_total_files = await obj_scanner.add_variable(
            idx, "CapturesTotalFiles", int(self._shadow_captures_total_files), ua.VariantType.UInt32
        )

        # ---------------------------------------------------------------------
        # 2. TAGI KOMEND I NASTAW STERUJĄCYCH (Writable dla Ignition / SCADA)
        # ---------------------------------------------------------------------
        self._node_cmd_reset = await obj_scanner.add_variable(idx, "Cmd_ResetBaseline", False, ua.VariantType.Boolean)
        await self._node_cmd_reset.set_writable()

        self._node_cmd_set_baseline = await obj_scanner.add_variable(idx, "Cmd_SetBaseline", "", ua.VariantType.String)
        await self._node_cmd_set_baseline.set_writable()

        self._node_cmd_clear_alarm = await obj_scanner.add_variable(idx, "Cmd_ClearAlarm", False, ua.VariantType.Boolean)
        await self._node_cmd_clear_alarm.set_writable()

        self._node_cam_auto_exp = await obj_scanner.add_variable(
            idx, "CameraAutoExposure", bool(self._shadow_auto_exposure), ua.VariantType.Boolean
        )
        await self._node_cam_auto_exp.set_writable()

        self._node_cam_exp_ms = await obj_scanner.add_variable(
            idx, "CameraExposureMs", float(self._shadow_exposure_ms), ua.VariantType.Double
        )
        await self._node_cam_exp_ms.set_writable()

        self._node_cam_exp_us = await obj_scanner.add_variable(
            idx, "CameraExposureUs", int(self._shadow_exposure_us), ua.VariantType.Int64
        )
        await self._node_cam_exp_us.set_writable()

        self._node_captures_enabled = await obj_scanner.add_variable(
            idx, "CapturesEnabled", bool(self._shadow_captures_enabled), ua.VariantType.Boolean
        )
        await self._node_captures_enabled.set_writable()

        self._node_captures_detected_only = await obj_scanner.add_variable(
            idx, "CapturesDetectedOnly", bool(self._shadow_captures_detected_only), ua.VariantType.Boolean
        )
        await self._node_captures_detected_only.set_writable()

        # Uruchomienie serwera
        await server.start()
        if server.bserver is not None and server.bserver._server is not None:
            for sock in server.bserver._server.sockets:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    if hasattr(socket, "TCP_KEEPIDLE"):
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
                    if hasattr(socket, "TCP_KEEPINTVL"):
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
                    if hasattr(socket, "TCP_KEEPCNT"):
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
                except OSError:
                    pass
        return server

    async def _run_server(self) -> None:
        """Asynchroniczna inicjalizacja, oczekiwanie na interfejs sieciowy i pętla pracy serwera."""
        logger.info("Inicjalizacja serwera OPC UA (%s)...", self.endpoint)
        self._stop_event = asyncio.Event()
        last_bind_err: Optional[str] = None

        while not self._stop_event.is_set():
            probe_err = self._probe_bind(self.host, self.port)
            if probe_err is not None:
                if probe_err != last_bind_err:
                    logger.warning(
                        "Interfejs OPC UA %s:%d jest obecnie niedostępny (%s). Ponowna próba co %.1f s...",
                        self.host,
                        self.port,
                        probe_err,
                        self._bind_retry_interval_s,
                    )
                    last_bind_err = probe_err
                self.status_changed.emit(False, f"Oczekiwanie na {self.host}:{self.port}...")
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._bind_retry_interval_s)
                except asyncio.TimeoutError:
                    pass
                continue

            server: Optional[Server] = None
            try:
                server = await self._init_and_start_server()
                self._server = server
                self._ready = True
                logger.info("Serwer OPC UA wystartował pomyślnie. Gotowy na połączenia z Ignition: %s", self.endpoint)
                self.status_changed.emit(True, self.endpoint)
                break
            except OSError as e:
                self._ready = False
                self._clear_node_refs()
                if server is not None:
                    try:
                        await server.stop()
                    except Exception:
                        pass
                self._server = None
                err_str = str(e)
                if err_str != last_bind_err:
                    logger.warning(
                        "Nie udało się zbindować OPC UA na %s:%d (%s). Ponowna próba co %.1f s...",
                        self.host,
                        self.port,
                        err_str,
                        self._bind_retry_interval_s,
                    )
                    last_bind_err = err_str
                self.status_changed.emit(False, f"Oczekiwanie na {self.host}:{self.port}...")
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._bind_retry_interval_s)
                except asyncio.TimeoutError:
                    pass

        if self._stop_event.is_set() or self._server is None:
            return

        # Pętla watchdoga (Heartbeat), diagnostyki subskrypcji oraz nasłuchu komend z Ignition
        last_diag_tuple: Optional[Tuple[int, int]] = None
        last_diag_log_ts = time.monotonic()
        reported_dead_subs: Set[int] = set()

        while not self._stop_event.is_set():
            try:
                async def _tick_io() -> None:
                    # 1. Zwiększenie licznika Heartbeat (Watchdog dla Ignition)
                    self._heartbeat_counter = (self._heartbeat_counter + 1) % 4294967295
                    await self._node_heartbeat.write_value(
                        self._make_data_value(self._heartbeat_counter, ua.VariantType.UInt32)
                    )

                    # 2. Sprawdzenie, czy Ignition wydał rozkaz resetu wzorca
                    val_reset = await self._node_cmd_reset.read_value()
                    if val_reset:
                        logger.info("OPC UA: Odebrano rozkaz Cmd_ResetBaseline z Ignition!")
                        self.reset_baseline_requested.emit()
                        await self._node_cmd_reset.write_value(
                            self._make_data_value(False, ua.VariantType.Boolean)
                        )

                    # 3. Sprawdzenie, czy Ignition wpisał nowy kod wzorcowy partii
                    val_set_code = await self._node_cmd_set_baseline.read_value()
                    if val_set_code and str(val_set_code).strip():
                        new_code = str(val_set_code).strip()
                        logger.info("OPC UA: Odebrano rozkaz Cmd_SetBaseline z Ignition: '%s'", new_code)
                        self.set_baseline_requested.emit(new_code)
                        await self._node_cmd_set_baseline.write_value(
                            self._make_data_value("", ua.VariantType.String)
                        )

                    # 4. Sprawdzenie, czy Ignition wyciszył alarm
                    val_clear_alarm = await self._node_cmd_clear_alarm.read_value()
                    if val_clear_alarm:
                        logger.info("OPC UA: Odebrano rozkaz Cmd_ClearAlarm z Ignition!")
                        self.clear_alarm_requested.emit()
                        await self._node_cmd_clear_alarm.write_value(
                            self._make_data_value(False, ua.VariantType.Boolean)
                        )

                    # 5. Sterowanie trybem Auto/Manual oraz czasem ekspozycji kamery (ms / µs)
                    val_auto = await self._node_cam_auto_exp.read_value()
                    val_ms = await self._node_cam_exp_ms.read_value()
                    val_us = await self._node_cam_exp_us.read_value()

                    auto_changed = (val_auto is not None) and (bool(val_auto) != self._shadow_auto_exposure)
                    ms_changed = (val_ms is not None) and (
                        not math.isfinite(float(val_ms)) or abs(float(val_ms) - self._shadow_exposure_ms) > 1e-4
                    )
                    us_changed = (val_us is not None) and (int(val_us) != self._shadow_exposure_us)

                    if auto_changed or ms_changed or us_changed:
                        if ms_changed:
                            raw_ms = float(val_ms)
                            new_us = self._ms_to_us(raw_ms) if math.isfinite(raw_ms) else self._shadow_exposure_us
                        elif us_changed:
                            new_us = self._clamp_exposure_us(int(val_us))
                        else:
                            new_us = self._shadow_exposure_us

                        new_auto = bool(val_auto) if auto_changed else False
                        new_ms = self._us_to_ms(new_us)
                        self._shadow_auto_exposure = new_auto
                        self._shadow_exposure_us = new_us
                        self._shadow_exposure_ms = new_ms

                        await self._write_camera_exposure_nodes(new_auto, new_ms, new_us)
                        logger.info(
                            "OPC UA: Odebrano nastawę ekspozycji z Ignition: %s, %.3f ms (%d µs)",
                            "AUTO" if new_auto else "MANUAL",
                            new_ms,
                            new_us,
                        )
                        self.camera_exposure_control_requested.emit(new_auto, new_us)

                    # 6. Sterowanie zbieraniem zdjęć (Captures) i trybem „tylko wykryty kod”
                    val_cap_en = await self._node_captures_enabled.read_value()
                    val_cap_det = await self._node_captures_detected_only.read_value()
                    cap_en_changed = (val_cap_en is not None) and (bool(val_cap_en) != self._shadow_captures_enabled)
                    cap_det_changed = (val_cap_det is not None) and (
                        bool(val_cap_det) != self._shadow_captures_detected_only
                    )

                    if cap_en_changed or cap_det_changed:
                        new_enabled = bool(val_cap_en) if cap_en_changed else self._shadow_captures_enabled
                        new_det_only = bool(val_cap_det) if cap_det_changed else self._shadow_captures_detected_only
                        self._shadow_captures_enabled = new_enabled
                        self._shadow_captures_detected_only = new_det_only
                        mode_str = "detection_only" if new_det_only else "interval"

                        await self._write_captures_state_nodes(
                            new_enabled,
                            new_det_only,
                            self._shadow_captures_saved_count,
                            self._shadow_captures_total_files,
                        )
                        logger.info(
                            "OPC UA: Odebrano sterowanie Captures z Ignition: %s (warunek=%s)",
                            "WŁĄCZONE" if new_enabled else "WYŁĄCZONE",
                            mode_str,
                        )
                        self.captures_control_requested.emit(new_enabled, new_det_only)

                await asyncio.wait_for(_tick_io(), timeout=2.0)

                # 5. Lekka diagnostyka połączeń TCP i subskrypcji w asyncua
                srv = self._server
                if srv is not None:
                    clients_cnt = len(srv.bserver.clients) if srv.bserver is not None else 0
                    subs_map = srv.iserver.subscription_service.subscriptions
                    subs_cnt = len(subs_map)
                    self._diag_clients_count = clients_cnt
                    self._diag_subs_count = subs_cnt

                    for sub_id, sub in list(subs_map.items()):
                        sub_task = getattr(sub, "_task", None)
                        if sub_task is not None and sub_task.done() and not getattr(sub, "_closing", False):
                            if sub_id not in reported_dead_subs:
                                reported_dead_subs.add(sub_id)
                                try:
                                    exc = sub_task.exception()
                                except BaseException as e:
                                    exc = e
                                logger.error(
                                    "OPC UA: Pętla subskrypcji #%s zakończyła działanie niespodziewanie (exc=%r, HB=%d)!",
                                    sub_id,
                                    exc,
                                    self._heartbeat_counter,
                                )

                    now_mono = time.monotonic()
                    cur_tuple = (clients_cnt, subs_cnt)
                    if cur_tuple != last_diag_tuple:
                        logger.info(
                            "OPC UA status połączeń: klienci=%d, subskrypcje=%d (HB=%d)",
                            clients_cnt,
                            subs_cnt,
                            self._heartbeat_counter,
                        )
                        last_diag_tuple = cur_tuple
                        last_diag_log_ts = now_mono
                    elif now_mono - last_diag_log_ts >= 300.0:
                        logger.info(
                            "OPC UA watchdog (5 min): HB=%d, klienci=%d, subskrypcje=%d",
                            self._heartbeat_counter,
                            clients_cnt,
                            subs_cnt,
                        )
                        last_diag_log_ts = now_mono

            except Exception as e:
                logger.warning("Błąd w pętli obsługi OPC UA: %s", e)

            # Czekamy 0.5 s (lub natychmiastowe przerwanie przy stopie)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass

        # Zatrzymanie serwera OPC UA
        self._ready = False
        self._diag_clients_count = 0
        self._diag_subs_count = 0
        logger.info("Zamykanie serwera OPC UA...")
        if self._server is not None:
            await self._server.stop()
            self._server = None
        logger.info("Serwer OPC UA został zatrzymany.")

    def _cleanup_loop(self) -> None:
        """Czyste zamknięcie pętli asyncio."""
        if self._loop is not None and not self._loop.is_closed():
            try:
                tasks = asyncio.all_tasks(self._loop)
                for t in tasks:
                    t.cancel()
                self._loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                self._loop.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Bezpieczne zatrzymanie serwera z innego wątku (np. z wątku głównego Qt)."""
        logger.info("Żądanie zatrzymania serwera OPC UA...")
        self._running = False
        if self._loop is not None and not self._loop.is_closed() and self._stop_event is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except RuntimeError:
                pass
        self.wait(3000)

    # =========================================================================
    # METODY SYNCHRONIZACJI DANYCH Z APLIKACJI DO OPC UA (BEZPIECZNE WĄTKOWO)
    # =========================================================================
    def _schedule_coroutine(self, coro) -> None:
        """Bezpiecznie planuje wykonanie korutyny na pętli wątku OPC UA."""
        loop = self._loop
        if not self._running or not self._ready or loop is None or loop.is_closed():
            coro.close()
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()

    def publish_detection(
        self,
        code: str,
        format_str: str,
        is_match: bool,
        duration_ms: float
    ) -> None:
        """Przekazuje wyniki ostatniej detekcji kodu do przestrzeni tagów OPC UA."""
        if not self._running or not self._ready or self._loop is None or self._node_code is None:
            return

        self._scan_trigger_counter = (self._scan_trigger_counter + 1) % 4294967295
        ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        code_str = str(code).strip() if code is not None else ""

        async def _update():
            try:
                if not self._ready or self._node_code is None:
                    return
                await self._node_code.write_value(self._make_data_value(str(code), ua.VariantType.String))
                if code_str:
                    if self._node_last_detected_code is not None:
                        await self._node_last_detected_code.write_value(
                            self._make_data_value(code_str, ua.VariantType.String)
                        )
                    if self._node_last_detected_code_time is not None:
                        await self._node_last_detected_code_time.write_value(
                            self._make_data_value(ts_now, ua.VariantType.String)
                        )
                if self._node_format is not None:
                    await self._node_format.write_value(self._make_data_value(str(format_str), ua.VariantType.String))
                if self._node_is_match is not None:
                    await self._node_is_match.write_value(self._make_data_value(bool(is_match), ua.VariantType.Boolean))
                if self._node_duration is not None:
                    await self._node_duration.write_value(self._make_data_value(float(duration_ms), ua.VariantType.Double))
                if self._node_timestamp is not None:
                    await self._node_timestamp.write_value(self._make_data_value(ts_now, ua.VariantType.String))
                if self._node_trigger is not None:
                    await self._node_trigger.write_value(
                        self._make_data_value(self._scan_trigger_counter, ua.VariantType.UInt32)
                    )
            except Exception as e:
                logger.debug("Błąd zapisu wyników detekcji do OPC UA: %s", e)

        self._schedule_coroutine(_update())

    def update_batch_state(
        self,
        baseline_code: Optional[str],
        alarm: bool,
        mismatch_streak: int,
        total_scans: int,
        matched: int,
        mismatched: int
    ) -> None:
        """Aktualizuje stan partii i statystyki w OPC UA."""
        if not self._running or not self._ready or self._loop is None or self._node_baseline is None:
            return

        b_code = str(baseline_code) if baseline_code else ""

        async def _update():
            try:
                if not self._ready or self._node_baseline is None:
                    return
                await self._node_baseline.write_value(self._make_data_value(b_code, ua.VariantType.String))
                if self._node_alarm is not None:
                    await self._node_alarm.write_value(self._make_data_value(bool(alarm), ua.VariantType.Boolean))
                if self._node_mismatch_streak is not None:
                    await self._node_mismatch_streak.write_value(
                        self._make_data_value(int(mismatch_streak), ua.VariantType.Int32)
                    )
                if self._node_total_scans is not None:
                    await self._node_total_scans.write_value(
                        self._make_data_value(int(total_scans), ua.VariantType.UInt32)
                    )
                if self._node_matched_count is not None:
                    await self._node_matched_count.write_value(
                        self._make_data_value(int(matched), ua.VariantType.UInt32)
                    )
                if self._node_mismatched_count is not None:
                    await self._node_mismatched_count.write_value(
                        self._make_data_value(int(mismatched), ua.VariantType.UInt32)
                    )
            except Exception as e:
                logger.debug("Błąd zapisu stanu partii do OPC UA: %s", e)

        self._schedule_coroutine(_update())

    async def _write_camera_exposure_nodes(self, auto_exp: bool, exp_ms: float, exp_us: int) -> None:
        if self._node_cam_auto_exp is not None:
            await self._node_cam_auto_exp.write_value(self._make_data_value(bool(auto_exp), ua.VariantType.Boolean))
        if self._node_cam_exp_ms is not None:
            await self._node_cam_exp_ms.write_value(self._make_data_value(float(exp_ms), ua.VariantType.Double))
        if self._node_cam_exp_us is not None:
            await self._node_cam_exp_us.write_value(self._make_data_value(int(exp_us), ua.VariantType.Int64))

    async def _write_captures_state_nodes(
        self,
        enabled: bool,
        detected_only: bool,
        saved_count: int,
        total_files: int,
    ) -> None:
        mode_str = "detection_only" if detected_only else "interval"
        if self._node_captures_enabled is not None:
            await self._node_captures_enabled.write_value(self._make_data_value(bool(enabled), ua.VariantType.Boolean))
        if self._node_captures_detected_only is not None:
            await self._node_captures_detected_only.write_value(
                self._make_data_value(bool(detected_only), ua.VariantType.Boolean)
            )
        if self._node_captures_mode is not None:
            await self._node_captures_mode.write_value(self._make_data_value(mode_str, ua.VariantType.String))
        if self._node_captures_saved_count is not None:
            await self._node_captures_saved_count.write_value(
                self._make_data_value(max(0, int(saved_count)), ua.VariantType.UInt32)
            )
        if self._node_captures_total_files is not None:
            await self._node_captures_total_files.write_value(
                self._make_data_value(max(0, int(total_files)), ua.VariantType.UInt32)
            )

    def update_camera(self, camera_name: str) -> None:
        """Aktualizuje nazwę aktualnie aktywnej kamery w OPC UA."""
        if not self._running or not self._ready or self._loop is None or self._node_camera is None:
            return

        async def _update():
            try:
                if not self._ready or self._node_camera is None:
                    return
                await self._node_camera.write_value(self._make_data_value(str(camera_name), ua.VariantType.String))
            except Exception as e:
                logger.debug("Błąd zapisu kamery do OPC UA: %s", e)

        self._schedule_coroutine(_update())

    def update_camera_settings(self, auto_exposure: bool, exposure_us: int) -> None:
        """Synchronizuje tryb i czas ekspozycji kamery (ms oraz µs) do tagów OPC UA."""
        auto_b = bool(auto_exposure)
        clamped_us = self._clamp_exposure_us(exposure_us)
        exp_ms = self._us_to_ms(clamped_us)

        if not self._running:
            self._shadow_auto_exposure = auto_b
            self._shadow_exposure_us = clamped_us
            self._shadow_exposure_ms = exp_ms
            return

        if not self._ready or self._loop is None:
            return

        async def _update():
            try:
                if not self._ready:
                    return
                if auto_b == self._shadow_auto_exposure and clamped_us == self._shadow_exposure_us:
                    return
                self._shadow_auto_exposure = auto_b
                self._shadow_exposure_us = clamped_us
                self._shadow_exposure_ms = exp_ms
                await self._write_camera_exposure_nodes(auto_b, exp_ms, clamped_us)
            except Exception as e:
                logger.debug("Błąd zapisu ekspozycji kamery do OPC UA: %s", e)

        self._schedule_coroutine(_update())

    def update_captures_state(
        self,
        enabled: bool,
        mode: str,
        saved_count: int,
        total_files: int,
    ) -> None:
        """Synchronizuje stan zbierania zdjęć (Captures) i liczniki plików do tagów OPC UA."""
        en_b = bool(enabled)
        det_only_b = (str(mode) == "detection_only")
        saved_i = max(0, int(saved_count))
        total_i = max(0, int(total_files))

        if not self._running:
            self._shadow_captures_enabled = en_b
            self._shadow_captures_detected_only = det_only_b
            self._shadow_captures_saved_count = saved_i
            self._shadow_captures_total_files = total_i
            return

        if not self._ready or self._loop is None:
            return

        async def _update():
            try:
                if not self._ready:
                    return
                if (
                    en_b == self._shadow_captures_enabled
                    and det_only_b == self._shadow_captures_detected_only
                    and saved_i == self._shadow_captures_saved_count
                    and total_i == self._shadow_captures_total_files
                ):
                    return
                self._shadow_captures_enabled = en_b
                self._shadow_captures_detected_only = det_only_b
                self._shadow_captures_saved_count = saved_i
                self._shadow_captures_total_files = total_i
                await self._write_captures_state_nodes(en_b, det_only_b, saved_i, total_i)
            except Exception as e:
                logger.debug("Błąd zapisu stanu Captures do OPC UA: %s", e)

        self._schedule_coroutine(_update())

    def update_system_metrics(
        self,
        cpu_system_percent: float,
        cpu_process_percent: float,
        ram_percent: float,
        ram_used_mb: float,
        ram_total_mb: float,
        process_ram_mb: float,
        cpu_temp_c: Optional[float],
        os_thread_count: int,
    ) -> None:
        """Aktualizuje tagi monitoringu zużycia CPU, pamięci RAM i liczby wątków w OPC UA."""
        if not self._running or not self._ready or self._loop is None or self._node_cpu_percent is None:
            return

        cpu_sys = round(float(cpu_system_percent), 1)
        cpu_proc = round(float(cpu_process_percent), 1)
        ram_pct = round(float(ram_percent), 1)
        ram_used = round(float(ram_used_mb), 1)
        ram_tot = round(float(ram_total_mb), 1)
        proc_ram = round(float(process_ram_mb), 1)
        temp_val = round(float(cpu_temp_c), 1) if cpu_temp_c is not None else 0.0
        threads_i = max(0, int(os_thread_count))

        async def _update():
            try:
                if not self._ready:
                    return
                if self._node_cpu_percent is not None:
                    await self._node_cpu_percent.write_value(self._make_data_value(cpu_sys, ua.VariantType.Double))
                if self._node_process_cpu_percent is not None:
                    await self._node_process_cpu_percent.write_value(
                        self._make_data_value(cpu_proc, ua.VariantType.Double)
                    )
                if self._node_ram_percent is not None:
                    await self._node_ram_percent.write_value(self._make_data_value(ram_pct, ua.VariantType.Double))
                if self._node_ram_used_mb is not None:
                    await self._node_ram_used_mb.write_value(self._make_data_value(ram_used, ua.VariantType.Double))
                if self._node_ram_total_mb is not None:
                    await self._node_ram_total_mb.write_value(self._make_data_value(ram_tot, ua.VariantType.Double))
                if self._node_process_ram_mb is not None:
                    await self._node_process_ram_mb.write_value(self._make_data_value(proc_ram, ua.VariantType.Double))
                if self._node_cpu_temp_c is not None:
                    await self._node_cpu_temp_c.write_value(self._make_data_value(temp_val, ua.VariantType.Double))
                if self._node_thread_count is not None:
                    await self._node_thread_count.write_value(self._make_data_value(threads_i, ua.VariantType.UInt32))
            except Exception as e:
                logger.debug("Błąd zapisu metryk CPU/RAM do OPC UA: %s", e)

        self._schedule_coroutine(_update())
