import os
import shutil
import sys
from pathlib import Path

# Dodajemy katalog główny projektu do sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

import cv2
import numpy as np
import zxingcpp

from src.barcode_engine import BarcodeEngine, DetectionResult
from src.batch_manager import BatchManager
from src.storage_manager import StorageManager


def test_barcode_engine_and_zxing_decoding():
    """Weryfikacja wycinania ROI, odczytu zxing-cpp oraz przeliczania współrzędnych."""
    engine = BarcodeEngine(roi_normalized=(0.2, 0.2, 0.8, 0.8))

    # Tworzymy pustą klatkę 4K (3840x2160)
    frame_4k = np.full((2160, 3840, 3), 255, dtype=np.uint8)

    # Generujemy syntetyczny kod kreskowy EAN-13: 5901234567893
    barcode_gen = zxingcpp.create_barcode("5901234567893", zxingcpp.BarcodeFormat.EAN13)
    barcode_img = np.array(barcode_gen.to_image(), dtype=np.uint8)
    if len(barcode_img.shape) == 2:
        barcode_img = cv2.cvtColor(barcode_img, cv2.COLOR_GRAY2BGR)

    # Skalujemy kod kreskowy do realistycznego rozmiaru (np. szerokość 300px, wysokość 120px)
    scaled_barcode = cv2.resize(barcode_img, (300, 120), interpolation=cv2.INTER_NEAREST)
    bh, bw = scaled_barcode.shape[:2]

    # Wklejamy kod w środku klatki 4K (wewnątrz ROI)
    center_y, center_x = 1080, 1920
    frame_4k[center_y : center_y + bh, center_x : center_x + bw] = scaled_barcode

    # Test get_zoom_crop (wycinek 1:1)
    zoom_crop = engine.get_zoom_crop(frame_4k, zoom_w=400, zoom_h=300)
    assert zoom_crop.shape == (300, 400, 3), f"Błędny rozmiar Zoom 1:1: {zoom_crop.shape}"

    # Wykonujemy detekcję
    result = engine.detect(frame_4k)
    assert len(result.barcodes) >= 1, "Nie wykryto syntetycznego kodu kreskowego w klatce 4K!"
    
    item = result.barcodes[0]
    assert item.text == "5901234567893", f"Niezgodny odczytany tekst: {item.text}"
    assert "EAN" in item.format.upper(), f"Niezgodny format: {item.format}"
    
    # Sprawdzamy współrzędne 4K
    min_x, min_y, max_x, max_y = item.rect_full
    assert 1800 <= min_x <= 2000, f"min_x poza zakresem: {min_x}"
    assert 1000 <= min_y <= 1200, f"min_y poza zakresem: {min_y}"
    print(f"[OK] BarcodeEngine poprawnie zdekodował kod: {item.text} w czasie {result.duration_ms:.2f} ms")

    # Test odczytu ciemnego, lekko rozmytego i obróconego o 90 stopni kodu (jak na stojącej puszce)
    frame_dark = np.full((2160, 3840, 3), 22, dtype=np.uint8)
    bc_rot = cv2.rotate(scaled_barcode, cv2.ROTATE_90_CLOCKWISE)
    bc_low_contrast = (20 + (bc_rot.astype(np.float32) / 255.0) * 35.0).astype(np.uint8)
    bc_low_contrast = cv2.GaussianBlur(bc_low_contrast, (5, 5), 1.3)
    rh, rw = bc_low_contrast.shape[:2]
    frame_dark[900 : 900 + rh, 1500 : 1500 + rw] = bc_low_contrast

    res_dark = engine.detect(frame_dark)
    assert len(res_dark.barcodes) >= 1, "Nie wykryto ciemnego obróconego kodu kreskowego!"
    assert res_dark.barcodes[0].text == "5901234567893"
    print(f"[OK] BarcodeEngine zdekodował ciemny obrócony kod 90° w czasie {res_dark.duration_ms:.2f} ms")



