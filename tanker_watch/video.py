from __future__ import annotations

from html.parser import HTMLParser
import ipaddress
import logging
import os
import socket
import sys
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import cv2
import numpy as np
import requests


LOG = logging.getLogger(__name__)
MAX_SHARED_PAGE_BYTES = 1024 * 1024
SHARED_PAGE_CHUNK_BYTES = 64 * 1024
NETWORK_OPEN_TIMEOUT_MILLISECONDS = 10_000
NETWORK_READ_TIMEOUT_MILLISECONDS = 10_000
NETWORK_RW_TIMEOUT_MICROSECONDS = NETWORK_READ_TIMEOUT_MILLISECONDS * 1000
DIRECT_FFMPEG_PROXY_SENTINEL = "direct://"


class _VideoSourceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.source_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.source_url is not None or tag.casefold() not in {"source", "video"}:
            return
        attributes = {name.casefold(): value for name, value in attrs}
        source_url = attributes.get("src")
        if source_url:
            self.source_url = source_url


def is_shared_video_page(source: str | int) -> bool:
    if not isinstance(source, str):
        return False
    parts = urlsplit(source)
    return parts.scheme.casefold() in {"http", "https"} and "/main/getvideo/" in parts.path.casefold()


def _add_no_proxy_host(source: str | int) -> None:
    """Keep camera HTTP traffic out of system proxies without affecting Telegram."""
    if not isinstance(source, str):
        return
    parts = urlsplit(source)
    if parts.scheme.casefold() not in {"http", "https"} or not parts.hostname:
        return
    hostname = parts.hostname.casefold().rstrip(".")
    entries: list[str] = []
    for variable in ("NO_PROXY", "no_proxy"):
        for item in os.environ.get(variable, "").split(","):
            item = item.strip()
            if item and item.casefold().rstrip(".") not in {
                existing.casefold().rstrip(".") for existing in entries
            }:
                entries.append(item)
    if hostname not in {item.casefold().rstrip(".") for item in entries}:
        entries.append(hostname)
    value = ",".join(entries)
    for variable in ("NO_PROXY", "no_proxy"):
        os.environ[variable] = value


def _configure_ffmpeg_capture_options(
    source: str | int,
    *,
    bypass_proxy: bool = False,
) -> None:
    """Add bounded reconnects and optionally force FFmpeg to connect directly."""
    if not isinstance(source, str):
        return
    scheme = urlsplit(source).scheme.casefold()
    if scheme not in {"http", "https", "rtsp", "rtsps"}:
        return
    required = [("rw_timeout", str(NETWORK_RW_TIMEOUT_MICROSECONDS))]
    if scheme in {"rtsp", "rtsps"}:
        required.append(("rtsp_transport", "tcp"))
    else:
        required.extend(
            (
                ("reconnect", "1"),
                ("reconnect_at_eof", "1"),
                ("reconnect_on_network_error", "1"),
                ("reconnect_on_http_error", "4xx,5xx"),
                ("reconnect_streamed", "1"),
                ("reconnect_delay_max", "2"),
                ("reconnect_max_retries", "5"),
                ("reconnect_delay_total_max", "15"),
                # IPEYE's short rolling playlist can remove old segments very
                # quickly. Start at the live edge instead of requesting a stale
                # segment, retry a transient segment error, and avoid retaining
                # a broken keep-alive connection between playlist reloads.
                ("live_start_index", "-1"),
                ("seg_max_retry", "3"),
                ("http_persistent", "0"),
                ("http_multiple", "0"),
            )
        )
        if bypass_proxy:
            # libavformat gives an explicit http_proxy option precedence over
            # HTTP_PROXY/http_proxy from the process environment. Its proxy
            # path is used only for http:// values, so this sentinel forces a
            # direct connection for the HLS playlist and every nested segment.
            required.append(("http_proxy", DIRECT_FFMPEG_PROXY_SENTINEL))
    raw_options = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS", "")
    options = [item.strip() for item in raw_options.split("|") if item.strip()]
    if bypass_proxy:
        # CAMERA_BYPASS_PROXY must win over a manually inherited FFmpeg proxy.
        options = [
            item
            for item in options
            if item.split(";", 1)[0].strip().casefold() != "http_proxy"
        ]
    existing_keys = {
        item.split(";", 1)[0].strip().casefold()
        for item in options
        if ";" in item
    }
    options.extend(
        f"{name};{value}"
        for name, value in required
        if name.casefold() not in existing_keys
    )
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "|".join(options)


