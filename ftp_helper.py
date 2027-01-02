#!/usr/bin/env python3
"""Local-only FTP bridge for Nebula ISO2GOD. Binds to loopback, never the LAN."""
from __future__ import annotations
import ftplib
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

HOST = "127.0.0.1"

def _pick_port(preferred: int) -> int:
    """Use the preferred port when it is free; otherwise let the OS choose a
    free port. This app must never steal (or fail on) a port another Nebula
    app is already serving on 127.0.0.1 — each app needs its own origin."""
    probe = socket.socket()
    try:
        try:
            probe.bind((HOST, preferred))
            return preferred
        finally:
            probe.close()
    except OSError:
        probe = socket.socket()
        try:
            probe.bind((HOST, 0))
            return probe.getsockname()[1]
        finally:
            probe.close()

# Default moved to 8766 so Nebula ISO2GOD no longer shares the default
# local port with NebulaConvert. Override with ISO2GOD_PORT if needed.
PORT = _pick_port(int(os.environ.get("ISO2GOD_PORT", "8766")))
CONNECT_TIMEOUT = 25
TRANSFER_IDLE_TIMEOUT = 180  # Console USB/network writes can pause; allow 3 minutes without a packet.
ROOT = Path(__file__).resolve().parent
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.Lock()
CONFIG = None
ACTIVE = {}
DRAG_EXPORTS = {}
LOCAL_OUTPUT_SESSIONS = {}
LOCAL_OUTPUT_FILES = {}
LOCAL_OUTPUT_SESSION_TTL = 12 * 60 * 60
LOCAL_OUTPUT_MAX_FILE = 20 * 1024 * 1024 * 1024
FTP_FILE_MAX_BYTES = 100 * 1024 * 1024 * 1024
DRAG_EXPORT_MAX_BYTES = 64 * 1024 * 1024
DRAG_EXPORT_TTL_SECONDS = 15 * 60
DOWNLOAD_TICKETS = {}
DOWNLOAD_TICKET_TTL_SECONDS = 5 * 60
REMOTE_PKG_SERVERS = {}
REMOTE_PKG_SERVER_IDLE_TTL_SECONDS = 6 * 60 * 60
REMOTE_PKG_FILE_MAX_BYTES = 100 * 1024 * 1024 * 1024
RAR_PKG_MAX_BYTES = 100 * 1024 * 1024 * 1024
RAR_PKG_SESSION_TTL_SECONDS = 60 * 60
RAR_PKG_SESSIONS = {}
RAR_PKG_ARCHIVES = {}
RAR_PKG_FILES = {}
RAR_PKG_UPLOADS = {}
RAR_PKG_ARCHIVE_MAX_BYTES = 100 * 1024 * 1024 * 1024
DIRECT_FTP_PKG_STREAMS = {}
DIRECT_FTP_PKG_MAX_CHUNK_BYTES = 8 * 1024 * 1024
DIRECT_FTP_PKG_IDLE_TTL_SECONDS = 15 * 60
DIRECT_FTP_PKG_STATUS_TTL_SECONDS = 60 * 60


def send_json(handler, status, obj):
    data = json.dumps(obj).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def ftp_login(cfg):
    ftp = ftplib.FTP()
    ftp.connect(cfg["host"], cfg["port"], timeout=CONNECT_TIMEOUT)
    ftp.login(cfg["user"], cfg["password"])
    # Keep connection/login failures quick, but tolerate slow console storage writes.
    ftp.timeout = TRANSFER_IDLE_TIMEOUT
    control = getattr(ftp, "sock", None)
    if control is not None:
        control.settimeout(TRANSFER_IDLE_TIMEOUT)
    ftp.set_pasv(True)
    return ftp


def clean_segments(segments, allow_empty=False):
    if not isinstance(segments, list) or (not allow_empty and not segments) or len(segments) > 64:
        raise ValueError("Invalid remote path.")
    result = []
    for seg in segments:
        name = str(seg)
        if not name or name in (".", "..") or "/" in name or "\\" in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise ValueError("Unsafe path segment.")
        result.append(name)
    return result


def clean_name(value):
    name = str(value or "")
    if not name or name in (".", "..") or "/" in name or "\\" in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("Invalid file or folder name.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("File or folder name is too long.")
    return name

def mac_local_folder_picker_available():
    return sys.platform == "darwin" and shutil.which("osascript") is not None


def _direct_pkg_stream_remove_remote(item):
    """Best-effort removal of a partial file created by this stream (never a pre-existing file)."""
    try:
        ftp = ftp_login(item["config"])
        try:
            ftp_cwd(ftp, item["config"], item["segments"])
            ftp.delete(item["name"])
            return True
        finally:
            try: ftp.quit()
            except Exception: pass
    except Exception:
        return False


def _direct_pkg_stream_abort(ident, message):
    with LOCK:
        item = DIRECT_FTP_PKG_STREAMS.get(ident)
        if not item or item.get("state") in ("done", "error"):
            return item
        item["state"] = "aborting"
        data_sock, ftp = item.get("dataSocket"), item.get("ftp")
    if data_sock is not None:
        try: data_sock.shutdown(socket.SHUT_RDWR)
        except Exception: pass
        try: data_sock.close()
        except Exception: pass
    if ftp is not None:
        try: ftp.close()
        except Exception: pass
    removed = _direct_pkg_stream_remove_remote(item)
    with LOCK:
        item["state"] = "error"
        item["error"] = str(message or "Direct FTP transfer was canceled.")
        item["partialRemoved"] = bool(removed)
        item["finished"] = time.time()
        item["dataSocket"] = None
        item["ftp"] = None
    return item


def cleanup_direct_ftp_pkg_streams():
    now = time.time()
    with LOCK:
        stale = [(key, value) for key, value in DIRECT_FTP_PKG_STREAMS.items()
                 if value.get("state") in ("opening", "uploading")
                 and now - value.get("lastActivity", now) > DIRECT_FTP_PKG_IDLE_TTL_SECONDS]
        expired = [key for key, value in DIRECT_FTP_PKG_STREAMS.items()
                   if value.get("state") in ("done", "error")
                   and value.get("finished", now) + DIRECT_FTP_PKG_STATUS_TTL_SECONDS <= now]
        for key in expired:
            DIRECT_FTP_PKG_STREAMS.pop(key, None)
    for key, _item in stale:
        _direct_pkg_stream_abort(key, "Direct FTP stream expired after inactivity; any partial remote file was removed if the FTP server allowed it.")


def choose_local_output_folder():
    """Open the macOS native folder picker for Safari/local-helper output."""
    if not mac_local_folder_picker_available():
        raise RuntimeError("The native folder picker is available only from the macOS local helper.")
    script = 'POSIX path of (choose folder with prompt "Choose the GOD output folder")'
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        if "-128" in detail or "User canceled" in detail or "user canceled" in detail:
            return None
        raise RuntimeError(detail or "The macOS folder picker failed.")
    raw_path = result.stdout.strip()
    if not raw_path:
        return None
    root = Path(raw_path).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("The selected output destination is not a folder.")
    return root


def _order_remote_pkg_files(paths):
    """Validate a single PKG or a complete, consecutively numbered multipart PKG."""
    paths = [Path(path).expanduser().resolve(strict=True) for path in paths]
    if not paths or len(paths) > 64:
        raise ValueError("Choose one PKG or up to 64 numbered PKG pieces.")
    for path in paths:
        if not path.is_file():
            raise ValueError("Every selected package piece must be a regular file.")
        size = path.stat().st_size
        if size <= 0 or size > REMOTE_PKG_FILE_MAX_BYTES:
            raise ValueError("Each selected PKG piece must be non-empty and no larger than 100 GiB.")
    if len(paths) == 1 and paths[0].name.lower().endswith(".pkg"):
        return paths
    if len(paths) == 1:
        raise ValueError("Choose one complete .pkg file, or select all numbered pieces together.")

    # flatz RPI expects split-package URLs in piece-index order. Accept the common
    # _0.pkg / .0.pkg / -0.pkg and .pkg.0 naming variants, but never guess order.
    piece_patterns = (
        re.compile(r"^(?P<base>.+?)[._ -](?P<index>[0-9]+)\.pkg$", re.I),
        re.compile(r"^(?P<base>.+?\.pkg)\.(?P<index>[0-9]+)$", re.I),
    )
    indexed = []
    bases = set()
    parent_dirs = set()
    for path in paths:
        match = next((m for pattern in piece_patterns if (m := pattern.fullmatch(path.name))), None)
        if not match:
            raise ValueError("For split RPI packages, select all pieces whose filenames end in _0.pkg, _1.pkg… (or .pkg.0, .pkg.1…).")
        bases.add(match.group("base").casefold())
        parent_dirs.add(str(path.parent))
        indexed.append((int(match.group("index")), path))
    if len(bases) != 1 or len(parent_dirs) != 1:
        raise ValueError("Selected pieces must belong to the same package in one folder; choose only one numbered set.")
    indexed.sort(key=lambda item: item[0])
    indices = [item[0] for item in indexed]
    if indices != list(range(len(indexed))):
        raise ValueError("Select every package piece exactly once, from piece 0 through the last piece; no pieces may be missing.")
    total = sum(path.stat().st_size for _index, path in indexed)
    if total > REMOTE_PKG_FILE_MAX_BYTES:
        raise ValueError("The combined package pieces exceed the 100 GiB limit.")
    return [path for _index, path in indexed]


def choose_rar_archive():
    """Select one local RAR archive on macOS without copying it into a browser buffer."""
    if not mac_local_folder_picker_available():
        raise RuntimeError("RAR-to-PKG extraction requires the macOS local helper.")
    script = 'POSIX path of (choose file with prompt "Choose a RAR archive that contains an existing PKG")'
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        if "-128" in detail or "User canceled" in detail or "user canceled" in detail:
            return None
        raise RuntimeError(detail or "The macOS file picker failed.")
    raw_path = result.stdout.strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() != ".rar":
        raise ValueError("Choose one .rar file. Split-volume archives are not supported by this tool.")
    return path


def _rar_bsdtar():
    candidates = [shutil.which("bsdtar"), "/opt/homebrew/bin/bsdtar", "/usr/local/bin/bsdtar", "/usr/bin/bsdtar"]
    candidate = next((value for value in candidates if value and Path(value).is_file()), "")
    if not candidate:
        raise RuntimeError("The Mac bsdtar/libarchive extractor was not found. Install libarchive (for example, with Homebrew: brew install libarchive) and retry. Password-protected or unsupported RAR variants may still need manual extraction.")
    return candidate


def _rar_7zip_binary():
    candidates = [shutil.which("7zz"), shutil.which("7z"), shutil.which("7za"),
                  "/opt/homebrew/bin/7zz", "/opt/homebrew/bin/7z",
                  "/usr/local/bin/7zz", "/usr/local/bin/7z"]
    binary = next((value for value in candidates if value and Path(value).is_file()), "")
    if not binary:
        raise RuntimeError("Password-protected RARs need the 7-Zip command-line extractor. Install it on this Mac (Homebrew: brew install sevenzip), keep the password out of chat, then retry.")
    return binary


def _validate_rar_password(password):
    value = str(password or "")
    if any(char in value for char in ("\x00", "\r", "\n")) or len(value.encode("utf-8")) > 1024:
        raise ValueError("The RAR password contains unsupported characters or is too long.")
    return value


def _validate_rar_volume_specs(files):
    """Validate a single RAR or a complete, consecutively numbered .partN.rar set."""
    if not isinstance(files, list) or not 1 <= len(files) <= 64:
        raise ValueError("Choose one RAR or between 2 and 64 parts from one multipart RAR set.")
    specs = []
    total = 0
    seen_names = set()
    for raw in files:
        if not isinstance(raw, dict):
            raise ValueError("Invalid RAR volume selection.")
        name = clean_name(raw.get("name", ""))
        if Path(name).suffix.lower() != ".rar":
            raise ValueError("For multipart RARs, select all .partN.rar volumes together.")
        try:
            size = int(raw.get("size", -1))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid RAR volume size.") from exc
        if isinstance(raw.get("size"), bool) or size <= 0:
            raise ValueError("Every RAR volume must be larger than 0 bytes.")
        total += size
        if total > RAR_PKG_ARCHIVE_MAX_BYTES:
            raise ValueError("The selected RAR set exceeds the 100 GiB total size limit.")
        key = name.casefold()
        if key in seen_names:
            raise ValueError("The RAR volume selection contains a duplicate filename.")
        seen_names.add(key)
        match = re.fullmatch(r"(.+)\.part(\d+)\.rar", name, re.IGNORECASE)
        specs.append({"name": name, "expected": size,
                      "volumeNumber": int(match.group(2)) if match else None,
                      "stem": match.group(1).casefold() if match else None})
    if len(specs) > 1:
        if any(spec["volumeNumber"] is None for spec in specs):
            raise ValueError("Select one regular .rar file, or every volume named .part1.rar, .part2.rar, and so on from one set.")
        stems = {spec["stem"] for spec in specs}
        numbers = sorted(spec["volumeNumber"] for spec in specs)
        if len(stems) != 1:
            raise ValueError("The selected RAR parts have different base names; choose every part from one archive only.")
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError("RAR parts must include part1 and every consecutive part through the last selected volume.")
        specs.sort(key=lambda spec: spec["volumeNumber"])
    return specs, total


class RarPkgScanError(ValueError):
    """A RAR scan failure with a local-only, password-free diagnostic report."""
    def __init__(self, message, diagnostics):
        super().__init__(message)
        self.diagnostics = diagnostics


def _rar_member_name_for_log(value):
    name = str(value or "").replace("\\", "/")
    name = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else "?" for ch in name)
    return name[:512]


