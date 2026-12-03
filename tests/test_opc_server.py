import asyncio
import os
import sys
import time
from pathlib import Path

# Dodajemy katalog główny projektu do sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from PySide6.QtWidgets import QApplication
from asyncua import Client, ua
from src.opc_server import OpcUaServerThread


def _pick_test_port(preferred: int = 4842) -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


def test_opc_ua_server_full_integration():
    print("=== Test serwera OPC UA (Ignition 8.3) ===")
    app = QApplication.instance() or QApplication(sys.argv)

    test_port = _pick_test_port(4842)
    test_host = "127.0.0.1"
    server = OpcUaServerThread(port=test_port, endpoint_path="/barcode/test", host=test_host)
    server.update_camera_settings(auto_exposure=True, exposure_us=10000)
    server.update_captures_state(enabled=False, mode="interval", saved_count=3, total_files=7)
    assert server.endpoint == f"opc.tcp://{test_host}:{test_port}/barcode/test"
    server_started = [False]
    received_commands = []

    def on_status(running, msg):
        print(f"[OPC Server Status]: running={running}, msg='{msg}'")
        if running:
            server_started[0] = True

    def on_set_baseline(code):
        print(f"[OPC Server Signal]: odebrano set_baseline = '{code}'")
        received_commands.append(("set_baseline", code))

    def on_reset():
        print("[OPC Server Signal]: odebrano reset_baseline")
        received_commands.append(("reset_baseline", True))

    def on_cam_exposure(auto_exp, exp_us):
        print(f"[OPC Server Signal]: odebrano camera_exposure auto={auto_exp}, exp_us={exp_us}")
        received_commands.append(("camera_exposure", auto_exp, exp_us))

    def on_captures_ctrl(enabled, detected_only):
        print(f"[OPC Server Signal]: odebrano captures_control enabled={enabled}, detected_only={detected_only}")
        received_commands.append(("captures", enabled, detected_only))

    server.status_changed.connect(on_status)
    server.set_baseline_requested.connect(on_set_baseline)
    server.reset_baseline_requested.connect(on_reset)
    server.camera_exposure_control_requested.connect(on_cam_exposure)
    server.captures_control_requested.connect(on_captures_ctrl)

    print(f"Uruchamianie serwera na porcie {test_port}...")
    server.start()

    # Czekamy na wystartowanie serwera (inicjalizacja słownika węzłów asyncua trwa zwykle 2-6 s)
    t0 = time.time()
    while not server_started[0] and time.time() - t0 < 12.0:
        time.sleep(0.05)
        app.processEvents()

    if not server_started[0]:
        server.stop()
    assert server_started[0], "Serwer OPC UA nie wystartował w wyznaczonym czasie"
    print("[OK] Serwer OPC UA wystartował pomyślnie!")

    # Test asynchronicznego klienta OPC UA (emulacja Ignition 8.3)
    async def run_client_tests():
        url = f"opc.tcp://127.0.0.1:{test_port}/barcode/test"
        print(f"Łączenie klienta testowego (Ignition) do: {url}...")
        client = Client(url=url)
        async with client:
            print("[OK] Połączono klienta OPC UA!")
            endpoints = await client.get_endpoints()
            assert any(ep.EndpointUrl == url for ep in endpoints), (
                f"Serwer powinien ogłaszać endpoint {url}, otrzymano: {[ep.EndpointUrl for ep in endpoints]}"
            )
            ns_idx = await client.get_namespace_index("http://canline.vision/barcode")
            
            # Wyszukujemy węzły
            node_code = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CurrentCode"])
            node_last_code = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:LastDetectedCode"])
            node_last_code_time = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:LastDetectedCodeTime"])
            node_last_scan_ts = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:LastScanTimestamp"])
            node_match = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:IsMatch"])
            node_alarm = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:BatchAlarm"])
            node_streak = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:MismatchStreak"])
            node_heartbeat = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:Heartbeat"])
            node_cmd_set = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:Cmd_SetBaseline"])
            node_cmd_reset = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:Cmd_ResetBaseline"])

            # Nowe węzły: ekspozycja (ms / µs), monitoring CPU/RAM i Captures
            node_cam_auto = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CameraAutoExposure"])
            node_cam_exp_ms = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CameraExposureMs"])
            node_cam_exp_us = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CameraExposureUs"])
            node_cap_en = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CapturesEnabled"])
            node_cap_det = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CapturesDetectedOnly"])
            node_cap_mode = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CapturesMode"])
            node_cap_saved = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CapturesSavedCount"])
            node_cap_total = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CapturesTotalFiles"])
            node_cpu = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CpuUsagePercent"])
            node_proc_cpu = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:ProcessCpuUsagePercent"])
            node_ram_pct = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:RamUsagePercent"])
            node_ram_used = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:RamUsedMb"])
            node_ram_total = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:RamTotalMb"])
            node_proc_ram = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:ProcessRamMb"])
            node_cpu_temp = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:CpuTempC"])
            node_threads = await client.nodes.objects.get_child([f"{ns_idx}:BarcodeScanner", f"{ns_idx}:ThreadCount"])

            assert await node_cam_auto.read_value() is True
            assert abs((await node_cam_exp_ms.read_value()) - 10.0) < 1e-3
            assert await node_cam_exp_us.read_value() == 10000
            assert await node_cap_en.read_value() is False
            assert await node_cap_det.read_value() is False
            assert await node_cap_mode.read_value() == "interval"
            assert await node_cap_saved.read_value() == 3
            assert await node_cap_total.read_value() == 7

            # 1. Sprawdzenie początkowej wartości
            val_code = await node_code.read_value()
            val_last_code = await node_last_code.read_value()
            val_last_code_time = await node_last_code_time.read_value()
            assert val_last_code == ""
            assert val_last_code_time == "-"
            print(f"Odczytano CurrentCode = '{val_code}', LastDetectedCode = '{val_last_code}'")

            # 2. Publikacja wyniku detekcji z aplikacji
            print("Publikacja detekcji kodu z aplikacji do OPC UA...")
            server.publish_detection(
                code="5740700030567",
                format_str="EAN_13",
                is_match=True,
                duration_ms=45.2
            )
            server.update_batch_state(
                baseline_code="5740700030567",
                alarm=False,
                mismatch_streak=0,
                total_scans=150,
                matched=148,
                mismatched=2
            )

            # Czekamy chwilę na zapis do pętli asyncio
            await asyncio.sleep(0.3)

            read_code = await node_code.read_value()
            read_last_code = await node_last_code.read_value()
            read_last_code_time = await node_last_code_time.read_value()
            read_match = await node_match.read_value()
            assert read_code == "5740700030567", f"Błędny kod w OPC UA: {read_code}"
            assert read_last_code == "5740700030567", f"Błędny LastDetectedCode: {read_last_code}"
            assert read_last_code_time != "-" and len(read_last_code_time) >= 19
            assert read_match is True, f"Błędny status IsMatch: {read_match}"
            print(f"[OK] Klient odczytał zaktualizowany kod: '{read_code}', LastDetectedCode='{read_last_code}' ({read_last_code_time}), IsMatch={read_match}")

            # 2b. Pusta klatka (brak wykrytego kodu) zeruje CurrentCode, ale NIE nadpisuje LastDetectedCode ani LastDetectedCodeTime
            await asyncio.sleep(0.05)
            server.publish_detection(
                code="",
                format_str="",
                is_match=False,
                duration_ms=12.0
            )
            await asyncio.sleep(0.25)

            assert await node_code.read_value() == "", "Pusta klatka powinna ustawić CurrentCode na ''"
            assert await node_last_code.read_value() == "5740700030567", "LastDetectedCode nie może zniknąć po pustej klatce"
            assert await node_last_code_time.read_value() == read_last_code_time, "LastDetectedCodeTime nie może się zmienić po pustej klatce"
            assert await node_last_scan_ts.read_value() != read_last_code_time, "LastScanTimestamp powinien odświeżyć się po pustym skanie"
            print("[OK] Pusta klatka wyczyściła CurrentCode, zachowując LastDetectedCode i LastDetectedCodeTime.")

            # 2c. Kolejny wykryty kod aktualizuje LastDetectedCode oraz LastDetectedCodeTime
            await asyncio.sleep(0.05)
            server.publish_detection(
                code="5901234567893",
                format_str="EAN_13",
                is_match=False,
                duration_ms=19.4
            )
            await asyncio.sleep(0.25)
            assert await node_code.read_value() == "5901234567893"
            assert await node_last_code.read_value() == "5901234567893"
            assert await node_last_code_time.read_value() != read_last_code_time
            print("[OK] Kolejny odczyt zaktualizował LastDetectedCode i LastDetectedCodeTime.")

            # 3. Test Heartbeat (watchdog), znaczników SourceTimestamp oraz subskrypcji + diagnostyki
            dv_hb1 = await node_heartbeat.read_data_value()
            assert dv_hb1.SourceTimestamp is not None, "Heartbeat musi mieć ustawiony SourceTimestamp (UTC)"
            assert dv_hb1.StatusCode.is_good()
            hb1 = dv_hb1.Value.Value
            await asyncio.sleep(0.7)
            dv_hb2 = await node_heartbeat.read_data_value()
            hb2 = dv_hb2.Value.Value
            print(f"[OK] Heartbeat watchdog rośnie: {hb1} -> {hb2} (SourceTimestamp={dv_hb2.SourceTimestamp})")
            assert hb2 > hb1, "Heartbeat powinien inkrementować"

            dv_code = await node_code.read_data_value()
            assert dv_code.SourceTimestamp is not None, "CurrentCode musi mieć SourceTimestamp"

            # Test realnej subskrypcji na Heartbeat (jak w Ignition 8.3)
            sub_values = []

            class _SubHandler:
                def datachange_notification(self, _node, val, _data):
                    sub_values.append(val)

            sub = await client.create_subscription(200, _SubHandler())
            await sub.subscribe_data_change(node_heartbeat)
            await asyncio.sleep(0.8)
            diag = server.get_diagnostics()
            assert diag["clients"] >= 1, f"Oczekiwano >=1 klienta OPC UA, było: {diag}"
            assert diag["subscriptions"] >= 1, f"Oczekiwano >=1 aktywnej subskrypcji, było: {diag}"
            assert len(sub_values) >= 2, f"Subskrypcja powinna otrzymywać przyrosty Heartbeat, otrzymano: {sub_values}"
            await sub.delete()
            print(f"[OK] Subskrypcja OPC UA otrzymuje zmiany Heartbeat ({sub_values}); diag={diag}")

            # 4. Klient wysyła komendę zmiany wzorca z Ignition
            print("Klient zapisuje nowy kod wzorcowy do Cmd_SetBaseline...")
            await node_cmd_set.write_value("5901234567893")
            await asyncio.sleep(0.6)

            # 5. Publikacja i odczyt tagów monitoringu CPU / RAM / wątków
            server.update_system_metrics(
                cpu_system_percent=42.5,
                cpu_process_percent=18.2,
                ram_percent=61.3,
                ram_used_mb=4900.4,
                ram_total_mb=8000.0,
                process_ram_mb=245.6,
                cpu_temp_c=53.4,
                os_thread_count=41,
            )
            await asyncio.sleep(0.3)
            assert abs((await node_cpu.read_value()) - 42.5) < 1e-2
            assert abs((await node_proc_cpu.read_value()) - 18.2) < 1e-2
            assert abs((await node_ram_pct.read_value()) - 61.3) < 1e-2
            assert abs((await node_ram_used.read_value()) - 4900.4) < 1e-2
            assert abs((await node_ram_total.read_value()) - 8000.0) < 1e-2
            assert abs((await node_proc_ram.read_value()) - 245.6) < 1e-2
            assert abs((await node_cpu_temp.read_value()) - 53.4) < 1e-2
            assert await node_threads.read_value() == 41
            print("[OK] Tagi monitoringu CPU / RAM / ThreadCount działają poprawnie.")

            # 6. Klient przełącza kamerę na Manual i ustawia ekspozycję w ms (5.0 ms -> 5000 µs), a potem w µs (2500 µs -> 2.5 ms)
            await node_cam_auto.write_value(False)
            await node_cam_exp_ms.write_value(5.0)
            await asyncio.sleep(0.7)
            assert await node_cam_auto.read_value() is False
            assert abs((await node_cam_exp_ms.read_value()) - 5.0) < 1e-3
            assert await node_cam_exp_us.read_value() == 5000

            await node_cam_exp_us.write_value(2500)
            await asyncio.sleep(0.7)
            assert abs((await node_cam_exp_ms.read_value()) - 2.5) < 1e-3
            assert await node_cam_exp_us.read_value() == 2500
            print("[OK] Zdalna zmiana ekspozycji z Ignition (ms i µs + przełączenie Auto/Manual) OK.")

            # 7. Klient włącza zbieranie zdjęć tylko dla zeskanowanych kodów (detection_only)
            await node_cap_det.write_value(True)
            await node_cap_en.write_value(True)
            await asyncio.sleep(0.7)
            assert await node_cap_en.read_value() is True
            assert await node_cap_det.read_value() is True
            assert await node_cap_mode.read_value() == "detection_only"
            print("[OK] Zdalna aktywacja zbierania zdjęć (CapturesEnabled + CapturesDetectedOnly) OK.")

    # Uruchamiamy testy klienta w asyncio
    asyncio.run(run_client_tests())

    # Przetwarzamy sygnały Qt
    for _ in range(10):
        time.sleep(0.05)
        app.processEvents()

    # Sprawdzamy czy odebrano sygnał
    assert len(received_commands) > 0, "Serwer powinien wyemitować sygnał po zapisie komendy przez klienta"
    cmd_name, cmd_val = received_commands[0]
    assert cmd_name == "set_baseline" and cmd_val == "5901234567893"
    assert ("camera_exposure", False, 5000) in received_commands, f"Brak komendy 5.0 ms: {received_commands}"
    assert ("camera_exposure", False, 2500) in received_commands, f"Brak komendy 2500 µs: {received_commands}"
    assert ("captures", True, True) in received_commands, f"Brak komendy captures detection_only: {received_commands}"
    print(f"[OK] Aplikacja poprawnie odebrała rozkazy z Ignition: {received_commands}")

    # Zatrzymanie serwera
    print("Zatrzymywanie serwera OPC UA...")
    server.stop()
    print("[OK] Serwer zatrzymany czysto.")
    print("=== TEST SERWERA OPC UA ZAKOŃCZONY SUKCESEM! ===")


