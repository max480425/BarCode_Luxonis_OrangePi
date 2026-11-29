from __future__ import annotations

import argparse
import errno
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

_VIRTUAL_PREFIXES = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap")


def _is_virtual_iface(ifname: str) -> bool:
    low = ifname.lower()
    return any(low.startswith(p) for p in _VIRTUAL_PREFIXES)


def _is_wired_iface(ifname: str) -> bool:
    low = ifname.lower()
    return low.startswith(("eth", "en", "em"))


def _read_linux_default_routes(route_path: str | Path = "/proc/net/route") -> Dict[str, int]:
    """Zwraca mapę {nazwa_interfejsu: metric} dla interfejsów posiadających trasę domyślną."""
    metrics: Dict[str, int] = {}
    p = Path(route_path)
    if not p.exists():
        return metrics
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return metrics

    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 8:
            continue
        iface, dest, _gw, flags_hex, _ref, _use, metric_str, mask = parts[:8]
        if dest == "00000000" and mask == "00000000":
            try:
                flags = int(flags_hex, 16)
                if not (flags & 0x1):
                    continue
                metric = int(metric_str)
            except ValueError:
                metric = 9999
            if iface not in metrics or metric < metrics[iface]:
                metrics[iface] = metric
    return metrics


def _read_linux_operstate(ifname: str, sys_net_dir: str | Path = "/sys/class/net") -> str:
    p = Path(sys_net_dir) / ifname / "operstate"
    try:
        return p.read_text(encoding="utf-8", errors="ignore").strip().lower()
    except OSError:
        return "unknown"


def _get_linux_ipv4_addrs() -> List[Tuple[str, str]]:
    """Zwraca listę par (nazwa_interfejsu, adres_ipv4) dostępnych lokalnie."""
    try:
        import psutil  # type: ignore

        results: List[Tuple[str, str]] = []
        for ifname, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if addr.family == socket.AF_INET and addr.address:
                    results.append((ifname, addr.address))
        return results
    except ImportError:
        pass

    results: List[Tuple[str, str]] = []
    if not sys.platform.startswith("linux"):
        return results

    import fcntl

    sys_net = Path("/sys/class/net")
    if not sys_net.is_dir():
        return results

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for if_path in sorted(sys_net.iterdir()):
            ifname = if_path.name
            try:
                ifreq = struct.pack("256s", ifname.encode("utf-8")[:15])
                res = fcntl.ioctl(sock.fileno(), 0x8915, ifreq)  # SIOCGIFADDR
                ip = socket.inet_ntoa(res[20:24])
                results.append((ifname, ip))
            except OSError:
                continue
    finally:
        sock.close()
    return results


