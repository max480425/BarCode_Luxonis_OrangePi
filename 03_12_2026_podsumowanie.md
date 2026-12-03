# Podsumowanie prac — 03.12.2026

Dokument podsumowuje zmiany wprowadzone w projekcie **BarCode_Luxonis_OrangePi** w dniu **03.12.2026** (commity `4bec6ba`, `8d0347e`, `8361134` na gałęzi `main`) oraz wyniki weryfikacji testowej.

---

## 1. Rozbudowa serwera OPC UA (`src/opc_server.py`) i integracja dwukierunkowa z Ignition

* **Monitoring zasobów systemowych i procesu (tagi Read-Only w `BarcodeScanner`):**
  * Dodano węzły: `CpuUsagePercent`, `ProcessCpuUsagePercent`, `RamUsagePercent`, `RamUsedMb`, `RamTotalMb`, `ProcessRamMb`, `CpuTempC` (`Double`) oraz `ThreadCount` (`UInt32`).
  * Dodano metodę `OpcUaServerThread.update_system_metrics(...)` wywoływaną przez `MainWindow._apply_sys_metrics_snapshot()` przy każdym odświeżeniu monitora zasobów.
* **Zdalne sterowanie ekspozycją kamery (tagi Writable):**
  * Dodano węzły: `CameraAutoExposure` (`Boolean`), `CameraExposureMs` (`Double`) oraz `CameraExposureUs` (`Int64`).
  * Wprowadzono spójne przeliczanie jednostek `ms ↔ µs` oraz ograniczanie zakresu do `50..33000 µs` (`MIN_EXPOSURE_US` / `MAX_EXPOSURE_US`, helpery `_clamp_exposure_us`, `_us_to_ms`, `_ms_to_us`).
  * Zastosowano zmienne cienia (`_shadow_auto_exposure`, `_shadow_exposure_us`, `_shadow_exposure_ms`) zapobiegające zapętleniu odczyt/zapis między GUI a serwerem OPC UA.
  * Dodano sygnał `camera_exposure_control_requested(bool, int)` obsługiwany w `MainWindow._on_opc_camera_exposure_control()` oraz metodę `CameraControls.apply_exposure_from_external()`.
* **Zdalne sterowanie zbieraniem zdjęć / Captures:**
  * Dodano węzły Writable: `CapturesEnabled` (`Boolean`), `CapturesDetectedOnly` (`Boolean`) oraz Read-Only: `CapturesMode` (`String`: `"interval"` / `"detection_only"`), `CapturesSavedCount` (`UInt32`), `CapturesTotalFiles` (`UInt32`).
  * Dodano sygnał `captures_control_requested(bool, bool)` obsługiwany w `MainWindow._on_opc_captures_control()`, synchronizację z GUI (`BatchPanel.set_autosave_state()`, `VideoWidget.set_photo_collection_status()`) oraz metodę `OpcUaServerThread.update_captures_state(...)`.

---

## 2. Optymalizacja silnika detekcji kodów kreskowych (`src/barcode_engine.py`)

* **Odróżnianie pasków kodu od napisów/logo i refleksów metalicznych:**
  * Dodano statyczną metodę `_measure_stripe_metrics(sub_gray, orient)`, która bada gęstość przejść w 5 przekrojach (`0.30, 0.42, 0.50, 0.58, 0.70`) oraz korelację sąsiednich linii (`np.corrcoef`), premiując regularne kody kreskowe względem kontrastowych napisów na puszkach.
  * W `_find_barcode_candidates()` wprowadzono odcinanie pojedynczych odblasków metalicznych przed normalizacją (`percentile 99.6` / `0.35 * max`), dwustopniowe progowanie (`(94, 160.0)` i `(88, 65.0)`) z operacjami `MORPH_CLOSE` + `MORPH_OPEN`, deduplikację nakładających się prostokątów (`> 0.60` pokrycia) oraz ranking kandydatów uwzględniający gęstość przejść i korelację pasków (`max_candidates=3`).
* **Szybka ścieżka przed dekonwolucją Wienera i budżet czasowy `max_fallback_ms`:**
  * Dodano parametr `max_fallback_ms` w `BarcodeEngine.__init__` (ustawiony finalnie na `450.0 ms`, minimum `100.0 ms`) oraz kontrolę `fallback_deadline` we wszystkich etapach fallbacku.
  * Dodano metodę `_enhance_and_read_fast()` (CLAHE + Unsharp Mask w `1x` oraz `2x` `INTER_CUBIC` dla wycinków `< 950 px`).
  * Dla top-2 kandydatów (`candidates[:2]`, padding min. `70 px` / `0.55`) wykonywana jest kolejno szybka ścieżka i 1D dekonwolucja Wienera przed przejściem do kolejnego kandydata.
  * W `_wiener_deconvolve_and_read()` zmniejszono pionowe wygładzenie z `(1, 17)` do `(1, 11)` i ograniczono przeszukiwanie z 20 kombinacji (`5 sigma × 4 snr`) do 12 (`sigma=(1.7, 2.2, 2.8, 1.4)`, `snr=(0.01, 0.02, 0.005)`) z przerwaniem po przekroczeniu `deadline`.
  * W Etapie 2C zawężono bezpośredniego Wienera na całym ROI do bardzo ciasnych wycinków (`not padded_subs and max(h_roi, w_roi) < 650`), a w Etapie 3 dodano sprawdzenie `fallback_deadline`.