def _rar_safe_diagnostic_error(error, archive, password=""):
    message = str(error) or error.__class__.__name__
    try: message = message.replace(str(Path(archive).resolve()), "<staged-archive>")
    except Exception: pass
    if password: message = message.replace(password, "[redacted]")
    return " ".join(message.split())[:1600]


def _rar_record_listing_diagnostics(diagnostics, reader, members):
    if diagnostics is None:
        return
    safe_members = []
    files = []
    directories = 0
    ext_counts = {}
    pkg_entries = []
    pkg_like_nonexact = []
    nested_archives = []
    for member in members:
        name = _rar_member_name_for_log(member.get("name", ""))
        if not name:
            continue
        is_dir = bool(member.get("directory")) or name.endswith("/")
        size = member.get("size")
        try: size = max(0, int(size)) if size is not None else None
        except (TypeError, ValueError): size = None
        record = {"name": name, "type": "directory" if is_dir else "file"}
        if size is not None and not is_dir: record["bytes"] = size
        if member.get("encrypted") is not None and not is_dir: record["encrypted"] = bool(member.get("encrypted"))
        if len(safe_members) < 200: safe_members.append(record)
        if is_dir:
            directories += 1
            continue
        files.append((name, size))
        base = name.rstrip("/").rsplit("/", 1)[-1]
        ext = Path(base).suffix.lower() or "(no extension)"
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
        lowered = base.casefold()
        if lowered.endswith(".pkg"):
            pkg_entries.append(name)
        elif ".pkg" in lowered:
            pkg_like_nonexact.append(name)
        if ext in (".rar", ".zip", ".7z"):
            nested_archives.append(name)
    extension_summary = sorted(ext_counts.items(), key=lambda pair: (-pair[1], pair[0]))[:30]
    diagnostics.update({
        "reader": reader,
        "archiveReadable": True,
        "memberCount": len(files) + directories,
        "fileCount": len(files),
        "directoryCount": directories,
        "pkgEntriesFound": len(pkg_entries),
        "pkgEntries": pkg_entries[:50],
        "pkgEntriesTruncated": len(pkg_entries) > 50,
        "packageLikeNamesNotEndingInPkg": pkg_like_nonexact[:50],
        "nestedArchives": nested_archives[:50],
        "extensions": {key: count for key, count in extension_summary},
        "members": safe_members,
        "membersTruncated": len(files) + directories > len(safe_members),
        "integrityChecked": False,
        "note": "This is a filename/metadata listing only; it does not validate file contents, package authenticity, or a publisher checksum."
    })


def _rar_7zip_slt_records(output):
    """Yield 7-Zip technical-list records, separated by blank lines or dash rules."""
    fields = {}
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or re.fullmatch(r"-{2,}", stripped):
            if fields:
                yield fields
                fields = {}
            continue
        if " = " in line:
            key, value = line.split(" = ", 1)
            fields[key.strip()] = value.strip()
    if fields:
        yield fields