def test_opc_ua_default_endpoint_and_unavailable_ip_retry():
    print("=== Test domyślnego endpointu OPC UA (192.168.4.25) i oczekiwania na interfejs ===")
    app = QApplication.instance() or QApplication(sys.argv)

    default_srv = OpcUaServerThread()
    assert default_srv.host == "192.168.4.25"
    assert default_srv.port == 4840
    assert default_srv.endpoint == "opc.tcp://192.168.4.25:4840/barcode/server"

    # Symulacja braku adresu IP na maszynie lokalnej (RFC 5737 TEST-NET-1)
    waiting_srv = OpcUaServerThread(
        port=4849,
        endpoint_path="/barcode/server",
        host="192.0.2.25",
        bind_retry_interval_s=0.1,
    )
    statuses = []
    waiting_srv.status_changed.connect(lambda running, msg: statuses.append((running, msg)))

    waiting_srv.start()
    deadline = time.monotonic() + 3.0
    while not statuses and time.monotonic() < deadline:
        time.sleep(0.05)
        app.processEvents()

    assert len(statuses) >= 1, "Powinien wyemitować status oczekiwania na niedostępny interfejs"
    assert statuses[0][0] is False
    assert "192.0.2.25:4849" in statuses[0][1]

    # Wywołania publikacji w trakcie oczekiwania nie mogą rzucać wyjątków
    waiting_srv.publish_detection("5901234567893", "EAN_13", True, 10.0)
    waiting_srv.update_batch_state("5901234567893", False, 0, 1, 1, 0)
    waiting_srv.update_camera("OAK-1")

    t_stop0 = time.monotonic()
    waiting_srv.stop()
    stop_elapsed = time.monotonic() - t_stop0
    assert not waiting_srv.isRunning(), "Wątek OPC UA powinien zatrzymać się czysto w trakcie oczekiwania"
    assert stop_elapsed < 2.0, f"Zatrzymanie w trakcie oczekiwania trwało zbyt długo: {stop_elapsed:.2f}s"
    print(f"[OK] Domyślny endpoint: {default_srv.endpoint}; oczekiwanie na brakujące IP i czysty stop ({stop_elapsed:.2f}s) OK!")


if __name__ == "__main__":
    test_opc_ua_server_full_integration()
    test_opc_ua_default_endpoint_and_unavailable_ip_retry()