def select_novnc_bind_host(
    requested_host: str,
    exclude_hosts: Iterable[str] = (),
    iface_addrs: Optional[Sequence[Tuple[str, str]]] = None,
    default_route_metrics: Optional[Dict[str, int]] = None,
    operstates: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """
    Wyznacza adres IP nasłuchu dla serwera noVNC (websockify).
    - Pusty napis lub '0.0.0.0' / '::' -> None (nasłuch na wszystkich interfejsach).
    - Jawny adres IP / hostname -> zwraca ten adres.
    - 'auto' -> wybiera najlepszy aktywny interfejs IPv4 niebędący w exclude_hosts
      (np. z wykluczeniem portu OPC UA 192.168.4.25).
    """
    req = (requested_host or "").strip().strip("[]")
    if not req or req in ("0.0.0.0", "::"):
        return None
    if req.lower() != "auto":
        return req

    excluded = {h.strip().strip("[]") for h in exclude_hosts if h and h.strip()}
    addrs = list(iface_addrs) if iface_addrs is not None else _get_linux_ipv4_addrs()
    routes = default_route_metrics if default_route_metrics is not None else _read_linux_default_routes()

    scored: List[Tuple[Tuple[int, int, int, int, int, str], str]] = []
    for ifname, ip in addrs:
        ip_clean = (ip or "").strip()
        if not ip_clean or ip_clean.startswith("127.") or ip_clean in excluded:
            continue
        if _is_virtual_iface(ifname):
            continue

        state = (
            operstates.get(ifname, "unknown").lower()
            if operstates is not None
            else _read_linux_operstate(ifname)
        )
        is_down = 1 if state == "down" else 0
        is_link_local = 1 if ip_clean.startswith("169.254.") else 0
        has_default = 0 if ifname in routes else 1
        metric = routes.get(ifname, 999999)
        is_not_wired = 0 if _is_wired_iface(ifname) else 1

        scored.append(((is_down, is_link_local, is_not_wired, has_default, metric, ifname), ip_clean))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    return scored[0][1]


def _probe_bind_address(host: str, port: int) -> Tuple[Optional[int], Optional[str]]:
    """Sprawdza czy lokalny adres host:port można zbindować. Zwraca (errno, opis_błędu) lub (None, None)."""
    clean_host = (host or "").strip().strip("[]")
    if not clean_host or clean_host in ("0.0.0.0", "::"):
        return None, None
    try:
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
    except OSError as e:
        return e.errno, str(e)

    last_errno: Optional[int] = None
    last_err: Optional[str] = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if sys.platform != "win32" and hasattr(socket, "SO_REUSEADDR"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(sockaddr)
            return None, None
        except OSError as e:
            last_errno = e.errno
            last_err = str(e)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return last_errno, last_err or f"Nie można zbindować {clean_host}:{port}"


def wait_until_bindable(
    host: str,
    port: int,
    poll_interval_s: float = 1.0,
    max_wait_s: Optional[float] = None,
) -> bool:
    """
    Czeka, aż adres host:port będzie dostępny lokalnie do bindowania (np. po starcie systemu).
    W przypadku gdy port jest już zajęty przez inny proces (EADDRINUSE), zwraca False bez czekania.
    """
    clean_host = (host or "").strip().strip("[]")
    if not clean_host or clean_host in ("0.0.0.0", "::"):
        return True

    deadline = None if max_wait_s is None else (time.monotonic() + max(0.0, float(max_wait_s)))
    logged_wait = False
    while True:
        err_no, err_msg = _probe_bind_address(clean_host, port)
        if err_no is None:
            return True
        if err_no == errno.EADDRINUSE:
            print(
                f"[network_utils] Port {clean_host}:{port} jest już zajęty przez inny proces ({err_msg}).",
                file=sys.stderr,
                flush=True,
            )
            return False
        if not logged_wait:
            print(
                f"[network_utils] Oczekiwanie na interfejs {clean_host}:{port} ({err_msg})...",
                file=sys.stderr,
                flush=True,
            )
            logged_wait = True
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(max(0.05, float(poll_interval_s)))


def resolve_novnc_host_with_wait(
    requested_host: str,
    exclude_hosts: Iterable[str] = (),
    wait_seconds: float = 0.0,
) -> str:
    """
    Rozwiązuje adres nasłuchu noVNC dla skryptu startowego kontenera.
    W trybie 'auto' czeka maksymalnie `wait_seconds` na interfejs inny niż `exclude_hosts`,
    a w razie jego braku ogranicza noVNC do '127.0.0.1' (nie wystawia portu 6080 na porcie OPC UA).
    """
    req = (requested_host or "").strip().strip("[]")
    if not req or req in ("0.0.0.0", "::"):
        return ""
    if req.lower() != "auto":
        return req

    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        chosen = select_novnc_bind_host("auto", exclude_hosts=exclude_hosts)
        if chosen:
            return chosen
        if time.monotonic() >= deadline:
            return "127.0.0.1"
        time.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Wyznacza adres nasłuchu noVNC/VNC i oczekuje na interfejs.")
    parser.add_argument("--requested-host", default="auto", help="Wartość NOVNC_HOST (auto, IP lub 0.0.0.0)")
    parser.add_argument("--exclude", action="append", default=[], help="Adres IP wykluczony z wyboru (np. OPC_UA_HOST)")
    parser.add_argument("--wait", type=float, default=0.0, help="Maks. czas oczekiwania na interfejs [s] w trybie auto")
    parser.add_argument("--wait-bind", default="", help="Jeśli podano IP, czeka aż IP:port będzie gotowe do bindowania")
    parser.add_argument("--port", type=int, default=6080, help="Port sprawdzany przez --wait-bind")
    parser.add_argument("--max-wait", type=float, default=None, help="Opcjonalny limit czasu dla --wait-bind [s]")
    args = parser.parse_args()

    if args.wait_bind:
        ok = wait_until_bindable(args.wait_bind, args.port, max_wait_s=args.max_wait)
        sys.exit(0 if ok else 1)

    resolved = resolve_novnc_host_with_wait(
        requested_host=args.requested_host,
        exclude_hosts=args.exclude,
        wait_seconds=args.wait,
    )
    print(resolved)


if __name__ == "__main__":
    main()