def test_batch_manager_logic():
    """Weryfikacja Auto-Lock partii, weryfikacji kodów i alarmu zmiany litografii po N powtórzeniach."""
    manager = BatchManager(confirmation_threshold=3)

    # 1. Początkowy stan
    assert manager.baseline_code is None

    # 2. Pierwsza klatka z kodem bazowym A
    res1 = DetectionResult(duration_ms=5.0)
    res1.barcodes.append(type("Item", (), {"text": "5901111111110", "format": "EAN-13", "is_match": True})())
    alarm = manager.process_detection(res1)

    assert not alarm
    assert manager.baseline_code == "5901111111110", "Auto-Lock nie ustawił pierwszego kodu jako bazowego!"
    assert manager.history[0].is_match is True

    # 3. Klatka z tym samym kodem A
    res2 = DetectionResult(duration_ms=4.0)
    res2.barcodes.append(type("Item", (), {"text": "5901111111110", "format": "EAN-13", "is_match": True})())
    alarm = manager.process_detection(res2)
    assert not alarm
    assert manager.stats.matched_codes_count == 2

    # 4. Klatka z nowym kodem B (1. raz)
    res3 = DetectionResult(duration_ms=4.5)
    res3.barcodes.append(type("Item", (), {"text": "5902222222220", "format": "EAN-13", "is_match": False})())
    alarm = manager.process_detection(res3)
    assert not alarm
    assert manager.mismatch_consecutive_count == 1

    # 5. Klatka z nowym kodem B (2. raz)
    res4 = DetectionResult(duration_ms=4.5)
    res4.barcodes.append(type("Item", (), {"text": "5902222222220", "format": "EAN-13", "is_match": False})())
    alarm = manager.process_detection(res4)
    assert not alarm
    assert manager.mismatch_consecutive_count == 2

    # 6. Klatka z nowym kodem B (3. raz -> osiągnięcie progu N=3)
    res5 = DetectionResult(duration_ms=4.5)
    res5.barcodes.append(type("Item", (), {"text": "5902222222220", "format": "EAN-13", "is_match": False})())
    alarm = manager.process_detection(res5)
    assert alarm is True, "Alarm zmiany litografii nie został wyzwolony po 3 kolejnych niezgodnościach!"
    assert manager.batch_change_alarm is True

    # 7. Akceptacja nowego kodu jako bazowego
    manager.accept_candidate_as_new_baseline()
    assert manager.baseline_code == "5902222222220"
    assert manager.batch_change_alarm is False
    print("[OK] BatchManager poprawnie obsłużył logikę partii i alarmu.")


def test_storage_manager(tmp_path: Path):
    """Weryfikacja zapisu snapshotów i konfiguracji JSON."""
    storage = StorageManager(output_dir=tmp_path / "captures", config_path=tmp_path / "config.json")

    # Test zapisu konfiguracji
    test_cfg = {
        "roi": [0.15, 0.25, 0.85, 0.75],
        "exposure_us": 250,
        "iso": 600,
        "auto_exposure": False,
        "detection_interval_s": 0.5,
        "confirmation_threshold": 4,
        "auto_save_on_detection": True,
        "baseline_code": "5901234567890"
    }
    storage.save_config(test_cfg)
    loaded_cfg = storage.load_config()
    assert loaded_cfg["exposure_us"] == 250
    assert loaded_cfg["baseline_code"] == "5901234567890"

    # Test zapisu snapshotu
    dummy_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    dummy_roi = np.zeros((200, 300, 3), dtype=np.uint8)
    full_path, roi_path = storage.save_snapshot(dummy_frame, dummy_roi, exposure_us=250, iso=600, tag="test")

    assert full_path.exists(), f"Plik {full_path} nie istnieje!"
    assert roi_path is not None and roi_path.exists(), f"Plik {roi_path} nie istnieje!"
    print("[OK] StorageManager poprawnie zapisał konfigurację i zrzuty PNG.")