* **Przetwarzanie samego wycinka ROI bez kopiowania pełnej klatki:**
  * Wydzielono metodę `detect_roi(roi_crop, roi_bounds_px, _t_start=None)` z `detect(frame_full)`. Gdy auto-zapis zdjęć jest wyłączony, `MainWindow` przekazuje do wątku roboczego wyłącznie wycinek ROI.
  * W `BarcodeEngine.__init__` wywołano `cv2.setNumThreads(1)`, aby zapobiec tworzeniu zagnieżdżonych pul wątków OpenCV.

---

## 3. Sterowanie kamerą USB: ostrość (Focus) i Gain (`src/camera_stream.py`, `src/gui/camera_controls.py`, `src/storage_manager.py`)

* **Ręczny i automatyczny Focus dla kamer USB UVC (np. Logitech C922):**
  * W `CameraWorker` dodano obsługę parametrów `usb_autofocus` (domyślnie `True`) i `usb_focus` (`0..255`), metodę `update_usb_focus(autofocus, focus_val)` oraz `_apply_opencv_focus(cap)` ustawiającą `cv2.CAP_PROP_AUTOFOCUS` i `cv2.CAP_PROP_FOCUS` (z ponownym wymuszeniem po pierwszej klatce w trybie manualnym).
  * W `CameraControls` dodano sekcję `usb_focus_container` widoczną wyłącznie dla kamer USB: checkbox `Auto Focus (USB)` (`chk_usb_autofocus`), suwak `slider_usb_focus`, pole `spin_usb_focus` (`0..255`) i sygnał `usb_focus_changed(bool, int)`.
  * W `StorageManager` i `MainWindow` dodano trwałe zapisywanie i odtwarzanie kluczy `usb_autofocus` i `usb_focus` w `config.json`.
* **Sterowanie Gain dla kamer USB:**
  * W `CameraWorker._apply_opencv_exposure()` dodano mapowanie parametru `iso` (`100..1600`) na `cv2.CAP_PROP_GAIN` (`0..255`) zarówno dla V4L2 (Linux), jak i DirectShow (Windows).
  * W `CameraControls._update_camera_mode_ui()` odblokowano suwak/pole `iso_container` dla kamer USB przy ekspozycji manualnej z etykietą `"Czułość ISO / Gain (USB):"`.

---

## 4. Płynność interfejsu GUI, eliminacja przycinania i trwałe pule wątków (`src/camera_stream.py`, `src/gui/`, `src/batch_manager.py`)

* **Backpressure i pacing podglądu w `CameraWorker`:**
  * Dodano koalescencję klatek podglądu (`set_preview_coalescing`, `notify_preview_processed`, `_try_acquire_preview_slot`, `_emit_preview_if_ready`), włączoną w `MainWindow`.
  * Ograniczono częstotliwość emisji podglądu GUI do ~15 FPS (`_preview_min_interval_s = 1.0 / 15.0`), zmniejszono szerokość ramki podglądu z `1280 px` do `960 px` oraz wprowadzono watchdog slotu podglądu `2.0 s` (`_preview_in_flight_count` maks. 2). Detektor kodów nadal otrzymuje najświeższą pełną klatkę przez `_latest_full_frame`.
  * W `MainWindow._on_frame_ready()` wywołanie `notify_preview_processed()` zabezpieczono w bloku `finally`.
* **Trwałe pule `ThreadPoolExecutor(max_workers=1)` w `MainWindow`:**
  * Zastąpiono tworzenie nowych wątków `threading.Thread` przy każdym skanie i zapisie przez `_detect_executor` (`BarcodeWorker`) oraz `_snapshot_executor` (`SnapshotSaveWorker`).
  * Dodano trzecią pulę `_monitor_executor` (`SysMonitorWorker`) i sygnał `_sig_sys_metrics_ready`, dzięki czemu odczyt metryk CPU/RAM/wątków oraz liczby plików w `captures/` na ticku `sys_mon_timer` (`1500 ms`) nie blokuje głównego wątku GUI.
  * Wszystkie pule są zamykane przez `shutdown(wait=True, cancel_futures=True)` w `closeEvent()`.
* **Ochrona przed saturacją CPU/GIL przy przełączaniu interwałów (1 / 2 / 5 FPS):**
  * W `MainWindow._on_detection_tick()` dodano krótki odstęp `0.12 s` po ciężkim skanie fallbackowym (`_last_scan_was_heavy = result.duration_ms > 150.0`), zapobiegający blokowaniu pętli zdarzeń przy szybkich interwałach (np. `0.2 s`).
  * Zmieniono zapis konfiguracji przy zmianie interwału (`_on_interval_changed`) na zdebouncowany (`immediate=False`, `350 ms`).
  * Dodano cache `_cached_captures_dir_count` dla okna monitora zasobów i zwalnianie `result.roi_crop = None` po przetworzeniu wyniku detekcji.
