from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import cv2
import numpy as np

logger = logging.getLogger("storage_manager")

DEFAULT_MAX_CAPTURES = 2000
_SNAP_NAME_RE = re.compile(r"^snap_(\d{8})_(\d{6})_(\d+)(?:_n(\d+))?_")


def _parse_max_captures(value: Any, fallback: int = DEFAULT_MAX_CAPTURES) -> int:
    """Parsuje limit zapisanych zdjęć (0 = brak limitu)."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(fallback))


class StorageManager:
    """Obsługuje zapis zdjęć (Snapshot) 4K i ROI oraz trwałość konfiguracji w config.json."""

    def __init__(
        self,
        output_dir: str | Path = "captures",
        config_path: str | Path = "config.json",
        max_captures: Optional[int] = None,
    ):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = Path(config_path)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._seq_counter: int = 0
        self.session_saved_count: int = 0
        self.last_saved_name: str = "-"
        self.last_saved_time: str = "-"

        env_max = os.environ.get("MAX_CAPTURES", "").strip()
        if max_captures is not None:
            self.max_captures = _parse_max_captures(max_captures, DEFAULT_MAX_CAPTURES)
            self._max_captures_explicit = True
        elif env_max:
            self.max_captures = _parse_max_captures(env_max, DEFAULT_MAX_CAPTURES)
            self._max_captures_explicit = True
        else:
            self.max_captures = DEFAULT_MAX_CAPTURES
            self._max_captures_explicit = False

    def set_max_captures(self, max_captures: int) -> None:
        """Ustawia maksymalną liczbę przechowywanych par zdjęć (najstarsze są nadpisywane)."""
        self.max_captures = _parse_max_captures(max_captures, DEFAULT_MAX_CAPTURES)

    def get_total_files_in_dir(self) -> int:
        """Zwraca liczbę par zrzutów (_full.png) znajdujących się obecnie w katalogu captures/."""
        try:
            with os.scandir(self.output_dir) as it:
                return sum(
                    1
                    for entry in it
                    if entry.name.endswith("_full.png") and entry.is_file(follow_symlinks=False)
                )
        except Exception:
            return 0

    @staticmethod
    def _snapshot_sort_key(entry: os.DirEntry) -> Tuple[int, int, int, int, int, str]:
        """Klucz sortowania od najstarszego zrzutu: najpierw mtime_ns, następnie znacznik czasu i licznik z nazwy."""
        stat_res = entry.stat(follow_symlinks=False)
        match = _SNAP_NAME_RE.match(entry.name)
        if match:
            date_i = int(match.group(1))
            time_i = int(match.group(2))
            ms_i = int(match.group(3))
            seq_i = int(match.group(4)) if match.group(4) is not None else -1
        else:
            date_i, time_i, ms_i, seq_i = 0, 0, 0, -1
        return (stat_res.st_mtime_ns, date_i, time_i, ms_i, seq_i, entry.name)

    def _prune_excess_captures_locked(self, keep_limit: int) -> int:
        """Usuwa najstarsze pary (_full.png + _roi.png), aby liczba plików _full.png nie przekraczała keep_limit."""
        keep_limit = max(0, int(keep_limit))
        try:
            with os.scandir(self.output_dir) as it:
                entries: List[os.DirEntry] = [
                    entry
                    for entry in it
                    if entry.name.endswith("_full.png") and entry.is_file(follow_symlinks=False)
                ]
        except Exception as e:
            logger.warning("Nie można przeskanować katalogu zrzutów %s: %s", self.output_dir, e)
            return 0

        if len(entries) <= keep_limit:
            return 0

        scored: List[Tuple[Tuple[int, int, int, int, int, str], os.DirEntry]] = []
        for entry in entries:
            try:
                scored.append((self._snapshot_sort_key(entry), entry))
            except OSError:
                continue

        excess = len(scored) - keep_limit
        if excess <= 0:
            return 0

        scored.sort(key=lambda item: item[0])
        removed = 0
        for _, entry in scored:
            if removed >= excess:
                break
            full_file = Path(entry.path)
            try:
                full_file.unlink()
            except FileNotFoundError:
                continue
            except OSError as e:
                logger.warning("Nie udało się usunąć starego zrzutu %s: %s", full_file.name, e)
                continue

            roi_name = entry.name[:-len("_full.png")] + "_roi.png"
            try:
                (self.output_dir / roi_name).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Nie udało się usunąć powiązanego wycinka ROI %s: %s", roi_name, e)
            removed += 1

        if removed > 0:
            logger.info(
                "Przekroczono limit zdjęć w %s — usunięto %d najstarszych zrzutów (limit=%d).",
                self.output_dir,
                removed,
                self.max_captures,
            )
        return removed

    def prune_excess_captures(self, keep_limit: Optional[int] = None) -> int:
        """Publiczna, bezpieczna wątkowo rotacja najstarszych zdjęć w katalogu captures/."""
        if keep_limit is None:
            if self.max_captures <= 0:
                return 0
            target_keep = self.max_captures
        else:
            target_keep = max(0, int(keep_limit))
        with self._capture_lock:
            return self._prune_excess_captures_locked(target_keep)

    def save_snapshot(
        self,
        full_frame: np.ndarray,
        roi_crop: Optional[np.ndarray],
        exposure_us: int,
        iso: int,
        tag: str = "manual"
    ) -> Tuple[Path, Optional[Path]]:
        """
        Zapisuje pełną klatkę 4K oraz wycinek ROI do plików PNG w bezstratnej jakości.
        Przy przekroczeniu limitu max_captures (domyślnie 2000) nadpisuje/usuwa najstarsze pary zdjęć.
        Bezpieczne wielowątkowo — gwarantuje unikalne nazwy plików nawet przy szybkim zapisie seryjnym.
        """
        with self._lock:
            self._seq_counter += 1
            seq_num = self._seq_counter
            now = datetime.now()
            ts_str = now.strftime("%Y%m%d_%H%M%S_") + f"{int(now.microsecond / 1000):03d}"
            time_hms = now.strftime("%H:%M:%S")

            base_name = f"snap_{ts_str}_n{seq_num:03d}_exp{exposure_us}us_iso{iso}_{tag}"
            full_path = self.output_dir / f"{base_name}_full.png"
            roi_path: Optional[Path] = None

        with self._capture_lock:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if self.max_captures > 0 and full_frame is not None and full_frame.size > 0:
                self._prune_excess_captures_locked(keep_limit=max(0, self.max_captures - 1))

            # Zapis pełnej klatki w PNG (kompresja 1 dla dużej szybkości zapisu bezstratnego)
            ok_full = cv2.imwrite(str(full_path), full_frame, [int(cv2.IMWRITE_PNG_COMPRESSION), 1])
            if not ok_full:
                logger.error("Nie udało się zapisać pliku: %s", full_path)

            # Zapis wycinka ROI, jeśli dostępny
            if roi_crop is not None and roi_crop.size > 0:
                roi_path = self.output_dir / f"{base_name}_roi.png"
                ok_roi = cv2.imwrite(str(roi_path), roi_crop, [int(cv2.IMWRITE_PNG_COMPRESSION), 1])
                if not ok_roi:
                    logger.error("Nie udało się zapisać pliku ROI: %s", roi_path)

        with self._lock:
            if ok_full:
                self.session_saved_count += 1
            self.last_saved_name = full_path.name
            self.last_saved_time = time_hms

        logger.info(
            "Zapisano snapshot #%d: full=%s, roi=%s",
            seq_num,
            full_path.name,
            roi_path.name if roi_path else "brak"
        )
        return full_path, roi_path

    def load_config(self) -> Dict[str, Any]:
        """Wczytuje konfigurację z config.json lub zwraca domyślne parametry."""
        defaults: Dict[str, Any] = {
            "roi": [0.1, 0.2, 0.9, 0.9],
            "exposure_us": 20000,
            "iso": 800,
            "auto_exposure": True,
            "usb_autofocus": True,
            "usb_focus": 0,
            "usb_stream_mode": "mjpg_15",
            "detection_interval_s": 1.0,
            "confirmation_threshold": 5,
            "auto_switch_threshold": 10,
            "auto_save_on_detection": False,
            "auto_save_mode": "interval",  # 'interval' (każda skanowana klatka) lub 'detection_only' (tylko przy kodzie)
            "max_captures": self.max_captures,
            "baseline_code": None,
            "opc_ua_enabled": True,
            "opc_ua_host": "192.168.4.25",
            "opc_ua_port": 4840,
        }

        if not self.config_path.exists():
            return defaults

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
                logger.info("Załadowano konfigurację z: %s", self.config_path)
                return defaults
        except Exception as e:
            logger.warning("Błąd wczytywania config.json: %s. Użyto wartości domyślnych.", e)
            return defaults

    def save_config(self, config_data: Dict[str, Any]) -> None:
        """Atomowo zapisuje parametry konfiguracyjne do pliku config.json (odporne na restart/utratę zasilania)."""
        with self._lock:
            tmp_path = self.config_path.with_name(f".{self.config_path.name}.tmp")
            try:
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(config_data, f, indent=4, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.config_path)
                logger.info("Zapisano konfigurację do: %s", self.config_path)
            except Exception as e:
                logger.error("Błąd zapisu config.json: %s", e)
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
