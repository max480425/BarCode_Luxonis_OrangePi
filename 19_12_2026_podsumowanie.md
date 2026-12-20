# Podsumowanie prac — 19.12.2026

Dokument podsumowuje zmiany wprowadzone w projekcie **BarCode_Luxonis_OrangePi** w dniu **19.12.2026** (bieżące zmiany w working tree na gałęzi `main`, oparte na commicie `e128912`) oraz wyniki weryfikacji testowej. Łącznie zmodyfikowano **15** plików źródłowych i testowych (`+818 / -415` linii wg `git diff --stat`).

---

## 1. Wybór trybu strumienia kamery USB i kontrolki V4L2 przeciw rozmyciu w ruchu

* **`src/camera_stream.py`:**
  * Dodano słownik `USB_STREAM_MODES` obsługujący trzy profile `1920×1080` oraz helper `normalize_usb_stream_mode()` (z bezpiecznym fallbackiem do `"mjpg_15"`):
    * `"mjpg_15"` — `MJPG 1920×1080 @ 15 FPS` (nowy tryb domyślny: mniejsze obciążenie CPU na Orange Pi, wyższa jakość klatek JPEG i zapas klatek do selekcji ostrości),
    * `"mjpg_30"` — `MJPG 1920×1080 @ 30 FPS`,
    * `"yuyv_5"` — `YUYV 1920×1080 @ 5 FPS` (strumień nieskompresowany; w `_apply_opencv_stream_settings()` na platformach nie-linuksowych mapowany na `YUY2`).
  * Dodano funkcję `_set_linux_v4l2_control(device_path, ctrl_id, value)` wywołującą `VIDIOC_S_CTRL` (`0xC008561C`) bezpośrednio przez `fcntl.ioctl` bez uruchamiania podprocesów.
  * Wydzielono metodę `CameraWorker._apply_opencv_stream_settings(cap, device_path)`: ustawia `CAP_PROP_FOURCC`, `CAP_PROP_BUFFERSIZE=1` (na Linuksie), rozdzielczość `1920×1080`, `CAP_PROP_FPS`, wyłącza `CAP_PROP_BACKLIGHT=0`, a na Linuksie zeruje kontrolki `V4L2_CID_EXPOSURE_AUTO_PRIORITY` (`0x009A0903`) i `V4L2_CID_BACKLIGHT_COMPENSATION` (`0x0098091C`), aby kamera USB (np. Logitech C922) nie obniżała samoczynnie FPS i nie wprowadzała rozmycia w ruchu.
  * Dodano parametr `usb_stream_mode: str = "mjpg_15"` w `CameraWorker.__init__`, metodę `update_usb_stream_mode()` oraz obsługę flag `_pending_stream_reopen` / `reopen_requested` w `_run_opencv()` — zmiana trybu natychmiast zamyka i ponownie otwiera `cv2.VideoCapture` bez opóźnienia `1.2 s` i bez fałszywego statusu rozłączenia.
  * W `_resolve_opencv_target()` rozszerzono rozpoznawanie generycznej nazwy kamery USB o angielski prefiks `"usb camera"` obok `"kamera usb"`.
* **UI i konfiguracja (`src/gui/camera_controls.py`, `src/gui/main_window.py`, `src/storage_manager.py`):**
  * W `StorageManager.load_config()` dodano domyślny klucz `"usb_stream_mode": "mjpg_15"`.
  * W `CameraControls` dodano kontener `usb_stream_container` (widoczny tylko dla kamer USB), listę rozwijaną `combo_usb_stream`, sygnał `usb_stream_mode_changed(str)` i slot `_on_usb_stream_mode_changed()`.
  * W `MainWindow` podpięto sygnał `usb_stream_mode_changed` do `_on_usb_stream_mode_changed()`, przekazano `usb_stream_mode` do `CameraWorker` i `CameraControls` oraz dodano jego zapis w `_save_current_config()`. Dopasowano także proporcje `left_splitter` (`bottom_h = min(430, max(380, int(target_h * 0.48)))`), aby pomieścić dodatkowy wiersz kontrolek.

---

## 2. Selekcja najostrzejszej klatki („Lucky Imaging”) i optymalizacja `BarcodeEngine`