def test_barcode_candidate_prioritizes_stripes_over_text_and_respects_budget():
    """Weryfikuje wybór paska kodu nad napisami logo oraz przestrzeganie budżetu czasowego fallbacku."""
    import time

    engine = BarcodeEngine(roi_normalized=(0.15, 0.15, 0.85, 0.85), max_fallback_ms=200.0)
    frame = np.full((1080, 1920, 3), (32, 58, 36), dtype=np.uint8)

    # Silny dystraktor w górnej części ROI: metaliczna krawędź + duży biały napis (a'la "Carlsberg")
    cv2.rectangle(frame, (480, 210), (1220, 238), (225, 225, 225), -1)
    cv2.putText(frame, "CARLSBERG", (490, 345), cv2.FONT_HERSHEY_SIMPLEX, 3.1, (245, 245, 245), 9, cv2.LINE_AA)

    # Prawdziwy kod EAN-13 w dolnej części ROI, lekko rozmyty i o niższym kontraście niż logo
    bc = zxingcpp.create_barcode("5740600981235", zxingcpp.BarcodeFormat.EAN13)
    bc_img = np.array(bc.to_image(), dtype=np.uint8)
    if bc_img.ndim == 2:
        bc_img = cv2.cvtColor(bc_img, cv2.COLOR_GRAY2BGR)
    bc_scaled = cv2.resize(bc_img, (240, 86), interpolation=cv2.INTER_AREA)
    bc_scaled = np.clip(bc_scaled.astype(np.float32) * 0.55 + 45.0, 0, 255).astype(np.uint8)
    bc_scaled = cv2.GaussianBlur(bc_scaled, (3, 3), 0.7)

    bx1, by1, bx2, by2 = 760, 585, 1000, 671
    frame[by1:by2, bx1:bx2] = bc_scaled

    h, w = frame.shape[:2]
    rx1, ry1, rx2, ry2 = (int(0.15 * w), int(0.15 * h), int(0.85 * w), int(0.85 * h))
    gray_roi = cv2.cvtColor(frame[ry1:ry2, rx1:rx2], cv2.COLOR_BGR2GRAY)

    candidates = engine._find_barcode_candidates(gray_roi, rx1, ry1, max_candidates=3)
    assert len(candidates) >= 1, "Silnik powinien znaleźć przynajmniej jednego kandydata w ROI"
    top_x1, top_y1, top_x2, top_y2 = candidates[0].rect_full
    top_cx = (top_x1 + top_x2) * 0.5
    top_cy = (top_y1 + top_y2) * 0.5
    assert (bx1 - 40) <= top_cx <= (bx2 + 40) and (by1 - 40) <= top_cy <= (by2 + 40), (
        f"Kandydat #1 powinien wskazywać kod kreskowy ({bx1},{by1})-({bx2},{by2}), "
        f"a wskazał {candidates[0].rect_full} zamiast logo!"
    )

    res = engine.detect(frame)
    decoded = [b.text for b in res.barcodes]
    assert "5740600981235" in decoded, f"Oczekiwano odczytu 5740600981235 obok napisu CARLSBERG, otrzymano: {decoded}"

    # Klatka tylko z napisem (bez kodu) musi szybko zakończyć fallback zamiast blokować wątek na 2-3s
    distractor_only = frame.copy()
    distractor_only[by1:by2, bx1:bx2] = (32, 58, 36)
    t0 = time.perf_counter()
    res_miss = engine.detect(distractor_only)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert not res_miss.barcodes
    assert elapsed_ms < 1200.0, f"Analiza nietrafionej klatki trwała zbyt długo: {elapsed_ms:.1f} ms"
    print(f"[OK] Priorytet pasków kodu nad napisem i limit czasu fallbacku zaliczone ({elapsed_ms:.1f} ms).")


