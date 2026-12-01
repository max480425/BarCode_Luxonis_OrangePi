# Podsumowanie prac — 29.11.2026

Dokument podsumowuje zmiany wprowadzone w projekcie **BarCode_Luxonis_OrangePi** w dniu **29.11.2026**, wnioski z diagnostyki integracji z **Ignition 7.9.12** na Orange Pi 5 oraz bieżący stan repozytorium i testów.

---

## 1. Dedykowany drugi port Ethernet (`192.168.4.25`) dla serwera OPC UA

* **`src/opc_server.py`:**
  * Dodano konfigurację docelowego interfejsu sieciowego przez parametr `host` (domyślnie `192.168.4.25`, port `4840`, ścieżka `/barcode/server` → endpoint `opc.tcp://192.168.4.25:4840/barcode/server`).
  * Dodano nieblokujące sondowanie gniazda (`_probe_bind`) i automatyczne ponawianie próby uruchomienia co `bind_retry_interval_s` (`3.0 s`), dzięki czemu start aplikacji przed podniesieniem drugiego portu Ethernet po restarcie Orange Pi nie kończy się błędem krytycznym ani zawieszeniem GUI.
  * Dodano flagę gotowości `_ready` oraz bezpieczne planowanie zapisów (`_schedule_coroutine`), aby aktualizacje z kamery/GUI podczas oczekiwania na interfejs były bezpiecznie pomijane.
* **Konfiguracja i UI:**
  * `src/storage_manager.py` i `config.json`: dodano domyślny klucz `opc_ua_host: "192.168.4.25"` (oraz `opc_ua_enabled`, `opc_ua_port`).
  * `src/gui/main_window.py`: dodano odczyt zmiennych środowiskowych `OPC_UA_HOST`, `OPC_UA_PORT`, `OPC_UA_ENDPOINT_PATH` z fallbackiem na `config.json`, zapisywanie `opc_ua_host` oraz synchronizację nazwy kamery i stanu partii po faktycznym starcie serwera OPC UA.
  * `src/gui/batch_panel.py`: `update_opc_status()` wyświetla teraz pełny `host:port` (np. `192.168.4.25:4840 [Aktywny]`) oraz pomarańczowy status podczas oczekiwania na interfejs sieciowy.
* **Środowisko uruchomieniowe i dokumentacja:**
  * `docker-compose.yml`, `setup_orangepi.sh`, `DOCKER_ORANGEPI.md`, `README.md`: ustawiono `OPC_UA_HOST=192.168.4.25`, `OPC_UA_PORT=4840`, sprawdzanie interfejsów na hoście Orange Pi i zaktualizowano instrukcje wdrożenia.

---

## 2. Izolacja sieciowa portów VNC / noVNC (`192.168.50.10`) od portu OPC UA (`192.168.4.25`)

Aby drugi port Ethernet (`192.168.4.25`) obsługiwał wyłącznie ruch OPC UA, a zdalny pulpit działał na pierwszym porcie (`192.168.50.10`):

* **`src/network_utils.py` (nowy moduł):**
  * `select_novnc_bind_host()` i `resolve_novnc_host_with_wait()`: wybór interfejsu nasłuchu z wykluczeniem `OPC_UA_HOST` (`192.168.4.25`), pętli lokalnej i interfejsów wirtualnych, z priorytetem dla interfejsów przewodowych przed Wi-Fi oraz bezpiecznym fallbackiem do `127.0.0.1`.
  * `wait_until_bindable()` (`--wait-bind`): oczekiwanie w kontenerze na gotowość adresu IP przed uruchomieniem usług (`EADDRNOTAVAIL`), przy natychmiastowym przerwaniu jeśli port jest już zajęty (`EADDRINUSE`).
* **`docker/entrypoint.sh` i `docker-compose.yml`:**
  * Ustawiono domyślnie `NOVNC_HOST=192.168.50.10` (port `6080`) oraz `VNC_LISTEN=192.168.50.10` (port `5900`).
  * Dodano funkcję `start_vnc_and_novnc` z oczekiwaniem na adres `192.168.50.10` przed startem `x11vnc` i `websockify` oraz czytelnym logowaniem błędów rozruchowych.
  * W `DOCKER_ORANGEPI.md` i `setup_orangepi.sh` dopisano opcjonalne reguły `ufw` na hoście Ubuntu, jeśli trzeba dodatkowo odciąć usługi systemowe (np. SSH) na `192.168.4.25`.

---

## 3. Utwardzenie serwera OPC UA (`src/opc_server.py`) i diagnostyka połączeń

* **`src/opc_server.py` (zmiany lokalne w working tree):**
  * Dodano helper `_make_data_value()` nadający wszystkim tagom spójny `StatusCode=Good` oraz `SourceTimestamp` w UTC (wcześniej część tagów, w tym `Heartbeat`, miała `SourceTimestamp=None`).
  * Ustawiono jawnie `server.set_security_policy([ua.SecurityPolicyType.NoSecurity])` oraz podniesiono `server.iserver.max_session_timeout_ms = 3_600_000`.
  * Włączono gniazdowy `SO_KEEPALIVE` (`TCP_KEEPIDLE=15`, `TCP_KEEPINTVL=5`, `TCP_KEEPCNT=3`) na socketach `BinaryServer`.
  * Zabezpieczono cykliczne operacje I/O pętli `Heartbeat` limitem `asyncio.wait_for(_tick_io(), timeout=2.0)`.
  * Dodano metodę `get_diagnostics()` oraz logowanie zmian liczby klientów/subskrypcji, wykrywania niespodziewanie zakończonych zadań subskrypcji (`sub._task.done()`) i okresowy wpis watchdog co `5 min`.