def _rar_pkg_list_7zip(archive, password, diagnostics=None):
    if diagnostics is not None:
        diagnostics.update({"reader": "7-Zip", "archiveReadable": False, "passwordProvided": bool(password)})
        attempts = diagnostics.setdefault("readerAttempts", [])
        if "7-Zip" not in attempts: attempts.append("7-Zip")
    binary = _rar_7zip_binary()
    try:
        # Do not add a bare -p switch: some 7-Zip builds interpret it as an
        # empty password. Without -p, encrypted-archive prompts read from stdin.
        result = subprocess.run([binary, "l", "-slt", str(archive)],
                                input=(password + "\n").encode("utf-8"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=300, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Listing the encrypted RAR with 7-Zip took too long.") from exc
    output = result.stdout.decode("utf-8", "replace")
    detail = (result.stderr.decode("utf-8", "replace") + "\n" + output[-1200:]).strip()
    if result.returncode:
        if diagnostics is not None:
            diagnostics.update({"reader": "7-Zip", "archiveReadable": False, "memberCount": 0, "scanStage": "list members"})
        low = detail.lower()
        if any(word in low for word in ("wrong password", "password is incorrect", "encrypted archive", "enter password")):
            raise RuntimeError("7-Zip could not unlock this RAR. Check the password and try again.")
        raise RuntimeError("7-Zip could not list this RAR. It may be damaged, unsupported, or have an incorrect password." + (" " + detail[-900:] if detail else ""))
    candidates = []
    seen = set()
    members = []
    # In real 7-Zip `-slt` output, entries are separated by blank lines; the
    # archive header uses a short `--` rule. Parse both formats explicitly so
    # neighboring file entries are not merged into the final directory record.
    for fields in _rar_7zip_slt_records(output):
        name = fields.get("Path", "").replace("\\", "/")
        if not name or (fields.get("Type") and "Attributes" not in fields):
            continue
        is_dir = fields.get("Attributes", "").startswith("D") or name.endswith("/")
        try: size = int(fields["Size"]) if fields.get("Size", "").isdigit() else None
        except (TypeError, ValueError): size = None
        encrypted_value = fields.get("Encrypted", "").strip().lower()
        encrypted = encrypted_value in ("+", "1", "true", "yes") if encrypted_value else None
        members.append({"name": name, "directory": is_dir, "size": size, "encrypted": encrypted})
        if is_dir or not name.lower().endswith(".pkg"):
            continue
        base = name.rsplit("/", 1)[-1]
        if not base or base in (".", "..") or any(ord(ch) < 32 for ch in base):
            continue
        key = name
        if key in seen:
            continue
        seen.add(key)
        candidates.append({"entry": name, "name": base})
        if len(candidates) > 128:
            raise ValueError("This archive contains more than 128 .pkg files. Reduce it to one archive with fewer package entries.")
    _rar_record_listing_diagnostics(diagnostics, "7-Zip", members)
    return candidates


def rar_pkg_list_entries(path, password="", diagnostics=None):
    """List direct PKG members and optionally fill a local-only diagnostic report."""
    archive = Path(path).resolve(strict=True)
    password = _validate_rar_password(password)
    if diagnostics is not None:
        diagnostics.update({"scanStage": "list members", "reader": "", "archiveReadable": False,
                            "passwordProvided": bool(password)})
    if password:
        return _rar_pkg_list_7zip(archive, password, diagnostics)
    if diagnostics is not None: diagnostics.setdefault("readerAttempts", []).append("bsdtar")
    try:
        bsdtar = _rar_bsdtar()
    except RuntimeError as exc:
        if diagnostics is not None:
            diagnostics["readerAttempts"][-1] = "bsdtar unavailable"
            diagnostics["readerSetupError"] = _rar_safe_diagnostic_error(exc, archive)
            diagnostics["reader"] = "7-Zip fallback"
        return _rar_pkg_list_7zip(archive, "", diagnostics)
    command = [bsdtar, "-tf", str(archive)]
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Listing the RAR took too long; the archive was not extracted.") from exc
    if not result.returncode:
        names = result.stdout.decode("utf-8", "replace").splitlines()
        _rar_record_listing_diagnostics(diagnostics, "bsdtar", [
            {"name": raw.strip().replace("\\", "/"), "directory": raw.strip().replace("\\", "/").endswith("/"), "size": None}
            for raw in names if raw.strip()
        ])
    else:
        detail = result.stderr.decode("utf-8", "replace")[-1200:].strip()
        # Try a locally installed 7-Zip as a fallback for formats libarchive
        # cannot list. If it is password-protected, its prompt is answered with
        # an empty line, then a specific password-required message is surfaced.
        try:
            if diagnostics is not None: diagnostics["reader"] = "bsdtar then 7-Zip fallback"
            candidates = _rar_pkg_list_7zip(archive, "", diagnostics)
        except Exception as fallback_error:
            low = (detail + " " + str(fallback_error)).lower()
            if "encrypt" in low or "password" in low:
                raise RuntimeError("This RAR is encrypted. macOS bsdtar cannot decrypt it. Enter its password above; password support uses the 7-Zip CLI. Install it if needed (Homebrew: brew install sevenzip).") from fallback_error
            raise RuntimeError("Could not read this RAR with macOS bsdtar or 7-Zip. It may be damaged, split into volumes, or use an unsupported RAR variant." + (" " + detail if detail else "") + " " + (str(fallback_error) if str(fallback_error) else "")) from fallback_error
        return candidates
    candidates = []
    seen = set()
    for raw in names:
        name = raw.strip().replace("\\", "/")
        if not name or name.endswith("/") or not name.lower().endswith(".pkg"):
            continue
        base = name.rsplit("/", 1)[-1]
        if not base or base in (".", "..") or any(ord(ch) < 32 for ch in base):
            continue
        key = name
        if key in seen:
            continue
        seen.add(key)
        candidates.append({"entry": name, "name": base})
        if len(candidates) > 128:
            raise ValueError("This archive contains more than 128 .pkg files. Reduce it to one archive with fewer package entries.")
    # bsdtar lists names but not reliable member byte sizes. If 7-Zip is installed,
    # use its structured listing as the richer source of PKG candidates and sizes;
    # keep the successful bsdtar result when 7-Zip is unavailable or cannot read it.
    seven_zip_metadata = {}
    try:
        _rar_7zip_binary()
        seven_zip_candidates = _rar_pkg_list_7zip(archive, "", seven_zip_metadata)
    except Exception as metadata_error:
        seven_zip_candidates = None
        if diagnostics is not None:
            attempts = diagnostics.setdefault("readerAttempts", [])
            attempts.append("7-Zip metadata listing failed")
            diagnostics["metadataReaderError"] = _rar_safe_diagnostic_error(metadata_error, archive)
    if seven_zip_candidates is not None:
        candidates = seven_zip_candidates
        if diagnostics is not None:
            previous_attempts = list(diagnostics.get("readerAttempts", []))
            diagnostics.update(seven_zip_metadata)
            diagnostics["readerAttempts"] = previous_attempts + ["7-Zip metadata listing"]
    return candidates

def _bsdtar_escape_member_pattern(entry_name):
    """Escape bsdtar's glob metacharacters so a listed name matches literally."""
    escaped = []
    for char in str(entry_name):
        if char in "\\[]*?":
            escaped.append("\\")
        escaped.append(char)
    return "".join(escaped)


def _rar_extract_with_7zip(archive, entry_name, output_path, password, progress_callback=None):
    binary = _rar_7zip_binary()
    stderr_file = tempfile.TemporaryFile()
    total = 0
    process = None
    try:
        process = subprocess.Popen(
            [binary, "e", "-so", "-spd", str(archive), str(entry_name)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr_file,
        )
        try:
            process.stdin.write((password + "\n").encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        with output_path.open("wb") as output:
            while True:
                block = process.stdout.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > RAR_PKG_MAX_BYTES:
                    process.kill(); process.wait()
                    raise ValueError("The extracted package exceeds the 100 GiB safety limit.")
                output.write(block)
                if progress_callback:
                    progress_callback(total)
        try:
            return_code = process.wait(timeout=600)
        except subprocess.TimeoutExpired as exc:
            process.kill(); process.wait()
            raise RuntimeError("Extracting the selected PKG with 7-Zip took too long; the temporary output was discarded.") from exc
        if return_code:
            stderr_file.seek(0)
            detail = stderr_file.read()[-1200:].decode("utf-8", "replace").strip()
            low = detail.lower()
            if any(word in low for word in ("wrong password", "password is incorrect", "encrypted", "enter password")):
                raise RuntimeError("7-Zip could not unlock this RAR. Check the password and try again.")
            raise RuntimeError("7-Zip could not extract the selected PKG." + (" " + detail if detail else ""))
        if total <= 0:
            raise ValueError("The selected .pkg entry was empty.")
        return total
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        stderr_file.close()


def rar_extract_pkg(archive_path, entry_name, password="", progress_callback=None):
    """Extract one listed PKG member without unpacking arbitrary archive paths."""
    archive = Path(archive_path).resolve(strict=True)
    password = _validate_rar_password(password)
    if not str(entry_name).lower().endswith(".pkg") or "\x00" in str(entry_name):
        raise ValueError("Select a listed .pkg entry from the chosen RAR.")
    temp_dir = Path(tempfile.mkdtemp(prefix="nebula-rar-pkg-"))
    safe_name = Path(str(entry_name).replace("\\", "/")).name
    safe_name = clean_name(safe_name)
    output_path = temp_dir / safe_name
    try:
        if password:
            total = _rar_extract_with_7zip(archive, entry_name, output_path, password, progress_callback)
            return temp_dir, output_path, total
        try:
            bsdtar = _rar_bsdtar()
        except RuntimeError:
            total = _rar_extract_with_7zip(archive, entry_name, output_path, "", progress_callback)
            return temp_dir, output_path, total
        stderr_file = tempfile.TemporaryFile()
        total = 0
        try:
            process = subprocess.Popen(
                [bsdtar, "-xOf", str(archive), "--", _bsdtar_escape_member_pattern(entry_name)],
                stdout=subprocess.PIPE, stderr=stderr_file,
            )
            with output_path.open("wb") as output:
                while True:
                    block = process.stdout.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > RAR_PKG_MAX_BYTES:
                        process.kill(); process.wait()
                        raise ValueError("The extracted package exceeds the 100 GiB safety limit.")
                    output.write(block)
                    if progress_callback:
                        progress_callback(total)
            try:
                return_code = process.wait(timeout=600)
            except subprocess.TimeoutExpired as exc:
                process.kill(); process.wait()
                raise RuntimeError("Extracting the selected PKG took too long; the temporary output was discarded.") from exc
            if not return_code and total > 0:
                return temp_dir, output_path, total
            stderr_file.seek(0)
            detail = stderr_file.read()[-1200:].decode("utf-8", "replace").strip()
            try:
                # 7-Zip handles encrypted RAR members and some variants which
                # libarchive can list but cannot decompress.
                total = _rar_extract_with_7zip(archive, entry_name, output_path, "", progress_callback)
                return temp_dir, output_path, total
            except Exception as fallback_error:
                low = (detail + " " + str(fallback_error)).lower()
                if "encrypt" in low or "password" in low or "wrong password" in low:
                    raise RuntimeError("This RAR member is encrypted. Enter the archive password above; macOS bsdtar cannot decrypt it, so the 7-Zip command-line extractor is required (Homebrew: brew install sevenzip).") from fallback_error
                raise RuntimeError("Could not extract the selected PKG from the RAR." + (" " + detail if detail else "") + (" " + str(fallback_error) if str(fallback_error) else "")) from fallback_error
        finally:
            stderr_file.close()
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_rar_pkg_sessions():
    now = time.time()
    with LOCK:
        expired_sessions = [key for key, value in RAR_PKG_SESSIONS.items() if value.get("expires", 0) <= now]
        expired_archives = [key for key, value in RAR_PKG_ARCHIVES.items() if value.get("expires", 0) <= now]
        active_tickets = {value.get("ticket") for value in RAR_PKG_UPLOADS.values()
                          if value.get("state") in ("connecting", "uploading")}
        expired_files = [key for key, value in RAR_PKG_FILES.items()
                         if value.get("expires", 0) <= now and key not in active_tickets]
        expired_uploads = [key for key, value in RAR_PKG_UPLOADS.items()
                           if value.get("state") in ("done", "error") and value.get("finished", 0) + RAR_PKG_SESSION_TTL_SECONDS <= now]
        sessions = [RAR_PKG_SESSIONS.pop(key) for key in expired_sessions]
        archives = [RAR_PKG_ARCHIVES.pop(key) for key in expired_archives]
        for key in expired_uploads:
            RAR_PKG_UPLOADS.pop(key, None)
        files = [RAR_PKG_FILES.pop(key) for key in expired_files]
    for item in sessions + archives + files:
        directory = item.get("tempDir")
        if directory:
            shutil.rmtree(directory, ignore_errors=True)


def rar_pkg_upload_worker(upload_id, local_path, config, destination_segments):
    try:
        ftp = ftp_login(config)
        try:
            ftp_cwd(ftp, config, destination_segments[:-1])
            filename = clean_name(destination_segments[-1])
            try:
                existing = ftp.nlst()
                if any(str(item).rstrip("/").rsplit("/", 1)[-1].casefold() == filename.casefold() for item in existing):
                    raise ValueError("A same-named remote item already exists. Choose another name or remove it yourself before retrying; nothing was overwritten.")
            except ftplib.error_perm:
                # Some minimal console FTP servers do not support NLST; refuse to
                # risk an unintentional overwrite when existence cannot be checked.
                raise RuntimeError("The PS4 FTP server cannot list the destination to check for filename collisions; choose a different folder or use the PS4 FTP manager first.")
            sent = 0
            expected = Path(local_path).stat().st_size
            def report(block):
                nonlocal sent
                sent += len(block)
                with LOCK:
                    item = RAR_PKG_UPLOADS.get(upload_id)
                    if item:
                        item["sent"] = sent
                        item["state"] = "uploading"
            with Path(local_path).open("rb") as source:
                ftp.storbinary("STOR " + filename, source, blocksize=1024 * 1024, callback=report)
            with LOCK:
                item = RAR_PKG_UPLOADS.get(upload_id)
                if item:
                    item["sent"] = expected
                    item["state"] = "done"
                    item["finished"] = time.time()
        finally:
            try: ftp.quit()
            except Exception: pass
    except Exception as exc:
        with LOCK:
            item = RAR_PKG_UPLOADS.get(upload_id)
            if item:
                item["state"] = "error"
                item["error"] = str(exc) or exc.__class__.__name__
                item["finished"] = time.time()


def choose_remote_pkg_files():
    """Select one PKG or a complete multipart set without copying/staging it."""
    if not mac_local_folder_picker_available():
        raise RuntimeError("Original-path Remote PKG sending currently requires the macOS helper and osascript.")
    script = (
        'set selectedFiles to choose file with prompt "Choose one complete PKG, or select all numbered package pieces" with multiple selections allowed\n'
        'if class of selectedFiles is alias then set selectedFiles to {selectedFiles}\n'
        'set pathList to {}\n'
        'repeat with selectedFile in selectedFiles\n'
        '    set end of pathList to POSIX path of selectedFile\n'
        'end repeat\n'
        'set AppleScript\'s text item delimiters to linefeed\n'
        'return pathList as text'
    )
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        if "-128" in detail or "User canceled" in detail or "user canceled" in detail:
            return None
        raise RuntimeError(detail or "The macOS file picker failed.")
    raw_paths = result.stdout.strip()
    if not raw_paths:
        return None
    return _order_remote_pkg_files([Path(line) for line in raw_paths.splitlines() if line])


def choose_remote_pkg_file():
    """Backward-compatible single-file picker helper."""
    files = choose_remote_pkg_files()
    if files is None:
        return None
    if len(files) != 1:
        raise ValueError("Choose a single .pkg file.")
    return files[0]


def remote_pkg_lan_address(peer_host, peer_port):
    """Find the IPv4 interface the Mac will use to reach the PS4."""
    try:
        peer = socket.getaddrinfo(str(peer_host), int(peer_port), socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect((peer, int(peer_port)))
            local_ip = probe.getsockname()[0]
        finally:
            probe.close()
    except OSError as exc:
        raise ValueError("Could not find a Mac LAN address for the PS4. Check the PS4 IP and network.") from exc
    if local_ip.startswith("127.") or not local_ip:
        raise ValueError("No LAN IPv4 address was found for the PS4 connection.")
    return peer, local_ip


def _remote_pkg_http_handler():
    class RemotePkgFileHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "NebulaPkgHost/1.0"
        sys_version = ""

        def log_message(self, _format, *_args):
            return

        def do_HEAD(self):
            self._serve_pkg(send_body=False)

        def do_GET(self):
            self._serve_pkg(send_body=True)

        def _reply(self, status, message=""):
            body = message.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
            self.close_connection = True

        def _serve_pkg(self, send_body):
            session = getattr(self.server, "remote_pkg_session", None)
            url_path = urllib.parse.urlsplit(self.path).path
            file_entry = session.get("filesByUrlPath", {}).get(url_path) if session else None
            if not session or not file_entry:
                return self._reply(404, "Not found")
            now = time.time()
            with LOCK:
                if session.get("stopped") or now >= session.get("expires", 0):
                    return self._reply(410, "This temporary package URL has expired")
                session["expires"] = min(session["hardExpires"], now + REMOTE_PKG_SERVER_IDLE_TTL_SECONDS)
            path = Path(file_entry["path"])
            try:
                stat = path.stat()
                if not path.is_file() or stat.st_size != file_entry["size"] or stat.st_mtime_ns != file_entry["mtimeNs"]:
                    return self._reply(409, "The selected package piece changed after sharing began")
            except OSError:
                return self._reply(410, "The selected package piece is no longer available")
            size = stat.st_size
            start, end, status = 0, max(-1, size - 1), 200
            range_header = self.headers.get("Range", "").strip()
            if range_header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
                if not match or "," in range_header or size == 0:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.close_connection = True
                    return
                first, last = match.groups()
                if not first:
                    suffix = int(last or "0")
                    start = max(0, size - suffix) if suffix > 0 else size
                    end = size - 1
                else:
                    start = int(first)
                    end = min(int(last), size - 1) if last else size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.close_connection = True
                    return
                status = 206
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'attachment; filename="package-{file_entry["index"]}.pkg"')
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if not send_body or length == 0:
                return
            try:
                with path.open("rb") as source:
                    source.seek(start)
                    remaining = length
                    while remaining:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    return RemotePkgFileHandler


def start_remote_pkg_files_server(paths, local_ip):
    paths = _order_remote_pkg_files(paths)
    files = []
    session_id = secrets.token_urlsafe(24)
    token = secrets.token_urlsafe(32)
    for index, path in enumerate(paths):
        stat = path.stat()
        # Use a short ASCII-only serving alias rather than the user filename.
        # The legacy PS4 HTTP client is strict about spaces/brackets in URLs;
        # the PKG's internal metadata, not its URL basename, identifies it.
        url_path = "/pkg/" + token + "/" + str(index) + ".pkg"
        files.append({"path": str(path), "name": path.name, "index": index, "size": stat.st_size,
                      "mtimeNs": stat.st_mtime_ns, "urlPath": url_path})
    now = time.time()
    session = {"id": session_id, "files": files, "filesByUrlPath": {item["urlPath"]: item for item in files},
               "totalSize": sum(item["size"] for item in files),
               "expires": now + REMOTE_PKG_SERVER_IDLE_TTL_SECONDS,
               "hardExpires": now + 24 * 60 * 60, "stopped": False}
    server = http.server.ThreadingHTTPServer((local_ip, 0), _remote_pkg_http_handler())
    server.daemon_threads = True
    server.block_on_close = False
    server.remote_pkg_session = session
    session["server"] = server
    session["thread"] = threading.Thread(target=server.serve_forever, name="remote-pkg-file-server", daemon=True)
    with LOCK:
        REMOTE_PKG_SERVERS[session_id] = session
    session["thread"].start()
    port = server.server_address[1]
    base_url = f"http://{local_ip}:{port}"
    session["urls"] = [base_url + item["urlPath"] for item in files]
    session["fileNames"] = [item["name"] for item in files]
    session["fileSizes"] = [item["size"] for item in files]
    session["serverPort"] = port
    if len(files) == 1:
        session.update({"path": files[0]["path"], "name": files[0]["name"], "size": files[0]["size"],
                        "mtimeNs": files[0]["mtimeNs"], "urlPath": files[0]["urlPath"], "url": session["urls"][0]})
    return session


def start_remote_pkg_file_server(path, local_ip):
    return start_remote_pkg_files_server([path], local_ip)


def stop_remote_pkg_file_server(session_id):
    with LOCK:
        session = REMOTE_PKG_SERVERS.pop(str(session_id), None)
        if session:
            session["stopped"] = True
    if not session:
        return False
    server = session["server"]
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass
    thread = session.get("thread")
    if thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2)
    return True


def cleanup_expired_remote_pkg_servers():
    now = time.time()
    with LOCK:
        expired = [key for key, item in REMOTE_PKG_SERVERS.items() if item.get("expires", 0) <= now or item.get("hardExpires", 0) <= now]
    for key in expired:
        stop_remote_pkg_file_server(key)


def shutdown_remote_pkg_servers():
    with LOCK:
        ids = list(REMOTE_PKG_SERVERS)
    for ident in ids:
        stop_remote_pkg_file_server(ident)


def clean_local_output_segments(segments):
    clean_segments(segments)
    return [clean_name(segment) for segment in segments]


def get_local_output_session(session_id):
    now = time.time()
    with LOCK:
        session = LOCAL_OUTPUT_SESSIONS.get(str(session_id))
        if not session:
            raise ValueError("The chosen output folder session expired; choose the folder again.")
        if session.get("expires", 0) <= now:
            LOCAL_OUTPUT_SESSIONS.pop(str(session_id), None)
            raise ValueError("The chosen output folder session expired; choose the folder again.")
        session["expires"] = now + LOCAL_OUTPUT_SESSION_TTL
        return dict(session)


def local_output_target(session, segments, create_parents=False):
    segments = clean_local_output_segments(segments)
    root = Path(session["root"]).resolve(strict=True)
    current = root
    for index, segment in enumerate(segments[:-1]):
        current = current / segment
        if current.is_symlink():
            raise ValueError("Output paths cannot follow symbolic links.")
        if create_parents:
            current.mkdir(exist_ok=True)
        elif not current.exists():
            return current.joinpath(*segments[index + 1:])
        elif not current.is_dir():
            raise ValueError("An output path component is not a folder.")
        current = current.resolve(strict=True)
        try:
            current.relative_to(root)
        except ValueError as exc:
            raise ValueError("Output path escapes the selected folder.") from exc
    target = current / segments[-1]
    if target.is_symlink():
        raise ValueError("Output files cannot replace symbolic links.")
    try:
        target.parent.resolve(strict=True).relative_to(root)
    except ValueError as exc:
        raise ValueError("Output path escapes the selected folder.") from exc
    return target


def release_local_output_session(session_id):
    ident = str(session_id or "")
    with LOCK:
        LOCAL_OUTPUT_SESSIONS.pop(ident, None)
        items = [(file_id, item) for file_id, item in list(LOCAL_OUTPUT_FILES.items()) if item.get("sessionId") == ident]
        for file_id, _item in items:
            LOCAL_OUTPUT_FILES.pop(file_id, None)
    for _file_id, item in items:
        try: os.unlink(item["tmp"])
        except OSError: pass
    return len(items)


def cleanup_expired_drag_exports():
    now = time.time()
    expired = []
    with LOCK:
        for ident, item in list(DRAG_EXPORTS.items()):
            if item.get("expires", 0) <= now:
                expired.append(DRAG_EXPORTS.pop(ident))
    for item in expired:
        try: os.unlink(item["tmp"])
        except OSError: pass


def remove_drag_export(ident):
    with LOCK:
        item = DRAG_EXPORTS.pop(str(ident), None)
    if item:
        try: os.unlink(item["tmp"])
        except OSError: pass
    return item


def parse_ftp_available_bytes(reply):
    """Parse the numeric byte count from the optional FTP AVBL extension."""
    import re
    for line in str(reply or "").splitlines():
        match = re.match(r"^\s*213[ -]\s*(.*?)\s*$", line)
        if not match:
            continue
        payload = match.group(1)
        value = re.fullmatch(r"([0-9][0-9,]*)(?:\s*(?:bytes?|b))?(?:\s+(?:available|free))?", payload, re.I)
        if value:
            try:
                return int(value.group(1).replace(",", ""))
            except ValueError:
                pass
    return None


def ftp_available_bytes(ftp):
    """Query AVBL when supported; standard FTP has no universal disk-space API."""
    try:
        current = ftp.pwd()
    except Exception:
        current = ""
    commands = ["AVBL"]
    if current:
        commands.append("AVBL " + current)
    control = getattr(ftp, "sock", None)
    original_timeout = None
    try:
        if control is not None:
            original_timeout = control.gettimeout()
            control.settimeout(min(original_timeout, 5) if original_timeout else 5)
        for command in commands:
            try:
                result = parse_ftp_available_bytes(ftp.sendcmd(command))
            except (AttributeError, ftplib.error_perm):
                continue
            if result is not None:
                return result
        return None
    finally:
        if control is not None:
            try: control.settimeout(original_timeout)
            except OSError: pass


def ftp_cwd(ftp, cfg, segments):
    ftp.cwd(cfg["basePath"])
    for segment in segments:
        ftp.cwd(segment)
    return ftp.pwd()


def parse_ftp_list_line(line):
    """Return a normalized entry from common UNIX/DOS FTP LIST formats."""
    import re
    line = str(line or "").rstrip("\r\n")
    if not line:
        return None
    unix = re.match(r"^([bcdlps-][rwxStTs-]{9})\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\w{3}\s+\d+\s+[\d:]+\s+(.+)$", line)
    if unix:
        mode, size, name = unix.groups()
        if name in (".", ".."):
            return None
        return {"name": name, "type": "dir" if mode[0] == "d" else "link" if mode[0] == "l" else "file",
                "size": int(size), "modified": ""}
    dos = re.match(r"^(\d{2,4}[-/]\d{1,2}[-/]\d{1,4})\s+(\d{1,2}:\d{2}(?:AM|PM)?)\s+(<DIR>|\d+)\s+(.+)$", line, re.I)
    if dos:
        date, tm, size, name = dos.groups()
        if name in (".", ".."):
            return None
        return {"name": name, "type": "dir" if size.upper() == "<DIR>" else "file",
                "size": 0 if size.upper() == "<DIR>" else int(size), "modified": (date + " " + tm).strip()}
    return None


def ftp_list_entries(ftp):
    # Xbox dashboard servers commonly support LIST but not MLSD, so try the
    # traditional command first and prefer it when its output is recognizable.
    lines = []
    try:
        ftp.dir(lines.append)
    except (AttributeError, ftplib.Error, OSError, EOFError):
        lines = []
    entries = []
    for line in lines:
        entry = parse_ftp_list_line(line)
        if entry:
            entries.append(entry)
    if entries:
        return entries

    # Some newer servers expose structured MLSD facts; use them when LIST is
    # unsupported, empty, or emitted an unfamiliar format.
    try:
        for name, facts in ftp.mlsd():
            if name in (".", ".."):
                continue
            typ = facts.get("type", "file").lower()
            entries.append({"name": name, "type": "dir" if typ in ("dir", "cdir", "pdir") else "link" if typ == "slink" else "file",
                            "size": int(facts.get("size", 0) or 0), "modified": facts.get("modify", "")})
        if entries:
            return entries
    except (AttributeError, ftplib.Error, OSError, EOFError):
        pass

    # Last-resort listing for minimal servers: probe each name by cwd/size.
    try:
        names = ftp.nlst()
    except (ftplib.error_perm, OSError, EOFError) as exc:
        raise RuntimeError("This FTP server did not provide a readable directory listing: " + str(exc))
    current = ftp.pwd()
    seen = set()
    for raw_name in names:
        name = str(raw_name).rstrip("/").rsplit("/", 1)[-1]
        if not name or name in (".", "..") or name in seen:
            continue
        seen.add(name)
        typ, size = "file", 0
        try:
            ftp.cwd(name)
            ftp.cwd(current)
            typ = "dir"
        except (ftplib.error_perm, OSError):
            try:
                value = ftp.size(name)
                size = int(value or 0)
            except (ftplib.error_perm, OSError, ValueError):
                pass
        entries.append({"name": name, "type": typ, "size": size, "modified": ""})
    return entries


def ftp_remove_tree(ftp, name, depth=0):
    if depth > 64:
        raise ValueError("Folder nesting is too deep to delete safely.")
    parent = ftp.pwd()
    ftp.cwd(name)
    children = ftp_list_entries(ftp)
    for child in children:
        child_name = clean_name(child["name"])
        if child["type"] == "dir":
            ftp_remove_tree(ftp, child_name, depth + 1)
        elif child["type"] == "file":
            ftp.delete(child_name)
        else:
            raise ValueError("Folder contains a link or unrecognized item; it was not recursively deleted.")
    ftp.cwd(parent)
    ftp.rmd(name)


class Handler(http.server.BaseHTTPRequestHandler):
    # Reuse the loopback HTTP connection for successive upload chunks. Every
    # response includes Content-Length, so HTTP/1.1 keep-alive is safe here.
    protocol_version = "HTTP/1.1"
    server_version = "NebulaLocalBridge/1.0"

    def log_message(self, fmt, *args):
        # Avoid flooding Terminal with live progress polling and transfer chunks.
        if (self.path.startswith("/api/file/chunk?") or self.path.startswith("/api/file/status?")
                or self.path.startswith("/api/direct-ftp/pkg/chunk?") or self.path.startswith("/api/direct-ftp/pkg/status?")
                or self.path.startswith("/api/direct-ftp/file/chunk?") or self.path.startswith("/api/direct-ftp/file/status?")
                or self.path.startswith("/api/drag-export/chunk?") or self.path.startswith("/api/drag-export/file/")
                or self.path.startswith("/api/local-output/file/chunk?")
                or self.path.startswith("/api/rar-pkg/archive/chunk?")
                or self.path.startswith("/api/rar-pkg/upload/status?")
                or self.path.startswith("/api/rar-pkg/extract/status?")):
            return
        # Never log request bodies or FTP credentials.
        print("[bridge] " + (fmt % args))

    def _authorized(self):
        origin = self.headers.get("Origin", "")
        if origin and origin not in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
            send_json(self, 403, {"error": "Unexpected page origin."})
            return False
        if self.headers.get("X-Nebula-Token") != TOKEN:
            send_json(self, 403, {"error": "Local bridge token missing or invalid. Refresh the page."})
            return False
        return True

    def _body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size < 0 or size > 8 * 1024 * 1024:
            raise ValueError("Request chunk exceeds 8 MiB.")
        return self.rfile.read(size)

    def _serve_vendor_asset(self, encoded_path):
        """Serve only JS/WASM files bundled under vendor for local browser workers."""
        vendor_root = (ROOT / "vendor").resolve()
        try:
            requested = urllib.parse.unquote(encoded_path).lstrip("/")
            target = (ROOT / requested).resolve(strict=True)
            target.relative_to(vendor_root)
        except (OSError, ValueError):
            return send_json(self, 404, {"error": "Not found."})
        if not target.is_file() or target.suffix.lower() not in (".js", ".wasm"):
            return send_json(self, 404, {"error": "Not found."})
        data = target.read_bytes()
        content_type = "application/wasm" if target.suffix.lower() == ".wasm" else "text/javascript; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _stream_remote_file(self, segments, cfg, max_bytes):
        """Stream one console file as an attachment without changing its name or bytes."""
        parent, name = segments[:-1], clean_name(segments[-1])
        ftp = ftp_login(cfg)
        data_sock = None
        headers_sent = False
        try:
            ftp_cwd(ftp, cfg, parent)
            ftp.timeout = 12
            control = getattr(ftp, "sock", None)
            if control is not None:
                control.settimeout(12)
            entry = next((item for item in ftp_list_entries(ftp) if item["name"] == name), None)
            if not entry:
                raise ValueError("That remote item no longer exists; refresh the folder.")
            if entry["type"] != "file":
                raise ValueError("Only selected files can be imported; open folders and select the files inside.")
            if int(entry.get("size", 0) or 0) > max_bytes:
                raise ValueError("That file exceeds the requested import size limit.")

            # ftplib's transfercmd does not switch to binary mode by itself.
            # Console game saves are opaque bytes (often extensionless), so TYPE I
            # is required to prevent ASCII newline conversion/corruption.
            ftp.voidcmd("TYPE I")
            ftp.timeout = TRANSFER_IDLE_TIMEOUT
            if control is not None:
                control.settimeout(TRANSFER_IDLE_TIMEOUT)
            data_sock = ftp.transfercmd("RETR " + name)

            fallback_name = "".join(ch if ch.isascii() and 32 <= ord(ch) < 127 and ch not in ('"', '\\') else "_" for ch in name) or "download"
            encoded_name = urllib.parse.quote(name, safe="")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Content-Disposition", f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{encoded_name}")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            headers_sent = True

            downloaded = 0
            while True:
                block = data_sock.recv(1024 * 1024)
                if not block:
                    break
                downloaded += len(block)
                if downloaded > max_bytes:
                    raise ValueError("That file exceeds the requested import size limit.")
                self.wfile.write((format(len(block), "X") + "\r\n").encode("ascii"))
                self.wfile.write(block)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            data_sock.close()
            data_sock = None
            ftp.voidresp()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            if headers_sent:
                # The browser will reject a truncated chunked response.
                self.close_connection = True
                return
            raise
        finally:
            if data_sock is not None:
                try: data_sock.close()
                except Exception: pass
            try: ftp.quit()
            except Exception: pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/rar-pkg/file/"):
            ident = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
            with LOCK:
                item = RAR_PKG_FILES.get(ident)
                item = dict(item) if item else None
            if not item or item.get("expires", 0) <= time.time() or not Path(item.get("path", "")).is_file():
                return send_json(self, 404, {"error": "This extracted package download expired. Select the RAR and prepare the PKG again."})
            path = Path(item["path"])
            name = clean_name(item["name"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(path.stat().st_size))
            fallback_name = "".join(ch if ch.isascii() and 32 <= ord(ch) < 127 and ch not in ('\"', "\\") else "_" for ch in name) or "package.pkg"
            encoded_name = urllib.parse.quote(name, safe="")
            self.send_header("Content-Disposition", f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{encoded_name}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, self.wfile, length=1024 * 1024)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
            return
        if parsed.path.startswith("/api/fs/download-file/"):
            ident = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
            now = time.time()
            with LOCK:
                for ticket_id, ticket in list(DOWNLOAD_TICKETS.items()):
                    if ticket.get("expires", 0) <= now:
                        DOWNLOAD_TICKETS.pop(ticket_id, None)
                ticket = DOWNLOAD_TICKETS.pop(ident, None)
            if not ticket or ticket.get("expires", 0) <= now:
                return send_json(self, 404, {"error": "This console download link expired or was already used. Select the file and import it again."})
            try:
                return self._stream_remote_file(ticket["segments"], ticket["config"], ticket["maxBytes"])
            except Exception as exc:
                return send_json(self, 400, {"error": str(exc) or exc.__class__.__name__})
        if parsed.path.startswith("/api/drag-export/file/"): 
            cleanup_expired_drag_exports()
            ident = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
            with LOCK:
                item = DRAG_EXPORTS.get(ident)
                item = dict(item) if item and item.get("state") == "ready" else None
            if not item or not os.path.isfile(item["tmp"]):
                return send_json(self, 404, {"error": "This prepared drag-out file expired or no longer exists. Prepare it again."})
            name = item["name"]
            fallback_name = "".join(ch if ch.isascii() and 32 <= ord(ch) < 127 and ch not in ('"', '\\') else "_" for ch in name) or "download"
            encoded_name = urllib.parse.quote(name, safe="")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(item["size"]))
            self.send_header("Content-Disposition", f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{encoded_name}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with open(item["tmp"], "rb") as source:
                while True:
                    block = source.read(1024 * 1024)
                    if not block: break
                    self.wfile.write(block)
            return
        if parsed.path.startswith("/vendor/"):
            return self._serve_vendor_asset(parsed.path)
        if parsed.path == "/api/token":
            return send_json(self, 200, {"token": TOKEN, "localFolderPickerAvailable": mac_local_folder_picker_available()})
        if parsed.path == "/api/status":
            return send_json(self, 200, {"connected": CONFIG is not None})
        if parsed.path == "/api/rar-pkg/upload/status":
            if not self._authorized():
                return
            ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            with LOCK:
                item = RAR_PKG_UPLOADS.get(ident)
                if not item:
                    return send_json(self, 404, {"error": "No RAR package FTP upload status exists."})
                status = {key: item.get(key) for key in ("state", "sent", "expected", "name", "error")}
            return send_json(self, 200, status)
        if parsed.path == "/api/rar-pkg/extract/status":
            if not self._authorized():
                return
            ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            with LOCK:
                session = RAR_PKG_SESSIONS.get(ident)
                progress = dict(session.get("extractProgress", {})) if session else None
            if progress is None:
                return send_json(self, 404, {"error": "No active RAR extraction status exists."})
            return send_json(self, 200, progress)
        if parsed.path in ("/api/direct-ftp/pkg/status", "/api/direct-ftp/file/status"):
            if not self._authorized():
                return
            ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            with LOCK:
                item = DIRECT_FTP_PKG_STREAMS.get(ident)
                if not item:
                    label = "file" if parsed.path.endswith("/file/status") else "PKG"
                    return send_json(self, 404, {"error": "No direct " + label + " FTP transfer status exists."})
                status = {key: item.get(key) for key in ("state", "sent", "expected", "name", "error", "partialRemoved")}
            return send_json(self, 200, status)
        if parsed.path == "/api/file/status":
            if not self._authorized():
                return
            ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            with LOCK:
                item = ACTIVE.get(ident)
                if not item:
                    return send_json(self, 404, {"error": "No active transfer status."})
                status = {"state": item.get("state", "staging"),
                          "sent": item.get("sent", 0),
                          "expected": item.get("expected", 0),
                          "error": item.get("error", "")}
            return send_json(self, 200, status)
        if parsed.path == "/" or parsed.path == "/index.html":
            target = ROOT / "index.html"
            if not target.is_file():
                return send_json(self, 404, {"error": "index.html is missing beside ftp_helper.py."})
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(data)
        return send_json(self, 404, {"error": "Not found."})

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/api/drag-export/file/"):
            return self.send_error(405, "Method not allowed")
        cleanup_expired_drag_exports()
        ident = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
        with LOCK:
            item = DRAG_EXPORTS.get(ident)
            item = dict(item) if item and item.get("state") == "ready" else None
        if not item or not os.path.isfile(item["tmp"]):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        fallback_name = "".join(ch if ch.isascii() and 32 <= ord(ch) < 127 and ch not in ('"', '\\') else "_" for ch in item["name"]) or "download"
        encoded_name = urllib.parse.quote(item["name"], safe="")
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(item["size"]))
        self.send_header("Content-Disposition", "attachment; filename=" + chr(34) + fallback_name + chr(34) + "; filename*=UTF-8''" + encoded_name)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def do_POST(self):
        global CONFIG
        if not self._authorized():
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path == "/api/rar-pkg/archive/begin":
                data = json.loads(self._body().decode("utf-8"))
                raw_files = data.get("files")
                if raw_files is None:
                    raw_files = [{"name": data.get("name", ""), "size": data.get("size", -1)}]
                specs, expected_total = _validate_rar_volume_specs(raw_files)
                temp_dir = Path(tempfile.mkdtemp(prefix="nebula-rar-archive-"))
                parts = []
                for spec in specs:
                    part_path = temp_dir / spec["name"]
                    part_path.touch()
                    parts.append({"name": spec["name"], "path": str(part_path),
                                  "expected": spec["expected"], "written": 0,
                                  "volumeNumber": spec["volumeNumber"]})
                archive_path = Path(parts[0]["path"])
                ident = secrets.token_urlsafe(24)
                with LOCK:
                    RAR_PKG_ARCHIVES[ident] = {"path": str(archive_path), "tempDir": str(temp_dir),
                                               "name": parts[0]["name"], "parts": parts,
                                               "expected": expected_total, "written": 0,
                                               "expires": time.time() + RAR_PKG_SESSION_TTL_SECONDS}
                return send_json(self, 200, {"id": ident, "chunkBytes": 4 * 1024 * 1024,
                                             "partCount": len(parts), "totalBytes": expected_total})

            if parsed.path == "/api/rar-pkg/archive/chunk":
                query = urllib.parse.parse_qs(parsed.query)
                ident = query.get("id", [""])[0]
                try: part_index = int(query.get("part", ["0"])[0])
                except (TypeError, ValueError) as exc: raise ValueError("Invalid RAR volume index.") from exc
                body = self._body()
                with LOCK:
                    item = RAR_PKG_ARCHIVES.get(ident)
                    if not item or item.get("expires", 0) <= time.time():
                        raise ValueError("The RAR upload expired; choose the archive again.")
                    parts = item.get("parts", [])
                    if part_index < 0 or part_index >= len(parts):
                        raise ValueError("The requested RAR volume is not part of this upload.")
                    part = parts[part_index]
                    if part["written"] + len(body) > part["expected"]:
                        raise ValueError("Received more bytes for this RAR volume than expected.")
                    with open(part["path"], "ab") as output:
                        output.write(body)
                    part["written"] += len(body)
                    item["written"] += len(body)
                    item["expires"] = time.time() + RAR_PKG_SESSION_TTL_SECONDS
                    written, part_written = item["written"], part["written"]
                return send_json(self, 200, {"written": written, "partWritten": part_written})

            if parsed.path == "/api/rar-pkg/archive/finish":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = RAR_PKG_ARCHIVES.get(ident)
                    if not item or item.get("expires", 0) <= time.time():
                        raise ValueError("The RAR upload expired; choose the archive again.")
                    incomplete = next((part for part in item.get("parts", [])
                                       if part["written"] != part["expected"]), None)
                    if incomplete:
                        raise ValueError(f"RAR upload is incomplete for {incomplete['name']} ({incomplete['written']} of {incomplete['expected']} bytes).")
                    if item["written"] != item["expected"]:
                        raise ValueError(f"RAR upload is incomplete ({item['written']} of {item['expected']} bytes).")
                    item["expires"] = time.time() + RAR_PKG_SESSION_TTL_SECONDS
                    archive_path, archive_name, temp_dir = item["path"], item["name"], item["tempDir"]
                    archive_parts = [{"name": part["name"], "bytes": part["expected"]} for part in item.get("parts", [])]
                password = _validate_rar_password(data.get("password", ""))
                diagnostics = {"archiveName": _rar_member_name_for_log(Path(archive_name).name), "archiveBytes": item["expected"],
                               "scanStage": "list members", "archiveReadable": False,
                               "passwordProvided": bool(password)}
                if len(archive_parts) > 1:
                    diagnostics["archiveVolumeCount"] = len(archive_parts)
                    diagnostics["archiveParts"] = archive_parts
                try:
                    candidates = rar_pkg_list_entries(archive_path, password, diagnostics)
                    diagnostics.setdefault("reader", "archive listing tool")
                    diagnostics["archiveReadable"] = True
                    diagnostics["pkgEntriesFound"] = len(candidates)
                    if not candidates:
                        diagnostics["scanResult"] = "readable-no-direct-pkg"
                        diagnostics["error"] = "No direct .pkg entry was found in this RAR."
                        raise RarPkgScanError(diagnostics["error"], diagnostics)
                    diagnostics["scanResult"] = "pkg entries found"
                except Exception as exc:
                    if not isinstance(exc, RarPkgScanError):
                        diagnostics["scanResult"] = "scan failed"
                        safe_error = _rar_safe_diagnostic_error(exc, archive_path, password)
                        diagnostics["error"] = safe_error
                        exc = RarPkgScanError(safe_error, diagnostics)
                    if diagnostics.get("archiveReadable") and diagnostics.get("pkgEntriesFound", 0) == 0:
                        with LOCK: RAR_PKG_ARCHIVES.pop(ident, None)
                        shutil.rmtree(temp_dir, ignore_errors=True)
                    else:
                        with LOCK:
                            if ident in RAR_PKG_ARCHIVES:
                                RAR_PKG_ARCHIVES[ident]["expires"] = time.time() + RAR_PKG_SESSION_TTL_SECONDS
                    raise exc
                session_id = secrets.token_urlsafe(32)
                with LOCK:
                    RAR_PKG_ARCHIVES.pop(ident, None)
                    RAR_PKG_SESSIONS[session_id] = {"archive": archive_path, "archiveName": archive_name,
                                                    "tempDir": temp_dir, "candidates": candidates,
                                                    "diagnostics": dict(diagnostics),
                                                    "expires": time.time() + RAR_PKG_SESSION_TTL_SECONDS}
                return send_json(self, 200, {"ok": True, "sessionId": session_id,
                                             "archiveName": archive_name, "candidates": candidates,
                                             "diagnostics": diagnostics})

            if parsed.path == "/api/rar-pkg/archive/abort":
                data = json.loads(self._body().decode("utf-8") or "{}")
                ident = str(data.get("id", ""))
                with LOCK: item = RAR_PKG_ARCHIVES.pop(ident, None)
                if item: shutil.rmtree(item.get("tempDir", ""), ignore_errors=True)
                return send_json(self, 200, {"ok": True, "removed": bool(item)})

            if parsed.path == "/api/rar-pkg/select":
                json.loads(self._body().decode("utf-8") or "{}")
                archive = choose_rar_archive()
                if archive is None:
                    return send_json(self, 200, {"cancelled": True})
                diagnostics = {"archiveName": archive.name, "archiveBytes": archive.stat().st_size,
                               "scanStage": "list members", "archiveReadable": False, "passwordProvided": False}
                try:
                    candidates = rar_pkg_list_entries(archive, diagnostics=diagnostics)
                    diagnostics.setdefault("reader", "archive listing tool")
                    diagnostics["archiveReadable"] = True
                    diagnostics["pkgEntriesFound"] = len(candidates)
                    if not candidates:
                        diagnostics["scanResult"] = "readable-no-direct-pkg"
                        diagnostics["error"] = "No direct .pkg entry was found in this RAR."
                        raise RarPkgScanError(diagnostics["error"], diagnostics)
                    diagnostics["scanResult"] = "pkg entries found"
                except Exception as exc:
                    if not isinstance(exc, RarPkgScanError):
                        diagnostics["scanResult"] = "scan failed"
                        safe_error = _rar_safe_diagnostic_error(exc, archive, "")
                        diagnostics["error"] = safe_error
                        exc = RarPkgScanError(safe_error, diagnostics)
                    raise exc
                ident = secrets.token_urlsafe(32)
                with LOCK:
                    RAR_PKG_SESSIONS[ident] = {"archive": str(archive), "archiveName": archive.name,
                                               "candidates": candidates, "diagnostics": dict(diagnostics),
                                               "expires": time.time() + RAR_PKG_SESSION_TTL_SECONDS}
                return send_json(self, 200, {"cancelled": False, "sessionId": ident,
                                             "archiveName": archive.name, "candidates": candidates,
                                             "diagnostics": diagnostics})

            if parsed.path == "/api/rar-pkg/prepare":
                data = json.loads(self._body().decode("utf-8"))
                session_id = str(data.get("sessionId", ""))
                password = _validate_rar_password(data.get("password", ""))
                try: index = int(data.get("index", -1))
                except (TypeError, ValueError) as exc: raise ValueError("Choose a listed PKG entry.") from exc
                with LOCK:
                    session = RAR_PKG_SESSIONS.get(session_id)
                    if not session or session.get("expires", 0) <= time.time():
                        RAR_PKG_SESSIONS.pop(session_id, None)
                        raise ValueError("The RAR selection expired; choose the archive again.")
                    candidates = session["candidates"]
                    if index < 0 or index >= len(candidates): raise ValueError("Choose a listed PKG entry.")
                    archive_path = session["archive"]
                    candidate = dict(candidates[index])
                    diagnostics = dict(session.get("diagnostics", {}))
                    selected_entry_key = str(candidate["entry"]).replace(chr(92), "/").casefold()
                    expected_size = 0
                    for member in diagnostics.get("members", []):
                        if str(member.get("name", "")).replace(chr(92), "/").casefold() == selected_entry_key:
                            try: expected_size = max(0, int(member.get("bytes", 0)))
                            except (TypeError, ValueError): expected_size = 0
                            break
                    session["extractProgress"] = {"state": "extracting", "sent": 0, "expected": expected_size}
                def report_extract_progress(sent):
                    with LOCK:
                        active_session = RAR_PKG_SESSIONS.get(session_id)
                        progress = active_session.get("extractProgress") if active_session else None
                        if progress and progress.get("state") == "extracting":
                            progress["sent"] = max(0, int(sent))
                try:
                    temp_dir, output_path, size = rar_extract_pkg(archive_path, candidate["entry"], password,
                                                                   progress_callback=report_extract_progress)
                except Exception as exc:
                    with LOCK:
                        active_session = RAR_PKG_SESSIONS.get(session_id)
                        if active_session and active_session.get("extractProgress"):
                            active_session["extractProgress"]["state"] = "failed"
                    diagnostics.update({"scanStage": "extract selected PKG", "extractionResult": "failed",
                                        "selectedEntry": _rar_member_name_for_log(candidate["entry"]),
                                        "passwordProvided": bool(password)})
                    safe_error = _rar_safe_diagnostic_error(exc, archive_path, password)
                    diagnostics["extractionError"] = safe_error
                    raise RarPkgScanError(safe_error, diagnostics) from exc
                diagnostics.update({"scanStage": "extract selected PKG", "extractionResult": "success",
                                    "selectedEntry": _rar_member_name_for_log(candidate["entry"]),
                                    "extractedBytes": size, "passwordProvided": bool(password)})
                ident = secrets.token_urlsafe(24)
                with LOCK:
                    active_session = RAR_PKG_SESSIONS.get(session_id)
                    if active_session:
                        progress = active_session.setdefault("extractProgress", {})
                        progress.update({"state": "complete", "sent": size,
                                         "expected": int(progress.get("expected") or size)})
                    RAR_PKG_FILES[ident] = {"path": str(output_path), "tempDir": str(temp_dir),
                                            "name": candidate["name"], "size": size,
                                            "expires": time.time() + RAR_PKG_SESSION_TTL_SECONDS}
                return send_json(self, 200, {"ok": True, "ticket": ident, "name": candidate["name"],
                                             "size": size, "downloadUrl": "/api/rar-pkg/file/" + ident,
                                             "diagnostics": diagnostics})

            if parsed.path == "/api/rar-pkg/ftp-upload":
                data = json.loads(self._body().decode("utf-8"))
                ticket_id = str(data.get("ticket", ""))
                segments = clean_segments(data.get("segments", ["data", "pkg"]))
                with LOCK:
                    file_item = RAR_PKG_FILES.get(ticket_id)
                    config = dict(CONFIG) if CONFIG else None
                    if not file_item or file_item.get("expires", 0) <= time.time():
                        raise ValueError("The extracted PKG expired; prepare it again.")
                    if not config:
                        raise ValueError("Connect to PS4 FTP first.")
                    if any(item.get("state") in ("connecting", "uploading") for item in RAR_PKG_UPLOADS.values()):
                        raise ValueError("Another extracted PKG FTP upload is already running.")
                    if not Path(file_item["path"]).is_file():
                        raise ValueError("The extracted PKG is no longer available; prepare it again.")
                    upload_id = secrets.token_urlsafe(24)
                    RAR_PKG_UPLOADS[upload_id] = {"state": "connecting", "sent": 0, "ticket": ticket_id,
                                                   "expected": int(file_item["size"]),
                                                   "name": file_item["name"], "error": ""}
                thread = threading.Thread(target=rar_pkg_upload_worker,
                                          args=(upload_id, file_item["path"], config, segments + [clean_name(file_item["name"])]),
                                          name="rar-pkg-ftp-upload", daemon=True)
                thread.start()
                return send_json(self, 200, {"ok": True, "uploadId": upload_id,
                                             "name": file_item["name"], "size": file_item["size"]})

            if parsed.path == "/api/rar-pkg/session/cleanup":
                data = json.loads(self._body().decode("utf-8") or "{}")
                session_id = str(data.get("sessionId", ""))
                with LOCK: item = RAR_PKG_SESSIONS.pop(session_id, None)
                if item: shutil.rmtree(item.get("tempDir", ""), ignore_errors=True)
                return send_json(self, 200, {"ok": True, "removed": bool(item)})

            if parsed.path == "/api/rar-pkg/cleanup":
                data = json.loads(self._body().decode("utf-8") or "{}")
                ticket_id = str(data.get("ticket", ""))
                with LOCK:
                    item = RAR_PKG_FILES.pop(ticket_id, None)
                if item:
                    shutil.rmtree(item.get("tempDir", ""), ignore_errors=True)
                return send_json(self, 200, {"ok": True, "removed": bool(item)})

            if parsed.path == "/api/remote-pkg/install":
                data = json.loads(self._body().decode("utf-8") or "{}")
                ps4_host = str(data.get("host", "")).strip()
                if not ps4_host:
                    raise ValueError("Enter the PS4 IP address first.")
                try:
                    rpi_port = int(data.get("port", 12800))
                except (TypeError, ValueError) as exc:
                    raise ValueError("Enter a valid Remote Package Installer API port.") from exc
                if rpi_port < 1 or rpi_port > 65535:
                    raise ValueError("Remote Package Installer port must be between 1 and 65535.")
                pkg_paths = choose_remote_pkg_files()
                if pkg_paths is None:
                    return send_json(self, 200, {"cancelled": True})
                peer_ip, local_ip = remote_pkg_lan_address(ps4_host, rpi_port)
                session = start_remote_pkg_files_server(pkg_paths, local_ip)
                install_request = urllib.request.Request(
                    f"http://{peer_ip}:{rpi_port}/api/install",
                    data=json.dumps({"type": "direct", "packages": session["urls"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST")
                try:
                    with urllib.request.urlopen(install_request, timeout=20) as response:
                        body = response.read(1024 * 1024).decode("utf-8", "replace")
                        try:
                            rpi_result = json.loads(body) if body else {}
                        except json.JSONDecodeError:
                            rpi_result = {"message": body[:4000]}
                        if isinstance(rpi_result, dict) and str(rpi_result.get("status", "")).lower() in ("error", "failed"):
                            raise RuntimeError(str(rpi_result.get("message") or rpi_result.get("error") or "Remote Package Installer rejected the request."))
                except urllib.error.HTTPError as exc:
                    # Preserve the PS4 app's JSON error body; the HTTP status alone
                    # hides useful diagnostics such as an unreadable PKG SFO or a
                    # BGFT prerequisite failure.
                    try:
                        detail_body = exc.read(1024 * 1024).decode("utf-8", "replace")
                    except Exception:
                        detail_body = ""
                    detail = detail_body
                    try:
                        detail_json = json.loads(detail_body) if detail_body else {}
                        if isinstance(detail_json, dict):
                            detail = str(detail_json.get("error") or detail_json.get("message") or detail_body)
                    except json.JSONDecodeError:
                        pass
                    stop_remote_pkg_file_server(session["id"])
                    raise RuntimeError(f"PS4 Remote Package Installer returned HTTP {exc.code}: {detail[:1500] or exc.reason}") from exc
                except Exception:
                    stop_remote_pkg_file_server(session["id"])
                    raise
                return send_json(self, 200, {"ok": True, "sessionId": session["id"],
                                             "fileName": session["fileNames"][0] if len(session["files"]) == 1 else None,
                                             "fileNames": session["fileNames"], "fileCount": len(session["files"]),
                                             "fileSize": session["totalSize"], "localIp": local_ip,
                                             "serverPort": session["serverPort"],
                                             "rpiPort": rpi_port, "rpiResponse": rpi_result,
                                             "taskId": rpi_result.get("task_id") if isinstance(rpi_result, dict) else None})

            if parsed.path == "/api/remote-pkg/stop":
                data = json.loads(self._body().decode("utf-8") or "{}")
                stopped = stop_remote_pkg_file_server(data.get("sessionId", ""))
                return send_json(self, 200, {"ok": True, "stopped": stopped})

            if parsed.path == "/api/local-output/pick":
                json.loads(self._body().decode("utf-8") or "{}")
                root = choose_local_output_folder()
                if root is None:
                    return send_json(self, 200, {"cancelled": True})
                ident = secrets.token_urlsafe(32)
                with LOCK:
                    LOCAL_OUTPUT_SESSIONS[ident] = {"root": str(root), "name": root.name or str(root),
                                                    "expires": time.time() + LOCAL_OUTPUT_SESSION_TTL}
                return send_json(self, 200, {"cancelled": False, "sessionId": ident,
                                             "name": root.name or str(root)})

            if parsed.path == "/api/local-output/check":
                data = json.loads(self._body().decode("utf-8"))
                session = get_local_output_session(data.get("sessionId", ""))
                paths = data.get("paths")
                if not isinstance(paths, list) or len(paths) > 4096:
                    raise ValueError("Invalid output path check.")
                found = []
                for segments in paths:
                    target = local_output_target(session, segments, create_parents=False)
                    found.append(target.exists())
                return send_json(self, 200, {"exists": found})

            if parsed.path == "/api/local-output/remove":
                data = json.loads(self._body().decode("utf-8"))
                session = get_local_output_session(data.get("sessionId", ""))
                segments = clean_local_output_segments(data.get("segments"))
                target = local_output_target(session, segments, create_parents=False)
                if target.is_symlink():
                    raise ValueError("Output paths cannot remove symbolic links.")
                if target.is_dir():
                    if data.get("recursive", False) is True:
                        shutil.rmtree(target)
                    else:
                        target.rmdir()
                    removed = True
                elif target.is_file():
                    target.unlink()
                    removed = True
                else:
                    removed = False
                return send_json(self, 200, {"ok": True, "removed": removed})

            if parsed.path == "/api/local-output/release":
                data = json.loads(self._body().decode("utf-8"))
                removed_files = release_local_output_session(data.get("sessionId", ""))
                return send_json(self, 200, {"ok": True, "abortedFiles": removed_files})

            if parsed.path == "/api/local-output/file/begin":
                data = json.loads(self._body().decode("utf-8"))
                session_id = str(data.get("sessionId", ""))
                session = get_local_output_session(session_id)
                segments = clean_local_output_segments(data.get("segments"))
                expected = int(data.get("size", -1))
                if expected < 0 or expected > LOCAL_OUTPUT_MAX_FILE:
                    raise ValueError("Invalid local output file size.")
                target = local_output_target(session, segments, create_parents=True)
                if target.exists() and target.is_dir():
                    raise ValueError("An output file path is already a folder.")
                with LOCK:
                    if len(LOCAL_OUTPUT_FILES) >= 16:
                        raise ValueError("Too many local output files are active; finish or cancel the current conversion first.")
                fd, tmp = tempfile.mkstemp(prefix="nebula-local-output-", suffix=".part", dir=str(target.parent))
                os.close(fd)
                ident = secrets.token_urlsafe(32)
                with LOCK:
                    LOCAL_OUTPUT_FILES[ident] = {"tmp": tmp, "target": str(target), "root": session["root"],
                                                 "sessionId": session_id, "expected": expected, "written": 0}
                return send_json(self, 200, {"id": ident})

            if parsed.path == "/api/local-output/file/chunk":
                ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
                body = self._body()
                with LOCK:
                    item = LOCAL_OUTPUT_FILES.get(ident)
                    if not item:
                        raise ValueError("No active local output file exists.")
                    if item["written"] + len(body) > item["expected"]:
                        raise ValueError("Received more bytes than expected for this output file.")
                    with open(item["tmp"], "ab") as output:
                        output.write(body)
                    item["written"] += len(body)
                    written = item["written"]
                return send_json(self, 200, {"written": written})

            if parsed.path == "/api/local-output/file/finish":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = LOCAL_OUTPUT_FILES.get(ident)
                    if not item:
                        raise ValueError("No active local output file exists.")
                    if item["written"] != item["expected"]:
                        raise ValueError("The local output file is incomplete.")
                    session = LOCAL_OUTPUT_SESSIONS.get(item["sessionId"])
                    if not session or session.get("expires", 0) <= time.time():
                        raise ValueError("The chosen output folder session expired; choose the folder again.")
                    root = Path(item["root"]).resolve(strict=True)
                    target = Path(item["target"])
                    if target.is_symlink():
                        raise ValueError("Output files cannot replace symbolic links.")
                    target.parent.resolve(strict=True).relative_to(root)
                    os.replace(item["tmp"], target)
                    LOCAL_OUTPUT_FILES.pop(ident, None)
                return send_json(self, 200, {"ok": True, "bytes": item["written"]})

            if parsed.path == "/api/local-output/file/abort":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = LOCAL_OUTPUT_FILES.pop(ident, None)
                if item:
                    try: os.unlink(item["tmp"])
                    except OSError: pass
                return send_json(self, 200, {"ok": True})

            if parsed.path == "/api/drag-export/begin":
                cleanup_expired_drag_exports()
                data = json.loads(self._body().decode("utf-8"))
                name = clean_name(data.get("name"))
                size = int(data.get("size", -1))
                if size < 0 or size > DRAG_EXPORT_MAX_BYTES:
                    raise ValueError("Drag-out exports are limited to 64 MiB per file.")
                with LOCK:
                    active_bytes = sum(int(item.get("size", 0)) for item in DRAG_EXPORTS.values())
                    if len(DRAG_EXPORTS) >= 8 or active_bytes + size > 2 * DRAG_EXPORT_MAX_BYTES:
                        raise ValueError("Too many prepared drag-out files are pending. Drag or clear the current selection, then retry.")
                fd, tmp = tempfile.mkstemp(prefix="nebula-drag-export-", suffix=".part")
                os.close(fd)
                ident = secrets.token_urlsafe(32)
                with LOCK:
                    DRAG_EXPORTS[ident] = {"tmp": tmp, "name": name, "size": size, "written": 0,
                                           "state": "staging", "expires": time.time() + DRAG_EXPORT_TTL_SECONDS}
                return send_json(self, 200, {"id": ident})

            if parsed.path == "/api/drag-export/chunk":
                ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
                body = self._body()
                with LOCK:
                    item = DRAG_EXPORTS.get(ident)
                    if not item or item.get("state") != "staging":
                        raise ValueError("No active drag-out export is being staged.")
                    if item["written"] + len(body) > item["size"]:
                        raise ValueError("Received more bytes than expected for this drag-out file.")
                    with open(item["tmp"], "ab") as output:
                        output.write(body)
                    item["written"] += len(body)
                    written = item["written"]
                return send_json(self, 200, {"written": written})

            if parsed.path == "/api/drag-export/finish":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = DRAG_EXPORTS.get(ident)
                    if not item:
                        raise ValueError("No active drag-out export exists.")
                    if item.get("state") == "ready":
                        return send_json(self, 200, {"ok": True, "url": "/api/drag-export/file/" + ident,
                                                    "expiresIn": DRAG_EXPORT_TTL_SECONDS})
                    if item.get("state") != "staging" or item["written"] != item["size"]:
                        raise ValueError("The drag-out file is incomplete; prepare it again.")
                    item["state"] = "ready"
                    item["expires"] = time.time() + DRAG_EXPORT_TTL_SECONDS
                return send_json(self, 200, {"ok": True, "url": "/api/drag-export/file/" + ident,
                                            "expiresIn": DRAG_EXPORT_TTL_SECONDS})

            if parsed.path == "/api/drag-export/abort":
                data = json.loads(self._body().decode("utf-8"))
                remove_drag_export(data.get("id", ""))
                return send_json(self, 200, {"ok": True})

            if parsed.path == "/api/connect":
                data = json.loads(self._body().decode("utf-8"))
                host = str(data.get("host", "")).strip()
                port = int(data.get("port", 21))
                user = str(data.get("user", ""))
                password = str(data.get("password", ""))
                base = str(data.get("basePath", "Hdd1:/"))
                if not base.strip():
                    base = "Hdd1:/"
                if not host or len(host) > 253 or port < 1 or port > 65535 or not user:
                    raise ValueError("Enter a valid console IP/host, port, and username.")
                if any(c in value for value in (host, user, password, base) for c in ("\n", "\r", "\x00")):
                    raise ValueError("Invalid connection field.")
                platform = str(data.get("platform", "generic")).lower()
                if platform not in ("generic", "ps4", "xbox"):
                    raise ValueError("Invalid FTP manager platform.")
                trial = {"host": host, "port": port, "user": user, "password": password, "basePath": base,
                         "platform": platform}
                ftp = ftp_login(trial)
                try:
                    ftp.cwd(base)
                    pwd = ftp.pwd()
                finally:
                    try: ftp.quit()
                    except Exception: pass
                with LOCK:
                    CONFIG = trial
                return send_json(self, 200, {"ok": True, "cwd": pwd})

            if parsed.path == "/api/fs/list":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments", []), allow_empty=True)
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                ftp = ftp_login(cfg)
                try:
                    cwd = ftp_cwd(ftp, cfg, segments)
                    # Browsing should fail fast rather than leave the page stuck if
                    # a console FTP server's directory-list command stalls.
                    ftp.timeout = 12
                    control = getattr(ftp, "sock", None)
                    if control is not None:
                        control.settimeout(12)
                    entries = ftp_list_entries(ftp)
                    entries.sort(key=lambda item: (item["type"] != "dir", item["name"].casefold()))
                    return send_json(self, 200, {"ok": True, "cwd": cwd, "segments": segments, "entries": entries})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/fs/download-ticket":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"))
                with LOCK:
                    cfg = dict(CONFIG) if CONFIG else None
                    now = time.time()
                    for ticket_id, ticket in list(DOWNLOAD_TICKETS.items()):
                        if ticket.get("expires", 0) <= now:
                            DOWNLOAD_TICKETS.pop(ticket_id, None)
                    if not cfg:
                        raise ValueError("Connect to the FTP server first.")
                    ident = secrets.token_urlsafe(32)
                    DOWNLOAD_TICKETS[ident] = {
                        "segments": segments,
                        "config": cfg,
                        "maxBytes": FTP_FILE_MAX_BYTES,
                        "expires": now + DOWNLOAD_TICKET_TTL_SECONDS,
                    }
                return send_json(self, 200, {
                    "url": "/api/fs/download-file/" + ident,
                    "name": segments[-1],
                    "expiresIn": DOWNLOAD_TICKET_TTL_SECONDS,
                })

            if parsed.path == "/api/fs/download":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"))
                with LOCK:
                    cfg = dict(CONFIG) if CONFIG else None
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                max_bytes = FTP_FILE_MAX_BYTES
                requested_limit = data.get("maxBytes")
                if requested_limit is not None:
                    if isinstance(requested_limit, bool):
                        raise ValueError("Invalid download size limit.")
                    try:
                        requested_limit = int(requested_limit)
                    except (TypeError, ValueError):
                        raise ValueError("Invalid download size limit.")
                    if requested_limit < 1 or requested_limit > max_bytes:
                        raise ValueError("Download size limit must be between 1 byte and 100 GiB.")
                    max_bytes = requested_limit
                return self._stream_remote_file(segments, cfg, max_bytes)

            if parsed.path == "/api/fs/storage":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"), allow_empty=True)
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                ftp = ftp_login(cfg)
                try:
                    ftp_cwd(ftp, cfg, segments)
                    available_bytes = ftp_available_bytes(ftp)
                    return send_json(self, 200, {"ok": True, "availableBytes": available_bytes})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/fs/mkdir":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments", []), allow_empty=True)
                name = clean_name(data.get("name"))
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                ftp = ftp_login(cfg)
                try:
                    ftp_cwd(ftp, cfg, segments)
                    try:
                        ftp.mkd(name)
                        created = True
                    except ftplib.error_perm:
                        # Treat an existing directory as success, but never silently
                        # accept an existing file with the same name.
                        try:
                            ftp.cwd(name)
                            ftp.cwd("..")
                            created = False
                        except Exception:
                            raise
                    return send_json(self, 200, {"ok": True, "created": created, "name": name})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/fs/move":
                data = json.loads(self._body().decode("utf-8"))
                source = clean_segments(data.get("sourceSegments"))
                destination = clean_segments(data.get("destinationSegments"))
                if len(source) < 1 or len(destination) < 2:
                    raise ValueError("Choose one remote file and a destination folder.")
                source_parent, name = source[:-1], clean_name(source[-1])
                destination_parent = destination[:-1]
                if destination[-1] != name:
                    raise ValueError("Moving files keeps the original filename unchanged.")
                if len(destination_parent) <= len(source_parent) or destination_parent[:len(source_parent)] != source_parent:
                    raise ValueError("Drag a remote file into a subfolder of its current folder to move it.")
                target_subfolder = destination_parent[len(source_parent):]
                if not target_subfolder:
                    raise ValueError("Choose a destination subfolder.")
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                ftp = ftp_login(cfg)
                try:
                    ftp_cwd(ftp, cfg, source_parent)
                    source_entry = next((item for item in ftp_list_entries(ftp) if item["name"] == name), None)
                    if not source_entry or source_entry["type"] != "file":
                        raise ValueError("Only a listed remote file can be moved; refresh and try again.")
                    ftp_cwd(ftp, cfg, destination_parent)
                    target_listing = ftp_list_entries(ftp)
                    if any(item["name"].casefold() == name.casefold() for item in target_listing):
                        raise ValueError("A same-named item already exists in the destination folder. It was not overwritten.")
                    ftp_cwd(ftp, cfg, source_parent)
                    new_path = "/".join(target_subfolder + [name])
                    ftp.rename(name, new_path)
                    return send_json(self, 200, {"ok": True, "name": name, "destinationSegments": destination})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/fs/rename":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"))
                parent, old_name = segments[:-1], clean_name(segments[-1])
                new_name = clean_name(data.get("newName"))
                if new_name == old_name:
                    return send_json(self, 200, {"ok": True, "oldName": old_name, "newName": new_name, "renamed": False})
                if new_name.casefold() == old_name.casefold():
                    raise ValueError("Case-only renames are not supported; choose a different filename.")
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                ftp = ftp_login(cfg)
                try:
                    ftp_cwd(ftp, cfg, parent)
                    listing = ftp_list_entries(ftp)
                    source = next((item for item in listing if item["name"] == old_name), None)
                    if not source or source["type"] != "file":
                        raise ValueError("Only an existing remote file can be renamed; refresh and try again.")
                    if any(item["name"].casefold() == new_name.casefold() for item in listing):
                        raise ValueError("A same-named item already exists in this folder. It was not overwritten.")
                    ftp.rename(old_name, new_name)
                    return send_json(self, 200, {"ok": True, "oldName": old_name, "newName": new_name, "renamed": True})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/fs/delete":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"))
                recursive = data.get("recursive", False) is True
                cfg = CONFIG
                if not cfg:
                    raise ValueError("Connect to the FTP server first.")
                parent = segments[:-1]
                name = clean_name(segments[-1])
                ftp = ftp_login(cfg)
                try:
                    ftp_cwd(ftp, cfg, parent)
                    listing = ftp_list_entries(ftp)
                    entry = next((item for item in listing if item["name"] == name), None)
                    if not entry:
                        raise ValueError("That remote item no longer exists; refresh the folder.")
                    if entry["type"] == "dir":
                        if recursive:
                            ftp_remove_tree(ftp, name)
                        else:
                            ftp.rmd(name)
                    elif entry["type"] == "file":
                        ftp.delete(name)
                    else:
                        raise ValueError("Links or unrecognized remote items cannot be removed by this file manager.")
                    return send_json(self, 200, {"ok": True, "deleted": name, "type": entry["type"]})
                finally:
                    try: ftp.quit()
                    except Exception: pass

            if parsed.path == "/api/disconnect":

                with LOCK:
                    CONFIG = None
                return send_json(self, 200, {"ok": True})

            if parsed.path in ("/api/direct-ftp/pkg/begin", "/api/direct-ftp/file/begin"):
                is_generic_file = parsed.path == "/api/direct-ftp/file/begin"
                label = "file" if is_generic_file else "PKG"
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments", []), allow_empty=True)
                filename = clean_name(data.get("name", ""))
                if not is_generic_file and not filename.lower().endswith(".pkg"):
                    raise ValueError("Choose one existing .pkg file for direct FTP streaming.")
                try: expected = int(data.get("size", -1))
                except (TypeError, ValueError) as exc: raise ValueError("Invalid " + label + " size.") from exc
                if expected < (0 if is_generic_file else 1) or expected > FTP_FILE_MAX_BYTES:
                    raise ValueError("The " + label + " size is invalid or exceeds the 100 GiB transfer limit.")
                with LOCK:
                    cfg = dict(CONFIG) if CONFIG else None
                    if not cfg:
                        raise ValueError("Connect the PS4 FTP manager first.")
                    if cfg.get("platform") != "ps4":
                        raise ValueError("Direct FTP streaming is available only from the PS4 FTP manager.")
                    if any(value.get("state") in ("opening", "uploading", "finishing", "aborting")
                           for value in DIRECT_FTP_PKG_STREAMS.values()):
                        raise ValueError("Another direct FTP stream is already active.")
                ident = secrets.token_urlsafe(24)
                ftp = None
                data_sock = None
                try:
                    ftp = ftp_login(cfg)
                    ftp_cwd(ftp, cfg, segments)
                    try:
                        existing = ftp.nlst()
                        if any(str(value).rstrip("/").rsplit("/", 1)[-1].casefold() == filename.casefold() for value in existing):
                            raise ValueError("A same-named remote file already exists. Nothing was overwritten; choose another destination or remove it yourself first.")
                    except ftplib.error_perm as exc:
                        raise RuntimeError("The PS4 FTP server cannot list this folder to safely check for a name collision; nothing was uploaded.") from exc
                    destination = ftp.pwd()
                    data_sock = ftp.transfercmd("STOR " + filename)
                    data_sock.settimeout(TRANSFER_IDLE_TIMEOUT)
                    with LOCK:
                        DIRECT_FTP_PKG_STREAMS[ident] = {
                            "state": "uploading", "sent": 0, "expected": expected,
                            "name": filename, "error": "", "partialRemoved": None,
                            "segments": segments, "config": cfg, "ftp": ftp,
                            "dataSocket": data_sock, "writeLock": threading.Lock(),
                            "lastActivity": time.time(), "started": time.time(),
                        }
                except Exception:
                    if data_sock is not None:
                        try: data_sock.close()
                        except Exception: pass
                    if ftp is not None:
                        try: ftp.close()
                        except Exception: pass
                    raise
                return send_json(self, 200, {"ok": True, "id": ident, "name": filename, "size": expected,
                                             "destination": destination})

            if parsed.path in ("/api/direct-ftp/pkg/chunk", "/api/direct-ftp/file/chunk"):
                is_generic_file = parsed.path == "/api/direct-ftp/file/chunk"
                label = "file" if is_generic_file else "PKG"
                ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
                body = self._body()
                if len(body) > DIRECT_FTP_PKG_MAX_CHUNK_BYTES:
                    raise ValueError("Direct FTP chunks must be 8 MiB or smaller.")
                with LOCK:
                    item = DIRECT_FTP_PKG_STREAMS.get(ident)
                    if not item or item.get("state") != "uploading":
                        raise ValueError("No active direct FTP stream.")
                try:
                    with item["writeLock"]:
                        with LOCK:
                            if item.get("state") != "uploading":
                                raise ValueError("The direct FTP stream is no longer active.")
                            if item["sent"] + len(body) > item["expected"]:
                                raise ValueError("Received more " + label + " bytes than expected.")
                        item["dataSocket"].sendall(body)
                        with LOCK:
                            item["sent"] += len(body)
                            item["lastActivity"] = time.time()
                            written = item["sent"]
                except Exception as exc:
                    _direct_pkg_stream_abort(ident, "Direct FTP streaming failed: " + (str(exc) or exc.__class__.__name__))
                    raise RuntimeError("Direct FTP streaming failed: " + (str(exc) or exc.__class__.__name__)) from exc
                return send_json(self, 200, {"ok": True, "written": written})

            if parsed.path in ("/api/direct-ftp/pkg/finish", "/api/direct-ftp/file/finish"):
                is_generic_file = parsed.path == "/api/direct-ftp/file/finish"
                label = "file" if is_generic_file else "PKG"
                data = json.loads(self._body().decode("utf-8") or "{}")
                ident = str(data.get("id", ""))
                with LOCK:
                    item = DIRECT_FTP_PKG_STREAMS.get(ident)
                    if not item or item.get("state") != "uploading":
                        raise ValueError("No active direct FTP stream.")
                    if item["sent"] != item["expected"]:
                        raise ValueError(f"Only {item['sent']} of {item['expected']} {label} bytes reached the FTP stream.")
                    item["state"] = "finishing"
                    item["lastActivity"] = time.time()
                try:
                    item["dataSocket"].close()
                    item["ftp"].voidresp()
                    try: item["ftp"].quit()
                    except Exception: pass
                    with LOCK:
                        item["state"] = "done"
                        item["finished"] = time.time()
                        item["lastActivity"] = item["finished"]
                        item["dataSocket"] = None
                        item["ftp"] = None
                    return send_json(self, 200, {"ok": True, "bytes": item["sent"], "name": item["name"]})
                except Exception as exc:
                    _direct_pkg_stream_abort(ident, "FTP did not confirm the completed " + label + " transfer: " + (str(exc) or exc.__class__.__name__))
                    raise RuntimeError("FTP did not confirm the completed " + label + " transfer: " + (str(exc) or exc.__class__.__name__)) from exc

            if parsed.path in ("/api/direct-ftp/pkg/abort", "/api/direct-ftp/file/abort"):
                is_generic_file = parsed.path == "/api/direct-ftp/file/abort"
                data = json.loads(self._body().decode("utf-8") or "{}")
                ident = str(data.get("id", ""))
                label = "file" if is_generic_file else "PKG"
                item = _direct_pkg_stream_abort(ident, "Direct " + label + " FTP transfer canceled. Any partial remote file was removed if supported.")
                return send_json(self, 200, {"ok": True, "aborted": bool(item),
                                             "partialRemoved": bool(item and item.get("partialRemoved"))})

            if parsed.path == "/api/file/begin":
                data = json.loads(self._body().decode("utf-8"))
                segments = clean_segments(data.get("segments"))
                expected = int(data.get("size", -1))
                if expected < 0 or expected > FTP_FILE_MAX_BYTES:
                    raise ValueError("Invalid expected file size.")
                if not CONFIG:
                    raise ValueError("Connect to the FTP server first.")
                ident = secrets.token_urlsafe(18)
                fd, tmp = tempfile.mkstemp(prefix="nebula-ftp-", suffix=".part")
                os.close(fd)
                with LOCK:
                    ACTIVE[ident] = {"segments": segments, "expected": expected, "written": 0,
                                     "sent": 0, "state": "staging", "error": "", "tmp": tmp}
                return send_json(self, 200, {"id": ident})

            if parsed.path == "/api/file/chunk":
                ident = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
                with LOCK:
                    item = ACTIVE.get(ident)
                if not item or item.get("state") != "staging":
                    raise ValueError("No active staging upload.")
                body = self._body()
                with LOCK:
                    if item["written"] + len(body) > item["expected"]:
                        raise ValueError("Received more bytes than expected.")
                    with open(item["tmp"], "ab") as out:
                        out.write(body)
                    item["written"] += len(body)
                    written = item["written"]
                return send_json(self, 200, {"written": written})

            if parsed.path == "/api/file/finish":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = ACTIVE.get(ident)
                    if not item:
                        raise ValueError("No active file upload.")
                    # A repeated finish is safe if the prior FTP result succeeded but
                    # its HTTP response did not reach the browser.
                    if item.get("state") == "done":
                        return send_json(self, 200, {"ok": True, "bytes": item["written"]})
                    if item.get("state") not in ("staging", "error"):
                        raise ValueError("This file is already being transferred.")
                    if item["written"] != item["expected"]:
                        try: os.unlink(item["tmp"])
                        except OSError: pass
                        item["state"] = "error"
                        item["error"] = f"File was incomplete ({item['written']} of {item['expected']} bytes)."
                        raise ValueError(item["error"])
                    cfg = CONFIG
                    if not cfg:
                        item["state"] = "error"
                        item["error"] = "FTP connection was closed."
                        raise ValueError(item["error"])
                    item["state"] = "connecting"
                    item["sent"] = 0
                    item["error"] = ""
                ftp = None
                try:
                    ftp = ftp_login(cfg)
                    ftp.cwd(cfg["basePath"])
                    for seg in item["segments"][:-1]:
                        try: ftp.mkd(seg)
                        except ftplib.error_perm as exc:
                            # Directory may already exist; verify it can be entered.
                            try: ftp.cwd(seg)
                            except Exception: raise exc
                        else:
                            ftp.cwd(seg)
                    with LOCK:
                        item["state"] = "uploading"
                    sent = 0
                    def report_block(block):
                        nonlocal sent
                        sent += len(block)
                        with LOCK:
                            item["sent"] = sent
                    with open(item["tmp"], "rb") as src:
                        ftp.storbinary("STOR " + item["segments"][-1], src,
                                       blocksize=1024 * 1024, callback=report_block)
                    with LOCK:
                        item["sent"] = item["expected"]
                        item["state"] = "done"
                    item["finished"] = time.time()
                except Exception as exc:
                    message = str(exc) or exc.__class__.__name__
                    if isinstance(exc, (TimeoutError, socket.timeout)) or message.lower() == "timed out":
                        message = "FTP transfer stalled for 180 seconds. Check the console, storage, and network, then retry; wired Ethernet is more reliable."
                    with LOCK:
                        item["state"] = "error"
                        item["error"] = message
                    raise RuntimeError(message) from exc
                finally:
                    if ftp is not None:
                        try: ftp.quit()
                        except Exception: pass
                return send_json(self, 200, {"ok": True, "bytes": item["written"]})

            if parsed.path == "/api/file/ack":
                data = json.loads(self._body().decode("utf-8"))
                ident = str(data.get("id", ""))
                with LOCK:
                    item = ACTIVE.get(ident)
                    if item and item.get("state") != "done":
                        raise ValueError("The FTP file has not completed successfully; retry it or cancel.")
                    if item:
                        ACTIVE.pop(ident, None)
                if item:
                    try: os.unlink(item["tmp"])
                    except OSError: pass
                return send_json(self, 200, {"ok": True})

            if parsed.path == "/api/file/abort":
                data = json.loads(self._body().decode("utf-8"))
                with LOCK:
                    item = ACTIVE.pop(str(data.get("id", "")), None)
                if item:
                    try: os.unlink(item["tmp"])
                    except OSError: pass
                return send_json(self, 200, {"ok": True})

            return send_json(self, 404, {"error": "Unknown API route."})
        except Exception as exc:
            payload = {"error": str(exc) or exc.__class__.__name__}
            diagnostics = getattr(exc, "diagnostics", None)
            if isinstance(diagnostics, dict): payload["diagnostics"] = diagnostics
            return send_json(self, 400, payload)

    def do_OPTIONS(self):
        return send_json(self, 405, {"error": "Cross-origin requests are not supported."})