* **Optymalizacja renderowania widżetów Qt:**
  * Dodano wspólny konwerter `bgr_to_qimage_rgb32()` w `src/gui/video_widget.py` (używany też w `src/gui/zoom_widget.py`) tworzący natywny `QImage.Format.Format_RGB32`.
  * W `VideoWidget.update_frame()` zastosowano pre-skalowanie klatki w OpenCV do `target_rect` i bezpośredni blit `drawImage(target_rect.topLeft(), ...)` w `paintEvent()`.
  * Wstępnie zcache'owano czcionki `QFont` w `VideoWidget` i `ZoomWidget`, wyłączono `Antialiasing` przy rysowaniu rastra wideo oraz naprawiono animację linii skanującej (`80 ms`, krok `0.14`, flaga `_anim_ran_for_scan` zapobiegająca dublowaniu animacji po wolnym skanie).
  * W `ZoomWidget` ograniczono przeliczanie jasności i ostrości (Laplacian) do maks. raz na `0.20 s`.
  * W `BatchManager` dodano `history_version`, dzięki czemu `BatchPanel.update_stats()` pomija przebudowę `QTableWidget`, gdy historia nie uległa zmianie, a przy zmianach wyłącza przerysowywanie przez `setUpdatesEnabled(False/True)`.
  * W `MainWindow._apply_dark_theme()` dodano spójny styl dla `QCheckBox`.

---

## 5. Konteneryzacja, limit wątków ARM64 i strefa czasowa hosta (`Dockerfile`, `docker-compose.yml`, `src/app.py`)

* **Ograniczenie pul wątków BLAS / OpenMP dla Orange Pi 5 (ARM64):**
  * W `Dockerfile` i `docker-compose.yml` ustawiono `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, `NUMEXPR_NUM_THREADS=1`.
  * W `src/app.py` (przed importami `numpy`/`OpenCV`) ustawiono domyślne wartości `"1"` dla powyższych zmiennych oraz `VECLIB_MAXIMUM_THREADS`.
* **Dziedziczenie strefy czasowej z hosta:**
  * W `docker-compose.yml` dodano montowanie `/etc/localtime:/etc/localtime:ro`, zmieniono `TZ=Europe/Warsaw` na `TZ=:/etc/localtime` oraz dodano montowanie wolumenów `./src:/app/src` i `./tests:/app/tests`.
  * W `src/app.py` dodano funkcję `configure_host_timezone()`, która dla `TZ` ustawionego na `:/etc/localtime`, `/etc/localtime` lub `HOST` (gdy plik `/etc/localtime` istnieje) usuwa `TZ` i wywołuje `time.tzset()`.

---

## 6. Testy i bieżący stan repozytorium

### Nowe i rozszerzone testy jednostkowe / integracyjne:
* `tests/test_components.py`: dodano `test_barcode_candidate_prioritizes_stripes_over_text_and_respects_budget()` (priorytet kodu nad napisem `"CARLSBERG"` i kontrola budżetu czasowego fallbacku).
* `tests/test_opc_server.py`: dodano `_pick_test_port()`, wydłużono timeout startu serwera do `12.0 s` i rozszerzono testy o tagi CPU/RAM/ThreadCount, zdalne ustawianie ekspozycji (`ms` i `µs`, Auto/Manual) oraz zdalne sterowanie `CapturesEnabled` / `CapturesDetectedOnly`.
* `tests/test_crossplatform_fixes.py`: dodano `test_host_timezone_override()`.
* `tests/test_ui_and_monitor.py`: dodano `test_executor_reuse_preview_coalescing_and_usb_focus_persistence()`, `test_mainwindow_opc_exposure_captures_and_sysmon_sync()` oraz `test_interval_switching_anti_stutter_and_ui_optimizations()`.

### Weryfikacja uruchomiona w `.venv` po ostatnim commicie (`8361134`) — wszystkie testy zakończone z kodem `0`:
* `.\.venv\Scripts\python.exe tests\test_components.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_crossplatform_fixes.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_opc_server.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_ui_and_monitor.py` — **PASS** (`EXIT=0`)

### Stan Git (`main`, zsynchronizowana z `origin/main`):
* **Dzisiejsze commity (03.12.2026):**
  * `4bec6ba` — rozbudowa OPC UA (monitoring zasobów, ekspozycja, captures), szybka ścieżka + budżet `BarcodeEngine`, focus/gain USB, pule wątków, koalescencja podglądu, optymalizacje GUI i limity wątków Docker/ARM64.
  * `8d0347e` — dziedziczenie strefy czasowej hosta (`/etc/localtime`) w `src/app.py` i `docker-compose.yml` + test.
  * `8361134` — `detect_roi()`, budżet fallbacku `450 ms`, wspólny konwerter `bgr_to_qimage_rgb32`, asynchroniczny `SysMonitorWorker`, pacing podglądu ~15 FPS (`960 px`), anty-stutter przy przełączaniu 1/2/5 FPS, `history_version` w `BatchPanel` i testy.
* **Working tree:** czyste przed utworzeniem niniejszego dokumentu (`03_12_2026_podsumowanie.md`).