* **Bufor ostatnich klatek w `CameraWorker` (`src/camera_stream.py`):**
  * Dodano bufor kołowy `_recent_frames: Deque[Tuple[float, np.ndarray]] = deque(maxlen=4)`, zasilany w `_run_opencv()` i `_run_luxonis()` oraz czyszczony w `_clear_latest_frame()`.
  * Dodano metodę `get_recent_frames(max_age_s=0.25, max_count=4)` zwracającą referencje do świeżych klatek bez przedwczesnego kopiowania pełnych obrazów (z fallbackiem do `_latest_full_frame`).
* **Wybór ostrości i przyspieszenie detekcji (`src/barcode_engine.py`):**
  * Dodano metodę `compute_raw_sharpness(roi_img)` liczącą wariancję Laplasjanu po `GaussianBlur((3, 3), 0.8)` **bez** rozciągania kontrastu `NORM_MINMAX` (ze skalowaniem `0.5x` dla boku `> 1200 px`), dzięki czemu puste klatki o niskim kontraście nie wzmacniają szumu ponad rzeczywiste obiekty.
  * Dodano `select_sharpest_frame(frames)` oraz `select_sharpest_roi_crop(frames)` wybierające klatkę o najwyższej surowej ostrości w aktywnym ROI (przy remisie `>=` wygrywa nowsza klatka).
  * Dodano `set_max_fallback_ms(max_fallback_ms)` (minimum `80.0 ms`).
  * W `detect_roi()` dodano szybkie pomijanie ciężkich etapów dla całkowicie płaskiego tła (`(float(gray.max()) - float(gray.min())) < 10.0`) oraz w Etapie 3 warunek `candidates or float(small_sharp.std()) >= 4.5`.
  * W `_find_barcode_candidates()` dostosowano progi pod małe kody w 1080p: zmieniono skalę (`0.25` powyżej `2000 px`, `0.5` powyżej `750 px` zamiast `1200`/`600`), zmniejszono `min_dim` (`max(10, int(26 * scale))`), `min_area` (`max(140, int(1500 * (scale ** 2)))`) oraz `open_dim` (`max(3, int(10 * scale) | 1)`).
  * W `_enhance_and_read_fast()` dodano parametr `orient: Optional[str] = None` — kandydat poziomy (`orient == "H"`) jest obracany przez `cv2.ROTATE_90_CLOCKWISE` przy wyłączonym `try_rotate`, a jego współrzędne są przeliczane z powrotem w `_convert_zxing_results(..., rotated_90_cw=rot90, orig_sub_w=orig_w, orig_sub_h=orig_h)`.
  * W `_wiener_deconvolve_and_read()` zaktualizowano wartości `sigma` na `(1.6, 2.0, 2.6, 1.3)`.
* **Integracja w `MainWindow` (`src/gui/main_window.py`):**
  * W `_apply_detection_interval()` ustawiany jest budżet `max_fallback_ms = 180.0` dla szybkiego trybu `5 FPS` (`0.0 < interval_s <= 0.3`) oraz `450.0` dla pozostałych trybów.
  * W `_on_detection_tick()` pobierane są ostatnie klatki przez `get_recent_frames(max_age_s=0.25, max_count=4)`, a następnie przekazywana jest najostrzejsza pełna klatka (`select_sharpest_frame` przy aktywnym auto-zapisie) lub sam wycinek ROI (`select_sharpest_roi_crop` przy wyłączonym auto-zapisie).
  * W `_on_detection_done()` podniesiono próg oznaczania ciężkiego skanu (`_last_scan_was_heavy = result.duration_ms > 200.0` zamiast `150.0 ms`).

---

## 3. Pełne przejście interfejsu, statusów i logów na język angielski