def cleanup_stale_staging_files():
    """Remove abandoned upload/download temp files after this helper claims its port."""
    removed = 0
    try:
        temp_root = Path(tempfile.gettempdir())
        for pattern in ("nebula-ftp-*.part", "nebula-download-*.part", "nebula-drag-export-*.part", "nebula-local-output-*.part"):
            for path in temp_root.glob(pattern):
                try:
                    if path.is_file():
                        path.unlink()
                        removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    if removed:
        print(f"Removed {removed} stale temporary FTP staging file(s).")


def drag_export_cleanup_loop():
    while True:
        time.sleep(60)
        cleanup_expired_drag_exports()
        cleanup_expired_remote_pkg_servers()
        cleanup_rar_pkg_sessions()
        cleanup_direct_ftp_pkg_streams()


def main():
    # Binding succeeds only when another helper is not already using this port,
    # so any matching staging files here belong to an earlier stopped/crashed run.
    httpd = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    cleanup_stale_staging_files()
    cleanup_thread = threading.Thread(target=drag_export_cleanup_loop, name="drag-export-cleanup", daemon=True)
    cleanup_thread.start()
    print(f"Nebula ISO2GOD FTP helper is running at http://{HOST}:{PORT}/")
    print("The control/API service is loopback-only. If Remote Package Installer is used, its temporary file server binds only to the Mac LAN address and serves the selected PKG at an unguessable URL; never port-forward that port.")
    print("Keep this window open. Press Ctrl+C to stop it.")
    try:
        if "--no-browser" not in sys.argv[1:]:
            webbrowser.open(f"http://{HOST}:{PORT}/")
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        shutdown_remote_pkg_servers()
        with LOCK:
            active_direct_pkg_streams = [key for key, value in DIRECT_FTP_PKG_STREAMS.items()
                                         if value.get("state") in ("opening", "uploading", "finishing")]
        for stream_id in active_direct_pkg_streams:
            _direct_pkg_stream_abort(stream_id, "FTP helper closed during direct PKG transfer; any partial remote file was removed if supported.")
        with LOCK:
            rar_pkg_files = list(RAR_PKG_FILES.values())
            rar_pkg_archives = list(RAR_PKG_ARCHIVES.values())
            rar_pkg_sessions = list(RAR_PKG_SESSIONS.values())
            RAR_PKG_FILES.clear()
            RAR_PKG_ARCHIVES.clear()
            RAR_PKG_SESSIONS.clear()
        for item in rar_pkg_files + rar_pkg_archives + rar_pkg_sessions:
            shutil.rmtree(item.get("tempDir", ""), ignore_errors=True)
        for item in list(ACTIVE.values()):
            try: os.unlink(item["tmp"])
            except OSError: pass
        with LOCK:
            drag_exports = list(DRAG_EXPORTS.values())
            DRAG_EXPORTS.clear()
            local_output_files = list(LOCAL_OUTPUT_FILES.values())
            LOCAL_OUTPUT_FILES.clear()
            LOCAL_OUTPUT_SESSIONS.clear()
        for item in drag_exports + local_output_files:
            try: os.unlink(item["tmp"])
            except OSError: pass
        print("Stopped.")

if __name__ == "__main__":
    main()
