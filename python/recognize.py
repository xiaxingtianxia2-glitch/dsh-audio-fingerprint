#!/usr/bin/env python3
"""Local audio preprocessing + Shazam fingerprint recognition worker.

Reads one UTF-8 JSON request from stdin and writes one UTF-8 JSON response to
stdout. The original audio never leaves this machine: only the acoustic
fingerprint and request metadata are POSTed to Shazam's unofficial client API.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import wave
import zlib

try:
    from shazamio_core import Recognizer, SearchParams
except Exception as exc:  # dependency is reported as structured JSON below
    Recognizer = None
    SearchParams = None
    CORE_IMPORT_ERROR = exc
else:
    CORE_IMPORT_ERROR = None

DEFAULT_DURATION = 12
MIN_DURATION = 3
MAX_DURATION = 30
HTTP_TIMEOUT_SECONDS = 30
HTTP_ATTEMPTS = 3
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
    "Mobile/15E148 Safari/604.1"
)


class WorkerError(Exception):
    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        result = {"code": self.code, "message": self.message}
        if self.hint:
            result["hint"] = self.hint
        return result


def _tool(name: str, env_name: str) -> str:
    configured = os.environ.get(env_name)
    if configured:
        if Path(configured).is_file():
            return configured
        found = shutil.which(configured)
        if found:
            return found
        raise WorkerError(
            "DEPENDENCY_MISSING",
            f"{env_name} 指向的程序不存在：{configured}",
            f"将 {env_name} 设为 {name} 可执行文件的完整路径，或从 PATH 中移除无效设置。",
        )
    found = shutil.which(name)
    if not found:
        raise WorkerError(
            "DEPENDENCY_MISSING",
            f"找不到 {name}。",
            f"安装 FFmpeg（需同时包含 ffmpeg 和 ffprobe），并确保 {name} 在 PATH 中。",
        )
    return found


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError("MEDIA_TIMEOUT", "FFmpeg/FFprobe 处理音频超时。", "文件可能过大或损坏，尝试截取更短的片段。") from exc
    except OSError as exc:
        raise WorkerError("MEDIA_TOOL_FAILED", f"无法启动媒体工具：{exc}") from exc


def _stderr_excerpt(raw: bytes, limit: int = 700) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) > limit:
        text = text[-limit:]
    return text


def probe_media(source: Path) -> dict:
    ffprobe = _tool("ffprobe", "DSH_AUDIO_FINGERPRINT_FFPROBE")
    completed = _run(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=channels,sample_rate,codec_name:format=duration",
            "-of", "json",
            str(source),
        ],
        timeout=45,
    )
    if completed.returncode != 0:
        detail = _stderr_excerpt(completed.stderr)
        raise WorkerError(
            "UNREADABLE_MEDIA",
            "FFprobe 无法读取这个音频/视频文件。" + (f" 详情：{detail}" if detail else ""),
            "确认文件未损坏，并包含可解码的音轨。",
        )
    try:
        payload = json.loads(completed.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise WorkerError("UNREADABLE_MEDIA", "FFprobe 返回了无法解析的信息。") from exc

    streams = payload.get("streams") or []
    if not streams:
        raise WorkerError("NO_AUDIO_TRACK", "文件中没有可识别的音轨。")
    stream = streams[0]
    channels = stream.get("channels")
    if not isinstance(channels, int) or channels < 1:
        raise WorkerError("NO_AUDIO_TRACK", "无法确定音轨声道数。")

    duration = None
    for raw in ((payload.get("format") or {}).get("duration"), stream.get("duration")):
        try:
            value = float(raw)
            if math.isfinite(value) and value >= 0:
                duration = value
                break
        except (TypeError, ValueError):
            pass

    return {
        "channels": channels,
        "sampleRate": int(stream.get("sample_rate") or 0),
        "codec": stream.get("codec_name"),
        "durationSeconds": duration,
    }


def _wave_stats(wav_path: Path) -> dict:
    try:
        with wave.open(str(wav_path), "rb") as wav:
            frames = wav.getnframes()
            rate = wav.getframerate()
            width = wav.getsampwidth()
            raw = wav.readframes(frames)
    except (wave.Error, OSError) as exc:
        raise WorkerError("MEDIA_PROCESSING_FAILED", f"无法读取提取出的音频片段：{exc}") from exc

    if frames <= 0 or not raw:
        raise WorkerError(
            "EMPTY_CLIP",
            "所选起点之后没有可分析的音频。",
            "调小 startSeconds，或确认文件长度和起点。",
        )
    if width != 2:
        raise WorkerError("MEDIA_PROCESSING_FAILED", "内部音频格式不是 16 位 PCM。")

    # array('h') reads signed 16-bit little-endian samples without extra packages.
    from array import array

    samples = array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    peak = max(max(samples), -min(samples))
    mean_square = sum(value * value for value in samples) / len(samples)
    return {
        "frames": frames,
        "sampleRate": rate,
        "durationSeconds": frames / float(rate),
        "peakAmplitude": int(peak),
        "rmsAmplitude": round(math.sqrt(mean_square), 2),
    }


def extract_clip(
    source: Path,
    output: Path,
    start: float,
    duration: int,
    source_channels: int,
    suppress_center: bool,
) -> dict:
    ffmpeg = _tool("ffmpeg", "DSH_AUDIO_FINGERPRINT_FFMPEG")
    apply_filter = suppress_center and source_channels >= 2
    note = None

    def build_command(use_filter: bool) -> list[str]:
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-nostdin",
            "-y",
            "-ss", f"{start:.3f}",
            "-i", str(source),
            "-t", str(duration),
            "-map", "0:a:0",
            "-vn", "-sn", "-dn",
        ]
        if use_filter:
            # L-R difference suppresses material panned to the center.
            cmd.extend(["-af", "pan=mono|c0=0.5*c0-0.5*c1"])
        cmd.extend(["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", str(output)])
        return cmd

    def run_extract(use_filter: bool) -> None:
        completed = _run(build_command(use_filter), timeout=90)
        if completed.returncode != 0:
            detail = _stderr_excerpt(completed.stderr)
            if "matches no streams" in detail or "Could not find codec parameters" in detail:
                raise WorkerError("NO_AUDIO_TRACK", "文件中没有可解码的音轨。")
            raise WorkerError(
                "MEDIA_PROCESSING_FAILED",
                "FFmpeg 提取音频片段失败。" + (f" 详情：{detail}" if detail else ""),
            )

    run_extract(apply_filter)
    stats = _wave_stats(output)

    fallback_reason = None
    if apply_filter and stats["peakAmplitude"] <= 1:
        # Identical L/R channels (dual mono) cancel to silence. Retry with a
        # normal mono downmix so the tool still works on those files.
        run_extract(False)
        stats = _wave_stats(output)
        apply_filter = False
        fallback_reason = "左右声道相减后为静音，已改用普通单声道混音。"

    if stats["peakAmplitude"] <= 1:
        raise WorkerError(
            "SILENT_AUDIO",
            "提取出的片段是静音，无法生成有效指纹。",
            "检查音量，或换一个包含清晰音乐/环境音的起点。",
        )

    if suppress_center and source_channels < 2:
        note = "源音频是单声道，无法用左右声道相减削弱人声；已直接使用原声道。"
    elif fallback_reason:
        note = fallback_reason
    elif suppress_center:
        note = "已对立体声执行左声道减右声道（L−R），削弱居中的人声。"
    else:
        note = "未启用居中声道削弱，直接混为单声道分析。"

    return {
        "analysis": stats,
        "centerSuppression": {
            "requested": suppress_center,
            "applied": apply_filter,
            "method": "stereo-left-minus-right" if apply_filter else "none",
            "note": note,
        },
    }


def _finite_number(value) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def normalize_track(track: dict, matches: list[dict]) -> dict:
    key = track.get("key") or track.get("id")
    track_id = str(key) if key is not None else ""
    title = track.get("title") if isinstance(track.get("title"), str) else "未知曲名"
    artist = track.get("subtitle") if isinstance(track.get("subtitle"), str) else "未知艺人"

    images = track.get("images") if isinstance(track.get("images"), dict) else {}
    album_art = images.get("coverarthq") or images.get("coverart")

    album = None
    genres = []
    genre_map = track.get("genres")
    if isinstance(genre_map, dict):
        for value in genre_map.values():
            if isinstance(value, str) and value and value not in genres:
                genres.append(value)
    sections = track.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, dict):
                continue
            metadata = section.get("metadata")
            if isinstance(metadata, list):
                for item in metadata:
                    if isinstance(item, dict) and item.get("title") == "Album" and isinstance(item.get("text"), str):
                        album = item["text"]
                        break

    apple_music_id = None
    hub = track.get("hub") if isinstance(track.get("hub"), dict) else {}
    actions = hub.get("actions") if isinstance(hub.get("actions"), list) else []
    for action in actions:
        if isinstance(action, dict) and action.get("type") == "applemusicplay" and action.get("id"):
            apple_music_id = str(action["id"])
            break

    share = track.get("share") if isinstance(track.get("share"), dict) else {}
    shazam_url = share.get("href") if isinstance(share.get("href"), str) else None
    if not shazam_url and track_id:
        shazam_url = f"https://www.shazam.com/track/{track_id}"

    info = {
        "title": title,
        "artist": artist,
        "trackId": track_id,
        "shazamUrl": shazam_url,
    }
    if album:
        info["album"] = album
    if genres:
        info["genres"] = genres
    if isinstance(album_art, str):
        info["albumArt"] = album_art
    if apple_music_id:
        info["appleMusicId"] = apple_music_id
    return info


def normalize_response(payload: dict) -> dict | None:
    raw_matches = payload.get("matches")
    track = payload.get("track")
    if not isinstance(raw_matches, list) or not raw_matches or not isinstance(track, dict):
        return None

    matches = []
    for raw in raw_matches:
        if not isinstance(raw, dict):
            continue
        item = {
            "id": str(raw["id"]) if raw.get("id") is not None else None,
            "offsetSeconds": _finite_number(raw.get("offset")),
            "timeSkew": _finite_number(raw.get("timeskew")),
            "frequencySkew": _finite_number(raw.get("frequencyskew")),
        }
        if isinstance(raw.get("channel"), str):
            item["channel"] = raw["channel"]
        matches.append(item)
    if not matches:
        return None

    return {
        "track": normalize_track(track, matches),
        "match": matches[0],
        "matches": matches,
    }


def post_fingerprint(signature) -> dict:
    song = signature.signature
    uid = lambda: str(uuid.uuid4()).upper()
    url = (
        "https://amp.shazam.com/discovery/v5/en/US/iphone/-/tag/"
        f"{uid()}/{uid()}?sync=true&webv3=true&sampling=true&connected="
        "&shazamapiversion=v3&sharehub=true&hubv5minorversion=v5.1"
        "&hidelb=true&video=v3"
    )
    payload = {
        "timezone": signature.timezone,
        "signature": {"uri": song.uri, "samplems": song.samples},
        "timestamp": signature.timestamp,
        "context": {},
        "geolocation": {},
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Language": "en-US",
        "X-Shazam-Platform": "IPHONE",
        "X-Shazam-AppVersion": "14.1.0",
        "User-Agent": USER_AGENT,
    }

    last_error = None
    raw = None
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                raw = response.read()
                encoding = (response.headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip":
                    raw = gzip.decompress(raw)
                elif encoding == "deflate":
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                break
        except urllib.error.HTTPError as exc:
            detail = _stderr_excerpt(exc.read(), 350)
            last_error = WorkerError(
                f"SHAZAM_HTTP_{exc.code}",
                f"Shazam 接口返回 HTTP {exc.code}。" + (f" 详情：{detail}" if detail else ""),
                "该接口是未公开的客户端接口，可能暂时限流或已变更；稍后重试。",
            )
            if exc.code in RETRYABLE_STATUS and attempt < HTTP_ATTEMPTS:
                time.sleep(attempt)
                continue
            raise last_error from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            last_error = WorkerError(
                "NETWORK_ERROR",
                f"无法连接 Shazam 指纹接口：{reason}",
                "检查本机网络、代理或防火墙；生成指纹本身在本地完成。",
            )
            if attempt < HTTP_ATTEMPTS:
                time.sleep(attempt)
                continue
            raise last_error from exc

    if raw is None:
        raise last_error or WorkerError("NETWORK_ERROR", "没有收到 Shazam 的响应。")
    try:
        answer = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        excerpt = raw[:200].decode("utf-8", errors="replace")
        raise WorkerError(
            "INVALID_RESPONSE",
            "Shazam 返回的不是预期的 JSON。" + (f" 开头：{excerpt}" if excerpt else ""),
            "接口可能已变更。",
        ) from exc
    if not isinstance(answer, dict):
        raise WorkerError("INVALID_RESPONSE", "Shazam 返回了非对象 JSON。")
    return answer


async def fingerprint(wav_path: Path, duration: int, stats: dict, source: Path, start: float, source_info: dict, suppress_center: bool) -> tuple:
    recognizer = Recognizer(segment_duration_seconds=duration)
    try:
        # shazamio-core's recognize_path returns an awaitable backed by a running loop.
        signature = await recognizer.recognize_path(str(wav_path), SearchParams(duration))
    except Exception as exc:
        raise WorkerError(
            "FINGERPRINT_FAILED",
            f"本地音频指纹生成失败：{exc}",
            "确认片段包含足够清晰的声音，可尝试更换起点或 9–12 秒的片段。",
        ) from exc

    segment = {
        "startSeconds": start,
        "requestedDurationSeconds": duration,
        "analyzedMilliseconds": int(signature.signature.samples),
        "extractedClipSeconds": round(stats["durationSeconds"], 3),
        "sourceDurationSeconds": round(source_info["durationSeconds"], 3) if source_info["durationSeconds"] is not None else None,
        "sourceChannels": source_info["channels"],
        "sourceSampleRate": source_info.get("sampleRate"),
        "sourceCodec": source_info.get("codec"),
    }
    return signature, segment


async def analyze(request: dict) -> dict:
    if Recognizer is None or SearchParams is None:
        raise WorkerError(
            "DEPENDENCY_MISSING",
            f"Python 依赖 shazamio-core 不可用：{CORE_IMPORT_ERROR}",
            "用运行本插件的同一个 Python 执行：python -m pip install shazamio-core==2.0.0",
        )

    raw_path = request.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise WorkerError("INVALID_INPUT", "path 必须是非空字符串。")
    cleaned = raw_path.strip().strip(chr(34))
    cleaned = os.path.expandvars(os.path.expanduser(cleaned))
    source = Path(cleaned)
    try:
        source = source.resolve(strict=True)
    except OSError as exc:
        raise WorkerError("FILE_NOT_FOUND", f"找不到音频/视频文件：{cleaned}") from exc
    if not source.is_file():
        raise WorkerError("NOT_A_FILE", f"路径不是文件：{source}")

    start = request.get("startSeconds", 0)
    duration = request.get("durationSeconds", DEFAULT_DURATION)
    suppress_center = request.get("suppressCenter", True)
    verify = request.get("verify", False)
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0:
        raise WorkerError("INVALID_INPUT", "startSeconds 必须是大于等于 0 的有限数字。")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or int(duration) != duration or not (MIN_DURATION <= duration <= MAX_DURATION):
        raise WorkerError("INVALID_INPUT", f"durationSeconds 必须是 {MIN_DURATION}–{MAX_DURATION} 之间的整数。")
    duration = int(duration)
    start = float(start)
    if not isinstance(suppress_center, bool) or not isinstance(verify, bool):
        raise WorkerError("INVALID_INPUT", "suppressCenter 和 verify 必须是布尔值。")

    source_info = probe_media(source)
    source_duration = source_info["durationSeconds"]
    if source_duration is not None:
        if start >= source_duration:
            raise WorkerError(
                "START_OUT_OF_RANGE",
                f"起点 {start:.2f} 秒超过音频总时长 {source_duration:.2f} 秒。",
                "把 startSeconds 调小到文件范围内。",
            )
        remaining = source_duration - start
        if remaining < MIN_DURATION:
            raise WorkerError(
                "CLIP_TOO_SHORT",
                f"从 {start:.2f} 秒起只剩 {remaining:.2f} 秒，不足以可靠识别。",
                f"把 startSeconds 调到不超过 {max(0.0, source_duration - MIN_DURATION):.2f} 秒。",
            )

    with tempfile.TemporaryDirectory(prefix="dsh-audio-fingerprint-") as temp_dir:
        temp = Path(temp_dir)

        async def probe_segment(segment_start: float) -> tuple:
            wav_path = temp / f"probe-{int(segment_start * 1000)}.wav"
            extracted = extract_clip(source, wav_path, segment_start, duration, source_info["channels"], suppress_center)
            stats = extracted["analysis"]
            signature, segment = await fingerprint(wav_path, duration, stats, source, segment_start, source_info, suppress_center)
            segment["centerSuppression"] = extracted["centerSuppression"]
            answer = post_fingerprint(signature)
            normalized = normalize_response(answer)
            # The raw signature is never returned or logged.
            signature = None
            return normalized, segment

        result, first_segment = await probe_segment(start)
        warnings = []
        if duration >= 15:
            warnings.append("当前片段达到 15 秒或更长；Shazam 客户端对 9–12 秒的片段通常更稳定。")
        if source_info["durationSeconds"] is not None and start + duration > source_info["durationSeconds"] + 0.05:
            warnings.append(f"片段到达文件末尾，实际只分析了约 {first_segment['extractedClipSeconds']:.2f} 秒。")

        if result is None:
            response = {
                "ok": True,
                "found": False,
                "message": "未在 Shazam 中找到匹配曲目。",
                "hint": "尝试更换 startSeconds，让片段包含清晰、持续的音乐（通常 9–12 秒）；纯对白、静音或噪声可能无法识别。",
                "segment": first_segment,
            }
            if warnings:
                response["warnings"] = warnings
            return response

        response = {
            "ok": True,
            "found": True,
            **result,
            "segment": first_segment,
        }
        if warnings:
            response["warnings"] = warnings

        if verify:
            second_start = start + duration
            verification = {
                "attempted": True,
                "secondStartSeconds": second_start,
                "expectedOffsetDeltaSeconds": duration,
            }
            if source_info["durationSeconds"] is not None and second_start + 1 > source_info["durationSeconds"]:
                verification.update({
                    "verdict": "unverified",
                    "reason": "文件中没有足够的后续音频可用于第二段校验。",
                })
            else:
                try:
                    second, second_segment = await probe_segment(second_start)
                except WorkerError as exc:
                    verification.update({"verdict": "unverified", "reason": f"第二段查询失败：{exc.message}"})
                else:
                    verification["secondSegment"] = second_segment
                    if second is None:
                        verification.update({"verdict": "unverified", "reason": "紧接着的下一段没有匹配到曲目。"})
                    else:
                        verification["secondMatch"] = second["match"]
                        verification["secondTrack"] = second["track"]
                        same_track = bool(result["track"]["trackId"]) and result["track"]["trackId"] == second["track"]["trackId"]
                        off1 = result["match"].get("offsetSeconds")
                        off2 = second["match"].get("offsetSeconds")
                        if not same_track:
                            verification.update({
                                "verdict": "different-track",
                                "reason": "相邻片段返回了不同的 Shazam 曲目 ID。",
                            })
                        elif not isinstance(off1, (int, float)) or not isinstance(off2, (int, float)):
                            verification.update({"verdict": "unverified", "reason": "响应缺少原曲偏移，无法比较。"})
                        else:
                            delta = off2 - off1
                            error = delta - duration
                            tolerance = max(2.0, duration * 0.2)
                            consistent = abs(error) <= tolerance
                            verification.update({
                                "offsetDeltaSeconds": round(delta, 4),
                                "offsetErrorSeconds": round(error, 4),
                                "toleranceSeconds": tolerance,
                                "consistent": consistent,
                                "verdict": "consistent" if consistent else "inconsistent",
                                "reason": (
                                    "两个相邻片段命中同一曲目，原曲偏移的增量与片段起点间隔一致。"
                                    if consistent
                                    else "两个片段命中同一曲目，但原曲偏移的增量与片段起点间隔相差较大。"
                                ),
                            })
            response["verification"] = verification

        return response


def write_json(payload: dict) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
        request = json.loads(raw) if raw.strip() else {}
        if not isinstance(request, dict):
            raise WorkerError("INVALID_INPUT", "请求必须是 JSON 对象。")
        result = asyncio.run(analyze(request))
        write_json(result)
        return 0
    except WorkerError as exc:
        write_json({"ok": False, "error": exc.as_dict()})
        return 0
    except Exception as exc:  # keep the Node side machine-readable even for bugs
        write_json({
            "ok": False,
            "error": {
                "code": "INTERNAL_ERROR",
                "message": f"识曲工作进程发生未预期错误：{type(exc).__name__}: {exc}",
            },
        })
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