* **Warstwa aplikacji i usług (`src/app.py`, `src/camera_stream.py`, `src/opc_server.py`, `src/system_monitor.py`):**
  * `src/app.py`: zmieniono komunikaty startu/zamknięcia oraz ustawiono nazwę aplikacji Qt `"Barcode Verifier"` i organizację `"CanLine Vision"`.
  * `src/camera_stream.py` i `src/opc_server.py`: przetłumaczono logi oraz emitowane komunikaty statusów i błędów (np. `"Waiting for {host}:{port}..."`, `"Server stopped"`, `"Initializing..."`, `"Disconnected"`, `"No Luxonis camera"`).
  * `src/system_monitor.py`: przetłumaczono opisy ról w `_describe_thread_role()` (dodano też jawne rozpoznawanie `"sysmonitor"` → `"Background system telemetry collection"`) oraz zmieniono rodzaj głównego wątku w `ThreadInfo.kind` z `"Główny"` na `"Main"`.
* **Warstwa GUI (`src/gui/main_window.py`, `src/gui/batch_panel.py`, `src/gui/camera_controls.py`, `src/gui/video_widget.py`, `src/gui/zoom_widget.py`, `src/gui/system_monitor_dialog.py`):**
  * Przetłumaczono tytuły okien (`"Barcode Verification System — Luxonis OAK / USB WebCam"`, `"System Resources & Threads Monitor — Barcode Verifier"`), nazwy sekcji, przyciski, etykiety, podpowiedzi (`toolTip`), komunikaty paska stanu, nagłówki tabeli Live Log (`Time`, `Barcode`, `Format`, `Status`, `ms` oraz statusy `MATCH` / `⚠ MISMATCH`), nakładki HUD w `VideoWidget` i `ZoomWidget`, powiadomienia zapisu zdjęć (`MANUAL`, `AUTO-INTERVAL`, `AUTO-DETECT`) oraz etykiety wykresu i tabel w oknie monitora zasobów.
  * W `BatchPanel.update_opc_status()` zachowano wykrywanie stanu oczekiwania zarówno dla `"waiting"`, jak i `"oczekiwanie"`.

---

## 4. Testy i bieżący stan repozytorium

### Nowe i zaktualizowane testy:
* `tests/test_components.py`: dodano `test_sharpest_frame_selection_and_1080p_small_barcode()` weryfikujący `compute_raw_sharpness()`, `select_sharpest_roi_crop()`, dekodowanie małego EAN-13 na obrazie 1080p oraz szybkie pominięcie pustej klatki (`11.9 ms < 60 ms`).
* `tests/test_crossplatform_fixes.py`: dodano `test_usb_stream_mode_and_uvc_controls()` (sprawdzający tryb `mjpg_15`, wywołania `cv2.VideoCapture.set`, wywołania V4L2 `0x009A0903` / `0x0098091C` i `update_usb_stream_mode("yuyv_5")`) oraz zaktualizowano asercje angielskich etykiet (`"MANUAL"`, `"Waiting for 192.168.4.25:4840..."`).
* `tests/test_ui_and_monitor.py`: dodano asercje angielskich napisów UI, kontrolki `combo_usb_stream` i zapisu `usb_stream_mode` w `config.json`, test dynamicznego przełączania `max_fallback_ms` (`180.0` vs `450.0`) oraz test selekcji najostrzejszej klatki w `MainWindow._on_detection_tick()`.

### Wyniki weryfikacji uruchomionej w `.venv` (wszystkie zakończone kodem `0`):
* `.\.venv\Scripts\python.exe tests\test_components.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_crossplatform_fixes.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_ui_and_monitor.py` — **PASS** (`EXIT=0`)
* `.\.venv\Scripts\python.exe tests\test_opc_server.py` — **PASS** (`EXIT=0`)

### Stan Git (`main`):
* Ostatni commit lokalny: `e128912` (1 commit przed `origin/main`).
* Dzisiejsze zmiany pozostają niezatwierdzone w working tree (`git status`):
  * `src/app.py`, `src/barcode_engine.py`, `src/camera_stream.py`, `src/opc_server.py`, `src/storage_manager.py`, `src/system_monitor.py`
  * `src/gui/batch_panel.py`, `src/gui/camera_controls.py`, `src/gui/main_window.py`, `src/gui/system_monitor_dialog.py`, `src/gui/video_widget.py`, `src/gui/zoom_widget.py`
  * `tests/test_components.py`, `tests/test_crossplatform_fixes.py`, `tests/test_ui_and_monitor.py`
  * *(oraz skompilowane pliki `.pyc` w katalogach `__pycache__` i ten plik `19_12_2026_podsumowanie.md`)*