* **`src/gui/main_window.py`:**
  * Rozszerzono `_collect_app_telemetry()` o wyświetlanie w oknie **Monitor zasobów** wartości `HB`, liczby klientów oraz aktywnych subskrypcji OPC UA.

---

## 4. Diagnostyka problemu w Ignition 7.9.12 i wdrożone rozwiązanie

* **Ustalenia z logów kontenera oraz testów z Ignition 7.9.12:**
  * W zebranych logach serwera `asyncua` zaobserwowano scenariusz, w którym po ustaniu zapytań `PublishRequest` wygasały subskrypcje (`Subscription has expired, publish cycle count > lifetime count`), a po `120.0 s` bezczynności wygasała sesja.
  * Podczas testów odłączania/podłączania zasilania Orange Pi ustalono kluczowy mechanizm: w Gatewayu Ignition 7.9.12 status połączenia wracał na `Connected`, w **OPC Quick Client → Subscribe** tagi aktualizowały się poprawnie (nowa subskrypcja), natomiast istniejące tagi w **Designerze** pozostawały zamrożone.
  * Przyczyną jest zachowanie starszego stosu OPC UA w **Ignition 7.9.12** (legacy OPC Foundation Java Stack; Eclipse Milo wprowadzono dopiero od Ignition 8.0+): po restarcie serwera `asyncua` poprzednie sesje i subskrypcje w RAM wygasają, a mechanizm synchronizacji subskrypcji w 7.9.12 często nie odtwarza automatycznie `MonitoredItems` dla tagów Tag Providera mimo połączenia ze statusem `Connected`.
* **Zastosowane rozwiązanie po stronie Ignition 7.9.12:**
  * Przestawiono **Scan Class** używaną dla tagów skanera z trybu `Subscribed` na **`OPC Data Mode = Read`**, dzięki czemu po restarcie Orange Pi lub zakłóceniu sieciowym tagi odświeżają się cyklicznie przez bezpośrednie żądania `Read` bez zawieszania długotrwałych subskrypcji.
* **Analiza zmienności `ScanDurationMs` (`50–100 ms` vs `3–4 s`):**
  * `ScanDurationMs` mierzy czas wykonania `BarcodeEngine.detect()` w `src/barcode_engine.py` i aktualizuje się po każdym analizowanym kadrze (także przy braku kodu).
  * `50–100 ms` występuje przy wczesnym odczycie w **Etapie 1** (`zxingcpp.read_barcodes`).
  * Czasy rzędu `3–4 s` pojawiają się, gdy Etap 1 nie odczyta kodu (np. puste ROI, odbicia światła, rozmycie) i uruchamia się pełny fallback: wyszukiwanie do 3 kandydatów paskowych, dekonwolucja Wienera FFT (`5` wartości `sigma` × `4` wartości `snr` × `2` binaryzatory = do `40` prób na kandydata), CLAHE/Unsharp Mask, dodatkowy pełny Wiener dla ROI `< 950 px` w dwóch orientacjach (`V`/`H`) oraz Etap 3.

---

## 5. Weryfikacja i stan repozytorium

### Testy uruchomione po zmianach (wszystkie zakończone kodem wyjścia `0`):
* `.\.venv\Scripts\python.exe tests\test_opc_server.py` (m.in. endpoint domyślny `192.168.4.25:4840`, oczekiwanie na niedostępny interfejs, `SourceTimestamp`, subskrypcja `Heartbeat`, `get_diagnostics()` i zapis `Cmd_SetBaseline`)
* `.\.venv\Scripts\python.exe tests\test_crossplatform_fixes.py` (m.in. przekazywanie `OPC_UA_HOST` / `opc_ua_host`, selekcja interfejsu noVNC z wykluczeniem `192.168.4.25`, `wait_until_bindable`)
* `.\.venv\Scripts\python.exe tests\test_components.py`
* `.\.venv\Scripts\python.exe tests\test_ui_and_monitor.py`

### Stan Git w chwili utworzenia podsumowania:
* **Zacommitowane dziś na `main`:**
  * `deae10b` — konfiguracja drugiego portu Ethernet `192.168.4.25` pod endpoint OPC UA
  * `6bd3b6b` — izolacja VNC/noVNC na pierwszym porcie `192.168.50.10` i `src/network_utils.py`
* **Pozostaje lokalnie w working tree (do commita i przebudowania na Orange Pi, jeśli jeszcze nie wgrane):**
  * `src/opc_server.py`
  * `src/gui/main_window.py`
  * `tests/test_opc_server.py`
  * *(oraz ten dokument `29_11_2026_podsumowanie.md`)*