class CameraOutageGate:
    """Rate-limit camera outage alerts and emit one recovery per alerted outage."""

    def __init__(
        self,
        alert_after_seconds: float,
        notification_cooldown_seconds: float = 600.0,
        *,
        now: float | None = None,
    ) -> None:
        if alert_after_seconds <= 0:
            raise ValueError("alert_after_seconds must be positive")
        if notification_cooldown_seconds <= 0:
            raise ValueError("notification_cooldown_seconds must be positive")
        self.alert_after_seconds = alert_after_seconds
        self.notification_cooldown_seconds = notification_cooldown_seconds
        self.last_frame_at = time.monotonic() if now is None else now
        self._last_alert_at = -float("inf")
        self._alerted_since_last_frame = False

    def outage_seconds(self, now: float) -> float:
        return max(0.0, now - self.last_frame_at)

    def should_alert(self, now: float) -> bool:
        if self.outage_seconds(now) < self.alert_after_seconds:
            return False
        if now - self._last_alert_at < self.notification_cooldown_seconds:
            return False
        self._last_alert_at = now
        self._alerted_since_last_frame = True
        return True

    def note_frame(self, now: float) -> float | None:
        recovered_after = self.outage_seconds(now) if self._alerted_since_last_frame else None
        self.last_frame_at = now
        self._alerted_since_last_frame = False
        return recovered_after


def resolve_capture_source(
    source: str | int,
    timeout: float = 15.0,
    *,
    bypass_proxy: bool = True,
) -> str | int:
    """Resolve an IPEYE-compatible shared player page to its current HLS URL."""
    if not is_shared_video_page(source):
        return source
    page_parts = urlsplit(source)
    if page_parts.scheme.casefold() != "https" or not page_parts.hostname:
        raise RuntimeError("Страница общего доступа должна использовать HTTPS")
    _require_public_hostname(page_parts.hostname, page_parts.port or 443)
    session = requests.Session()
    # The camera is latency-sensitive. By default its player page is fetched
    # directly; Telegram keeps its separate proxy-aware HTTP session.
    session.trust_env = not bypass_proxy
    try:
        response = session.get(
            source,
            timeout=timeout,
            allow_redirects=False,
            headers={"User-Agent": "TankerWatch"},
            stream=True,
        )
        try:
            if 300 <= response.status_code < 400:
                raise RuntimeError("Перенаправление страницы видеопотока запрещено")
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except ValueError as exc:
                    raise RuntimeError("Некорректный размер страницы видеопотока") from exc
                if declared_size < 0 or declared_size > MAX_SHARED_PAGE_BYTES:
                    raise RuntimeError("Страница видеопотока слишком велика")
            chunks = []
            received = 0
            for chunk in response.iter_content(chunk_size=SHARED_PAGE_CHUNK_BYTES):
                if not chunk:
                    continue
                received += len(chunk)
                if received > MAX_SHARED_PAGE_BYTES:
                    raise RuntimeError("Страница видеопотока слишком велика")
                chunks.append(chunk)
            page_html = b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            response.close()
    finally:
        session.close()
    parser = _VideoSourceParser()
    parser.feed(page_html)
    if parser.source_url is None:
        raise RuntimeError("Страница общего доступа не содержит адрес видеопотока")
    stream_url = urljoin(source, parser.source_url)
    stream_parts = urlsplit(stream_url)
    if (
        stream_parts.scheme.casefold() != "https"
        or not stream_parts.hostname
        or stream_parts.username is not None
        or stream_parts.password is not None
    ):
        raise RuntimeError("Страница вернула небезопасный адрес видеопотока")
    hostname = stream_parts.hostname.casefold().rstrip(".")
    _require_public_hostname(hostname, stream_parts.port or 443)
    if not stream_parts.path.casefold().endswith((".m3u8", ".m3u")):
        # FFmpeg intentionally refuses HLS with both a non-standard URL suffix
        # and a generic MIME type. A fragment is not sent to the server but lets
        # FFmpeg identify this vendor's GetStream endpoint as HLS.
        stream_url = urlunsplit(
            (
                stream_parts.scheme,
                stream_parts.netloc,
                stream_parts.path,
                stream_parts.query,
                "stream.m3u8",
            )
        )
    return stream_url


