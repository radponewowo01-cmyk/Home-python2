import ipaddress
import math
import os
import re
import shutil
import socket
import subprocess
import time
from urllib.parse import urljoin, urlsplit

import requests


MAX_MEDIA_BYTES = 150 * 1024 * 1024
MAX_MEDIA_SEGMENT_SECONDS = 90 * 60
MAX_DOWNLOAD_SECONDS = 300
MAX_REDIRECTS = 5
MEDIA_CHUNK_SIZE = 64 * 1024


class MediaProcessingError(Exception):
    pass


def parse_timecode(value):
    if not isinstance(value, str):
        raise MediaProcessingError("請輸入有效的時間，格式為 MM:SS 或 HH:MM:SS。")

    parts = value.strip().split(":")
    if len(parts) not in (2, 3) or any(not re.fullmatch(r"\d{1,2}", part) for part in parts):
        raise MediaProcessingError("請輸入有效的時間，格式為 MM:SS 或 HH:MM:SS。")

    numbers = [int(part) for part in parts]
    if numbers[-1] > 59 or (len(parts) == 3 and numbers[-2] > 59):
        raise MediaProcessingError("時間的分鐘與秒數必須小於 60。")

    if len(parts) == 2:
        minutes, seconds = numbers
        return minutes * 60 + seconds

    hours, minutes, seconds = numbers
    return hours * 3600 + minutes * 60 + seconds


def _normalized_host(host):
    try:
        return host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise MediaProcessingError("媒體網址的網域名稱無效。") from error


def validate_media_url(url, allowed_hosts):
    if not isinstance(url, str) or len(url) > 4096:
        raise MediaProcessingError("請輸入有效的媒體檔網址。")

    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError as error:
        raise MediaProcessingError("媒體網址格式無效。") from error

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port != 443)
    ):
        raise MediaProcessingError("請使用 HTTPS 的直接媒體檔網址。")

    host = _normalized_host(parsed.hostname)
    blocked_media_domains = (
        "youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
        "googlevideo.com",
    )
    if any(host == domain or host.endswith(f".{domain}") for domain in blocked_media_domains):
        raise MediaProcessingError("不支援 YouTube 影片頁面網址；請提供授權的直接媒體檔網址。")

    normalized_allowed_hosts = {
        _normalized_host(item.strip())
        for item in allowed_hosts
        if item.strip()
    }
    if host not in normalized_allowed_hosts:
        raise MediaProcessingError("此媒體網址網域尚未列入伺服器允許清單。")

    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        }
    except OSError as error:
        raise MediaProcessingError("無法解析媒體網址的網域。") from error
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise MediaProcessingError("媒體網址必須指向公開的網路主機。")

    return url.strip()


def download_media(url, destination, allowed_hosts):
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    current_url = url
    session = requests.Session()
    session.trust_env = False

    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            current_url = validate_media_url(current_url, allowed_hosts)
            with session.get(
                current_url,
                stream=True,
                allow_redirects=False,
                timeout=(10, 20),
                headers={"User-Agent": "Home-python2 media converter"},
            ) as response:
                if response.is_redirect or response.is_permanent_redirect:
                    location = response.headers.get("Location")
                    if not location or redirect_count == MAX_REDIRECTS:
                        raise MediaProcessingError("媒體來源重新導向次數過多或網址無效。")
                    current_url = urljoin(current_url, location)
                    continue

                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if not (
                    content_type.startswith("audio/")
                    or content_type.startswith("video/")
                    or content_type in {
                        "application/octet-stream",
                        "application/mp4",
                        "application/x-download",
                        "binary/octet-stream",
                    }
                ):
                    raise MediaProcessingError("來源網址沒有回傳可辨識的音訊或影片檔案。")

                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        if int(content_length) > MAX_MEDIA_BYTES:
                            raise MediaProcessingError("媒體檔超過 150 MB 上限。")
                    except ValueError as error:
                        raise MediaProcessingError("媒體來源回傳了無效的檔案大小。") from error

                total_bytes = 0
                with open(destination, "wb") as output:
                    for chunk in response.iter_content(chunk_size=MEDIA_CHUNK_SIZE):
                        if time.monotonic() > deadline:
                            raise MediaProcessingError("媒體下載逾時，請稍後再試。")
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > MAX_MEDIA_BYTES:
                            raise MediaProcessingError("媒體檔超過 150 MB 上限。")
                        output.write(chunk)

                if total_bytes == 0:
                    raise MediaProcessingError("媒體來源回傳了空檔案。")
                return
    except MediaProcessingError:
        raise
    except requests.RequestException as error:
        raise MediaProcessingError("媒體下載失敗，請檢查網址或稍後再試。") from error
    finally:
        session.close()


def _find_executable(environment_name, executable_name):
    configured_path = os.environ.get(environment_name)
    executable = configured_path or shutil.which(executable_name)
    if not executable:
        raise MediaProcessingError(
            f"伺服器找不到 {executable_name}，請安裝 FFmpeg 並確認執行檔位於 PATH。"
        )
    return executable


def convert_media_segment(source_path, output_path, start_seconds, end_seconds):
    if end_seconds <= start_seconds:
        raise MediaProcessingError("結束時間必須晚於開始時間。")
    if end_seconds - start_seconds > MAX_MEDIA_SEGMENT_SECONDS:
        raise MediaProcessingError("單次轉檔區段不可超過 90 分鐘。")

    ffprobe = _find_executable("FFPROBE_PATH", "ffprobe")
    ffmpeg = _find_executable("FFMPEG_PATH", "ffmpeg")
    try:
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                source_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise MediaProcessingError("讀取媒體檔資訊逾時，請稍後再試。") from error
    try:
        media_duration = float(probe.stdout.strip())
    except ValueError as error:
        raise MediaProcessingError("無法讀取媒體檔長度或檔案格式不支援。") from error
    if probe.returncode != 0 or not math.isfinite(media_duration) or media_duration <= 0:
        raise MediaProcessingError("無法讀取媒體檔長度或檔案格式不支援。")
    if end_seconds > media_duration:
        raise MediaProcessingError("結束時間超過媒體檔片長。")

    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                str(start_seconds),
                "-i",
                source_path,
                "-t",
                str(end_seconds - start_seconds),
                "-map",
                "0:a:0",
                "-vn",
                "-codec:a",
                "libmp3lame",
                "-q:a",
                "2",
                "-y",
                output_path,
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise MediaProcessingError("MP3 轉檔逾時，請縮短選取區段後再試。") from error
    if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise MediaProcessingError("MP3 轉檔失敗；請確認來源包含可轉換的音訊。")