def test_sharpest_frame_selection_and_1080p_small_barcode():
    """Verifies raw sharpness picking (sharp > blurred > empty) and small 1080p barcode decoding."""
    import time

    engine = BarcodeEngine(roi_normalized=(0.15, 0.2, 0.85, 0.85), max_fallback_ms=300.0)

    # 1. Empty dark conveyor belt frame (must score lowest and decode fast without heavy fallback)
    empty_frame = np.full((1080, 1920, 3), 38, dtype=np.uint8)
    rng = np.random.default_rng(42)
    empty_noisy = np.clip(empty_frame.astype(np.int16) + rng.integers(-2, 3, empty_frame.shape), 0, 255).astype(np.uint8)

    bc = zxingcpp.create_barcode("5901234567893", zxingcpp.BarcodeFormat.EAN13)
    bc_img = np.array(bc.to_image(), dtype=np.uint8)
    if bc_img.ndim == 2:
        bc_img = cv2.cvtColor(bc_img, cv2.COLOR_GRAY2BGR)
    small_sharp = cv2.resize(bc_img, (140, 52), interpolation=cv2.INTER_AREA)
    label_sharp = cv2.copyMakeBorder(small_sharp, 14, 14, 20, 20, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    small_slightly_blurred = cv2.GaussianBlur(label_sharp, (3, 3), 0.8)
    small_heavily_blurred = cv2.GaussianBlur(label_sharp, (9, 9), 2.5)

    lh, lw = label_sharp.shape[:2]
    sharp_frame = empty_frame.copy()
    sharp_frame[500:500 + lh, 900:900 + lw] = small_slightly_blurred

    blur_frame = empty_frame.copy()
    blur_frame[500:500 + lh, 900:900 + lw] = small_heavily_blurred

    s_empty = engine.compute_raw_sharpness(empty_noisy[216:918, 288:1632])
    s_blur = engine.compute_raw_sharpness(blur_frame[216:918, 288:1632])
    s_sharp = engine.compute_raw_sharpness(sharp_frame[216:918, 288:1632])
    assert s_sharp > s_blur > s_empty, f"Expected sharp ({s_sharp:.2f}) > blur ({s_blur:.2f}) > empty ({s_empty:.2f})"

    best_roi, bounds, best_score = engine.select_sharpest_roi_crop([empty_noisy, blur_frame, sharp_frame])
    assert best_roi is not None
    assert best_score == s_sharp

    res = engine.detect_roi(best_roi, bounds)
    assert [b.text for b in res.barcodes] == ["5901234567893"], f"Expected 5901234567893, got {res.barcodes}"

    # Pure empty frame should skip heavy fallback quickly
    t0 = time.perf_counter()
    res_empty = engine.detect(empty_frame)
    empty_ms = (time.perf_counter() - t0) * 1000.0
    assert not res_empty.barcodes
    assert empty_ms < 60.0, f"Empty ROI took too long: {empty_ms:.1f} ms"
    print(f"[OK] Lucky imaging selection & 1080p small code decode OK (empty={empty_ms:.1f} ms, sharp={s_sharp:.1f} > blur={s_blur:.1f} > empty={s_empty:.1f}).")


def test_storage_manager_max_captures_ring_buffer():
    """Weryfikuje domyślny limit 2000 zdjęć oraz nadpisywanie najstarszych par (_full + _roi) po przekroczeniu limitu."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)

        # 1. Domyślny limit to 2000 i widnieje w domyślnej konfiguracji
        default_storage = StorageManager(output_dir=tp / "default_cap", config_path=tp / "default_cfg.json")
        assert default_storage.max_captures == 2000
        assert default_storage.load_config()["max_captures"] == 2000

        # 2. Rotacja pierścieniowa przy limicie 5 zdjęć
        cap_dir = tp / "ring_cap"
        storage = StorageManager(output_dir=cap_dir, config_path=tp / "ring_cfg.json", max_captures=5)
        unrelated = cap_dir / "notes.txt"
        unrelated.write_text("keep me", encoding="utf-8")

        dummy_frame = np.zeros((48, 64, 3), dtype=np.uint8)
        dummy_roi = np.zeros((24, 32, 3), dtype=np.uint8)

        saved_fulls = []
        # Test też przekroczenia n999 -> n1000 w ramach tej samej sekundy/ms
        storage._seq_counter = 996
        for i in range(8):
            f_path, r_path = storage.save_snapshot(dummy_frame, dummy_roi, exposure_us=500 + i, iso=100, tag="interval")
            assert f_path.exists()
            assert r_path is not None and r_path.exists()
            saved_fulls.append(f_path.name)

        remaining_fulls = sorted(p.name for p in cap_dir.glob("*_full.png"))
        remaining_rois = sorted(p.name for p in cap_dir.glob("*_roi.png"))
        assert len(remaining_fulls) == 5, f"Oczekiwano 5 plików _full.png, jest {len(remaining_fulls)}"
        assert len(remaining_rois) == 5, f"Oczekiwano 5 par _roi.png, jest {len(remaining_rois)}"
        assert storage.get_total_files_in_dir() == 5
        assert storage.session_saved_count == 8
        assert set(remaining_fulls) == set(saved_fulls[-5:]), f"Pozostały złe pliki: {remaining_fulls} vs {saved_fulls[-5:]}"
        assert unrelated.exists(), "Plik niezwiązany ze snapshotami nie powinien zostać usunięty"

        # 3. Jawne starsze mtime (os.utime) decyduje o kolejności usuwania + przycięcie nadmiarowych zrzutów przy włączeniu
        extra_old = cap_dir / "snap_20261201_000001_000_n001_exp100us_iso100_interval_full.png"
        extra_old_roi = cap_dir / "snap_20261201_000001_000_n001_exp100us_iso100_interval_roi.png"
        extra_old.write_bytes(b"old")
        extra_old_roi.write_bytes(b"oldroi")
        os.utime(extra_old, (1_700_000_000, 1_700_000_000))
        removed = storage.prune_excess_captures()
        assert removed == 1
        assert not extra_old.exists() and not extra_old_roi.exists()
        assert storage.get_total_files_in_dir() == 5

    print("[OK] StorageManager poprawnie pilnuje limitu zdjęć (domyślnie 2000) i nadpisuje najstarsze pary.")


if __name__ == "__main__":
    test_barcode_engine_and_zxing_decoding()
    test_batch_manager_logic()
    test_storage_manager(Path("./temp_test_captures"))
    test_barcode_candidate_prioritizes_stripes_over_text_and_respects_budget()
    test_sharpest_frame_selection_and_1080p_small_barcode()
    test_storage_manager_max_captures_ring_buffer()
    shutil.rmtree("./temp_test_captures", ignore_errors=True)
    print("\n=== WSZYSTKIE TESTY ZAKOŃCZONE SUKCESEM! ===")