def _require_public_hostname(hostname: str, port: int) -> None:
    normalized = hostname.casefold().rstrip(".")
    if normalized == "localhost" or normalized.endswith(".localhost"):
        raise RuntimeError("Локальный адрес видеопотока со внешней страницы запрещён")
    try:
        addresses = (ipaddress.ip_address(normalized),)
    except ValueError:
        try:
            resolved = socket.getaddrinfo(
                normalized,
                port,
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise RuntimeError("Не удалось проверить адрес видеопотока") from exc
        addresses = tuple(
            ipaddress.ip_address(item[4][0])
            for item in resolved
        )
    if not addresses or any(not address.is_global for address in addresses):
        raise RuntimeError("Приватный адрес видеопотока со внешней страницы запрещён")


def capture_backend_for(source: str | int, platform_name: str = sys.platform) -> int | None:
    """Choose a predictable backend for local cameras and network streams."""
    if platform_name == "win32" and isinstance(source, int):
        return cv2.CAP_DSHOW
    if isinstance(source, str) and urlsplit(source).scheme.casefold() in {
        "http",
        "https",
        "rtsp",
        "rtsps",
    }:
        return cv2.CAP_FFMPEG
    return None


def capture_open_parameters(source: str | int) -> list[int]:
    """Return FFmpeg open-only timeouts for network capture."""
    if capture_backend_for(source) != cv2.CAP_FFMPEG:
        return []
    return [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
        NETWORK_OPEN_TIMEOUT_MILLISECONDS,
        cv2.CAP_PROP_READ_TIMEOUT_MSEC,
        NETWORK_READ_TIMEOUT_MILLISECONDS,
    ]


def safe_source_name(source: str | int) -> str:
    """Hide credentials when a camera URL is written to logs."""
    if not isinstance(source, str) or "://" not in source:
        return str(source)
    parts = urlsplit(source)
    hostname = parts.hostname or "camera"
    if parts.port:
        hostname = f"{hostname}:{parts.port}"
    path = parts.path
    query = parts.query
    fragment = parts.fragment
    if is_shared_video_page(source):
        path = path.rsplit("/", 1)[0] + "/<private-link>"
        query = ""
        fragment = ""
    return urlunsplit((parts.scheme, hostname, path, query, fragment))


def rotate_frame(frame: np.ndarray, degrees: int) -> np.ndarray:
    """Rotate a frame counter-clockwise by the configured amount."""
    if degrees == 0:
        return frame
    if degrees == 90:
        return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    if degrees == 180:
        return cv2.rotate(frame, cv2.ROTATE_180)
    if degrees == 270:
        return cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    raise ValueError("rotation must be one of 0, 90, 180, 270 degrees")


class LatestFrameReader:
    """Continuously drains a stream and exposes only its newest frame."""

    def __init__(
        self,
        source: str | int,
        reconnect_delay: float = 5.0,
        *,
        width: int = 1280,
        height: int = 720,
        fourcc: str = "MJPG",
        rotation: int = 0,
        bypass_proxy: bool = True,
    ) -> None:
        self.source = source
        self.reconnect_delay = reconnect_delay
        self.width = width
        self.height = height
        self.fourcc = fourcc
        self.bypass_proxy = bypass_proxy
        if rotation not in {0, 90, 180, 270}:
            raise ValueError("rotation must be one of 0, 90, 180, 270 degrees")
        self.rotation = rotation
        self._condition = threading.Condition()
        self._frame: np.ndarray | None = None
        self._sequence = 0
        self._stop = threading.Event()
        self._capture: cv2.VideoCapture | None = None
        self._thread = threading.Thread(target=self._run, name="camera-reader", daemon=True)

    def start(self) -> "LatestFrameReader":
        self._thread.start()
        return self

    def _open(self) -> cv2.VideoCapture:
        if self.bypass_proxy:
            _add_no_proxy_host(self.source)
        resolved_source = resolve_capture_source(
            self.source,
            bypass_proxy=self.bypass_proxy,
        )
        if self.bypass_proxy:
            # HLS often lives on a different host than the public player page.
            # FFmpeg reads both spellings, depending on its Windows build.
            _add_no_proxy_host(resolved_source)
        _configure_ffmpeg_capture_options(
            resolved_source,
            bypass_proxy=self.bypass_proxy,
        )
        if resolved_source != self.source:
            LOG.info("Получен актуальный адрес HLS-потока со страницы общего доступа")
        backend = capture_backend_for(resolved_source)
        if backend is None:
            capture = cv2.VideoCapture(resolved_source)
        elif backend == cv2.CAP_FFMPEG:
            capture = cv2.VideoCapture(
                resolved_source,
                backend,
                capture_open_parameters(resolved_source),
            )
        else:
            capture = cv2.VideoCapture(resolved_source, backend)
            capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self.fourcc))
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return capture

    def _run(self) -> None:
        display_name = safe_source_name(self.source)
        while not self._stop.is_set():
            retry_delay = min(self.reconnect_delay, 1.0) if self._sequence else self.reconnect_delay
            try:
                capture = self._open()
            except Exception as exc:
                LOG.info(
                    "Не удалось открыть видеопоток %s (%s); повтор через %.1f с",
                    display_name,
                    type(exc).__name__,
                    retry_delay,
                )
                self._stop.wait(retry_delay)
                continue
            self._capture = capture
            if not capture.isOpened():
                LOG.info("Видеопоток пока недоступен: %s; повтор через %.1f с", display_name, retry_delay)
                capture.release()
                self._stop.wait(retry_delay)
                continue

            LOG.info("Видеопоток подключён: %s", display_name)
            while not self._stop.is_set():
                try:
                    ok, frame = capture.read()
                except Exception as exc:
                    LOG.info("Сбой чтения видеопотока %s (%s)", display_name, type(exc).__name__)
                    break
                if not ok or frame is None:
                    LOG.info("Кратковременная потеря видеопотока: %s", display_name)
                    break
                frame = rotate_frame(frame, self.rotation)
                with self._condition:
                    self._frame = frame
                    self._sequence += 1
                    self._condition.notify_all()
            capture.release()
            self._capture = None
            if not self._stop.is_set():
                self._stop.wait(min(self.reconnect_delay, 1.0))

    def get(self, after_sequence: int = 0, timeout: float = 10.0) -> tuple[int, np.ndarray | None]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._sequence <= after_sequence and not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._sequence, None
                self._condition.wait(remaining)
            if self._frame is None:
                return self._sequence, None
            return self._sequence, self._frame.copy()

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        capture = self._capture
        if capture is not None:
            capture.release()
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def __enter__(self) -> "LatestFrameReader":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()
