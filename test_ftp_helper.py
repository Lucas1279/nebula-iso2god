"""Focused unit tests for the local FTP bridge's safe file-manager helpers."""
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import ftp_helper


class FakeDataSocket:
    def __init__(self, data):
        self.data = data
        self.offset = 0
    def recv(self, size):
        chunk = self.data[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk
    def close(self):
        pass


class FakeFTP:
    def __init__(self, tree):
        self.tree = tree
        self.path = []
        self.commands = []

    class UploadSocket:
        def __init__(self, ftp, name):
            self.ftp = ftp
            self.name = name
            self.payload = bytearray()
            self.closed = False
        def sendall(self, data):
            if self.closed: raise OSError("socket closed")
            self.payload.extend(data)
        def settimeout(self, _timeout):
            pass
        def shutdown(self, _how):
            self.close()
        def close(self):
            if self.closed: return
            self.closed = True
            current = self.ftp.tree
            for part in self.ftp.path:
                current = current[part]
            current[self.name] = bytes(self.payload)

    def transfercmd(self, command):
        self.commands.append(command)
        if not command.startswith("STOR "): raise AssertionError(command)
        return self.UploadSocket(self, command[5:])

    def close(self):
        pass

    def pwd(self):
        return "/" + "/".join(self.path)

    def cwd(self, name):
        if name == "..":
            self.path = self.path[:-1]
            return
        if name.startswith("/"):
            self.path = [part for part in name.split("/") if part]
            return
        current = self.tree
        for part in self.path:
            current = current[part]
        if name not in current or not isinstance(current[name], dict):
            raise OSError("not a directory")
        self.path.append(name)

    def mlsd(self):
        current = self.tree
        for part in self.path:
            current = current[part]
        for name, value in list(current.items()):
            yield name, {"type": "dir" if isinstance(value, dict) else "file",
                         "size": str(len(value) if isinstance(value, bytes) else 0)}

    def nlst(self):
        current = self.tree
        for part in self.path:
            current = current[part]
        return list(current)

    def delete(self, name):
        current = self.tree
        for part in self.path:
            current = current[part]
        del current[name]

    def rename(self, old_name, new_path):
        current = self.tree
        for part in self.path:
            current = current[part]
        parts = [part for part in new_path.split("/") if part]
        target_name = parts[-1]
        target = current
        for part in parts[:-1]:
            if part not in target or not isinstance(target[part], dict):
                raise OSError("destination directory not found")
            target = target[part]
        if target_name in target:
            raise ftp_helper.ftplib.error_perm("destination exists")
        target[target_name] = current.pop(old_name)

    def transfercmd(self, command):
        self.commands.append(command)
        if command.startswith("STOR "):
            return self.UploadSocket(self, command[5:])
        if not command.startswith("RETR "):
            raise AssertionError(command)
        name = command[5:]
        current = self.tree
        for part in self.path:
            current = current[part]
        value = current[name]
        if not isinstance(value, bytes):
            raise OSError("not a file")
        return FakeDataSocket(value)

    def voidcmd(self, command):
        self.commands.append(command)
        return "200 Command okay"

    def voidresp(self):
        return "226 Transfer complete"

    def storbinary(self, command, source, blocksize=8192, callback=None):
        self.voidcmd("TYPE I")
        name = command[5:]
        current = self.tree
        for part in self.path:
            current = current[part]
        payload = bytearray()
        while True:
            block = source.read(blocksize)
            if not block:
                break
            payload.extend(block)
            if callback:
                callback(block)
        current[name] = bytes(payload)
        return "226 Transfer complete"

    def sendcmd(self, command):
        raise ftp_helper.ftplib.error_perm("AVBL unsupported")

    def mkd(self, name):
        current = self.tree
        for part in self.path:
            current = current[part]
        if name in current:
            raise ftp_helper.ftplib.error_perm("already exists")
        current[name] = {}

    def rmd(self, name):
        current = self.tree
        for part in self.path:
            current = current[part]
        if current[name]:
            raise OSError("directory not empty")
        del current[name]


class FTPHelperTests(unittest.TestCase):
    def test_path_validation_rejects_traversal_and_separators(self):
        self.assertEqual(ftp_helper.clean_segments(["Games", "RPG"]), ["Games", "RPG"])
        self.assertEqual(ftp_helper.clean_segments([], allow_empty=True), [])
        for segments in ([".."], ["a/b"], ["a\\b"], ["bad\x00name"]):
            with self.subTest(segments=segments), self.assertRaises(ValueError):
                ftp_helper.clean_segments(segments)
        with self.assertRaises(ValueError):
            ftp_helper.clean_name("../save.dat")

    def test_parse_optional_ftp_avbl_responses(self):
        self.assertEqual(ftp_helper.parse_ftp_available_bytes("213 123456789"), 123456789)
        self.assertEqual(ftp_helper.parse_ftp_available_bytes("213 1,234,567 bytes available"), 1234567)
        self.assertIsNone(ftp_helper.parse_ftp_available_bytes("502 AVBL unsupported"))
        self.assertIsNone(ftp_helper.parse_ftp_available_bytes("213 not reported"))

    def test_parse_unix_and_dos_list_formats(self):
        unix = ftp_helper.parse_ftp_list_line("drwxr-xr-x 2 xbox xbox 4096 Jan 12 12:45 Saves")
        self.assertEqual((unix["name"], unix["type"], unix["size"]), ("Saves", "dir", 4096))
        dos = ftp_helper.parse_ftp_list_line("01-12-2026  12:45PM       <DIR>          Saves")
        self.assertEqual((dos["name"], dos["type"]), ("Saves", "dir"))
        file_entry = ftp_helper.parse_ftp_list_line("01-12-2026  12:45PM             42 save.dat")
        self.assertEqual((file_entry["name"], file_entry["type"], file_entry["size"]), ("save.dat", "file", 42))
        self.assertIsNone(ftp_helper.parse_ftp_list_line("unrecognized listing output"))

    def test_mlsd_listing_is_normalized(self):
        ftp = FakeFTP({"folder": {}, "game.iso": b"1234"})
        entries = ftp_helper.ftp_list_entries(ftp)
        self.assertEqual({(e["name"], e["type"], e["size"]) for e in entries},
                         {("folder", "dir", 0), ("game.iso", "file", 4)})

    def test_list_fallback_and_nlst_probe(self):
        class ListFTP(FakeFTP):
            def mlsd(self):
                raise ftp_helper.ftplib.error_perm("MLSD unsupported")
            def dir(self, callback):
                callback("drwxr-xr-x 2 xbox xbox 4096 Jan 12 12:45 Saves")
                callback("-rw-r--r-- 1 xbox xbox 77 Jan 12 12:45 notes.txt")
        entries = ftp_helper.ftp_list_entries(ListFTP({"Saves": {}, "notes.txt": b"x" * 77}))
        self.assertEqual({(e["name"], e["type"], e["size"]) for e in entries},
                         {("Saves", "dir", 4096), ("notes.txt", "file", 77)})

        class NLSTFTP(ListFTP):
            def dir(self, callback): callback("listing format not recognized")
            def nlst(self): return ["Saves", "notes.txt"]
            def size(self, name): return 77 if name == "notes.txt" else None
        entries = ftp_helper.ftp_list_entries(NLSTFTP({"Saves": {}, "notes.txt": b"x" * 77}))
        self.assertEqual({(e["name"], e["type"]) for e in entries}, {("Saves", "dir"), ("notes.txt", "file")})

    def test_startup_cleanup_removes_abandoned_upload_and_download_stages(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            upload = Path(temp_dir) / "nebula-ftp-old.part"
            download = Path(temp_dir) / "nebula-download-old.part"
            drag_export = Path(temp_dir) / "nebula-drag-export-old.part"
            unrelated = Path(temp_dir) / "keep-me.txt"
            upload.write_bytes(b"upload")
            download.write_bytes(b"download")
            drag_export.write_bytes(b"drag export")
            unrelated.write_text("keep")
            with patch.object(ftp_helper.tempfile, "gettempdir", return_value=temp_dir):
                ftp_helper.cleanup_stale_staging_files()
            self.assertFalse(upload.exists())
            self.assertFalse(download.exists())
            self.assertFalse(drag_export.exists())
            self.assertTrue(unrelated.exists())

    def test_recursive_delete_removes_files_and_nested_folders(self):
        tree = {"Games": {"RPG": {"save.dat": b"save", "nested": {"config.ini": b"cfg"}}, "other.iso": b"iso"}}
        ftp = FakeFTP(tree)
        ftp.cwd("Games")
        ftp_helper.ftp_remove_tree(ftp, "RPG")
        self.assertEqual(tree, {"Games": {"other.iso": b"iso"}})
        self.assertEqual(ftp.pwd(), "/Games")


class FTPRouteTests(unittest.TestCase):
    def setUp(self):
        self.game_save_bytes = bytes([0, 1]) + b"save" + bytes([13, 10, 255, 128, 0]) + b"binary"
        self.tree = {"Saves": {"slot.dat": b"save", "ALIAS_SKATER": self.game_save_bytes, "Archive": {}}}
        self.previous_config = ftp_helper.CONFIG
        self.previous_local_sessions = ftp_helper.LOCAL_OUTPUT_SESSIONS
        self.previous_local_files = ftp_helper.LOCAL_OUTPUT_FILES
        self.previous_download_tickets = ftp_helper.DOWNLOAD_TICKETS
        self.previous_remote_pkg_servers = ftp_helper.REMOTE_PKG_SERVERS
        self.previous_rar_pkg_sessions = ftp_helper.RAR_PKG_SESSIONS
        self.previous_rar_pkg_archives = ftp_helper.RAR_PKG_ARCHIVES
        self.previous_rar_pkg_files = ftp_helper.RAR_PKG_FILES
        self.previous_rar_pkg_uploads = ftp_helper.RAR_PKG_UPLOADS
        self.previous_direct_ftp_pkg_streams = ftp_helper.DIRECT_FTP_PKG_STREAMS
        ftp_helper.DIRECT_FTP_PKG_STREAMS = {}
        ftp_helper.RAR_PKG_SESSIONS = {}
        ftp_helper.RAR_PKG_ARCHIVES = {}
        ftp_helper.RAR_PKG_FILES = {}
        ftp_helper.RAR_PKG_UPLOADS = {}
        ftp_helper.LOCAL_OUTPUT_SESSIONS = {}
        ftp_helper.LOCAL_OUTPUT_FILES = {}
        ftp_helper.DOWNLOAD_TICKETS = {}
        ftp_helper.REMOTE_PKG_SERVERS = {}
        ftp_helper.CONFIG = {"host": "xbox", "port": 21, "user": "x", "password": "", "basePath": "/"}
        self.ftp_instances = []
        def make_ftp(_cfg):
            ftp = FakeFTP(self.tree)
            self.ftp_instances.append(ftp)
            return ftp
        self.login_patch = patch.object(ftp_helper, "ftp_login", side_effect=make_ftp)
        self.login_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ftp_helper.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.login_patch.stop()
        ftp_helper.shutdown_remote_pkg_servers()
        for item in ftp_helper.LOCAL_OUTPUT_FILES.values():
            try: Path(item["tmp"]).unlink()
            except OSError: pass
        ftp_helper.LOCAL_OUTPUT_FILES = self.previous_local_files
        ftp_helper.LOCAL_OUTPUT_SESSIONS = self.previous_local_sessions
        ftp_helper.DOWNLOAD_TICKETS = self.previous_download_tickets
        ftp_helper.REMOTE_PKG_SERVERS = self.previous_remote_pkg_servers
        ftp_helper.RAR_PKG_SESSIONS = self.previous_rar_pkg_sessions
        ftp_helper.RAR_PKG_ARCHIVES = self.previous_rar_pkg_archives
        ftp_helper.RAR_PKG_FILES = self.previous_rar_pkg_files
        ftp_helper.RAR_PKG_UPLOADS = self.previous_rar_pkg_uploads
        for stream_id in list(ftp_helper.DIRECT_FTP_PKG_STREAMS):
            ftp_helper._direct_pkg_stream_abort(stream_id, "test cleanup")
        ftp_helper.DIRECT_FTP_PKG_STREAMS = self.previous_direct_ftp_pkg_streams
        ftp_helper.CONFIG = self.previous_config

    def post(self, path, payload):
        request = Request(self.url + path, data=json.dumps(payload).encode(), method="POST",
                          headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with urlopen(request, timeout=3) as response:
            return json.loads(response.read())

    def post_raw(self, path, payload):
        request = Request(self.url + path, data=payload, method="POST",
                          headers={"Content-Type": "application/octet-stream", "X-Nebula-Token": ftp_helper.TOKEN})
        with urlopen(request, timeout=3) as response:
            return json.loads(response.read())

    def test_rar_archive_dragdrop_staging_and_entry_listing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_bytes = b"synthetic archive bytes for mocked listing"
            with patch.object(ftp_helper, "rar_pkg_list_entries", return_value=[{"entry": "pkg/Ready.pkg", "name": "Ready.pkg"}]):
                begun = self.post("/api/rar-pkg/archive/begin", {"name": "drop.rar", "size": len(archive_bytes)})
                self.post_raw("/api/rar-pkg/archive/chunk?id=" + begun["id"], archive_bytes)
                result = self.post("/api/rar-pkg/archive/finish", {"id": begun["id"]})
            session = ftp_helper.RAR_PKG_SESSIONS[result["sessionId"]]
            self.assertEqual(Path(session["archive"]).read_bytes(), archive_bytes)
            self.assertEqual(result["candidates"][0]["name"], "Ready.pkg")
            self.assertEqual(result["diagnostics"]["archiveName"], "drop.rar")
            self.assertTrue(result["diagnostics"]["archiveReadable"])
            self.assertEqual(result["diagnostics"]["pkgEntriesFound"], 1)
            self.assertTrue(Path(session["tempDir"]).is_dir())
            Path(session["archive"]).unlink()
            Path(session["tempDir"]).rmdir()
            ftp_helper.RAR_PKG_SESSIONS.pop(result["sessionId"])

    def test_multipart_rar_volumes_upload_in_numeric_order_and_scan_as_one_set(self):
        payloads = [b"volume-one", b"volume-two", b"volume-three"]
        files = [
            {"name": "Game.part3.rar", "size": len(payloads[2])},
            {"name": "Game.part1.rar", "size": len(payloads[0])},
            {"name": "Game.part2.rar", "size": len(payloads[1])},
        ]
        def fake_list(archive, _password="", diagnostics=None):
            self.assertEqual(Path(archive).name, "Game.part1.rar")
            if diagnostics is not None:
                diagnostics.update({"reader": "7-Zip", "archiveReadable": True,
                                    "members": [{"name": "Game/Update.pkg", "type": "file", "bytes": 24}]})
            return [{"entry": "Game/Update.pkg", "name": "Update.pkg"}]
        with patch.object(ftp_helper, "rar_pkg_list_entries", side_effect=fake_list):
            begun = self.post("/api/rar-pkg/archive/begin", {"files": files})
            for index, payload in enumerate(payloads):
                self.post_raw("/api/rar-pkg/archive/chunk?id=" + begun["id"] + "&part=" + str(index), payload)
            result = self.post("/api/rar-pkg/archive/finish", {"id": begun["id"]})
        self.assertEqual(result["diagnostics"]["archiveVolumeCount"], 3)
        self.assertEqual([part["name"] for part in result["diagnostics"]["archiveParts"]],
                         ["Game.part1.rar", "Game.part2.rar", "Game.part3.rar"])
        session = ftp_helper.RAR_PKG_SESSIONS[result["sessionId"]]
        self.assertEqual(Path(session["archive"]).read_bytes(), payloads[0])
        self.assertEqual([Path(session["tempDir"], part["name"]).read_bytes() for part in result["diagnostics"]["archiveParts"]], payloads)
        import shutil
        shutil.rmtree(session["tempDir"], ignore_errors=True)
        ftp_helper.RAR_PKG_SESSIONS.pop(result["sessionId"])

    def test_multipart_rar_selection_rejects_gaps_and_mixed_sets(self):
        from urllib.error import HTTPError
        bad_sets = [
            [{"name": "Game.part1.rar", "size": 1}, {"name": "Game.part3.rar", "size": 1}],
            [{"name": "Game.part1.rar", "size": 1}, {"name": "Other.part2.rar", "size": 1}],
        ]
        for files in bad_sets:
            with self.subTest(files=files), self.assertRaises(HTTPError) as caught:
                self.post("/api/rar-pkg/archive/begin", {"files": files})
            self.assertIn("RAR", caught.exception.read().decode("utf-8"))

    def test_rar_scan_no_pkg_error_returns_local_member_diagnostics(self):
        from urllib.error import HTTPError
        def fake_list(_archive, password="", diagnostics=None):
            if diagnostics is not None:
                diagnostics.update({
                    "reader": "bsdtar", "archiveReadable": True, "memberCount": 2,
                    "fileCount": 2, "directoryCount": 0, "pkgEntriesFound": 0,
                    "members": [
                        {"name": "patch/part.pkg.001", "type": "file", "bytes": 100},
                        {"name": "patch/readme.txt", "type": "file", "bytes": 20},
                    ],
                    "packageLikeNamesNotEndingInPkg": ["patch/part.pkg.001"],
                    "passwordProvided": bool(password),
                })
            return []
        with patch.object(ftp_helper, "rar_pkg_list_entries", side_effect=fake_list):
            payload = b"synthetic archive listing"
            begun = self.post("/api/rar-pkg/archive/begin", {"name": "sample.rar", "size": len(payload)})
            self.post_raw("/api/rar-pkg/archive/chunk?id=" + begun["id"], payload)
            request = Request(self.url + "/api/rar-pkg/archive/finish", data=json.dumps({"id": begun["id"]}).encode(),
                              method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(HTTPError) as caught: urlopen(request, timeout=3)
            report = json.loads(caught.exception.read())
            self.assertIn("No direct .pkg entry", report["error"])
            self.assertTrue(report["diagnostics"]["archiveReadable"])
            self.assertEqual(report["diagnostics"]["reader"], "bsdtar")
            self.assertEqual(report["diagnostics"]["packageLikeNamesNotEndingInPkg"], ["patch/part.pkg.001"])
            self.assertNotIn("synthetic archive bytes", json.dumps(report))
            self.assertNotIn("test-pass", json.dumps(report))

    def test_rar_pkg_extraction_failure_returns_safe_diagnostic_report(self):
        import time
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "sample.rar"
            archive.write_bytes(b"archive")
            session_id = "test-rar-diagnostic-session"
            ftp_helper.RAR_PKG_SESSIONS[session_id] = {
                "archive": str(archive), "archiveName": archive.name,
                "candidates": [{"entry": "folder/Update.pkg", "name": "Update.pkg"}],
                "diagnostics": {"archiveName": archive.name, "archiveBytes": 7, "reader": "7-Zip",
                                "archiveReadable": True, "pkgEntriesFound": 1,
                                "members": [{"name": "folder/Update.pkg", "type": "file", "bytes": 12}],
                                "integrityChecked": False},
                "expires": time.time() + 60,
            }
            with patch.object(ftp_helper, "rar_extract_pkg", side_effect=RuntimeError("wrong password at " + str(archive))):
                request = Request(self.url + "/api/rar-pkg/prepare",
                                  data=json.dumps({"sessionId": session_id, "index": 0, "password": "secret-test-pass"}).encode(),
                                  method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
                with self.assertRaises(HTTPError) as caught: urlopen(request, timeout=3)
            report = json.loads(caught.exception.read())
            diag = report["diagnostics"]
            self.assertEqual(diag["scanStage"], "extract selected PKG")
            self.assertEqual(diag["extractionResult"], "failed")
            self.assertEqual(diag["selectedEntry"], "folder/Update.pkg")
            self.assertNotIn("secret-test-pass", json.dumps(report))
            self.assertNotIn(str(archive), json.dumps(diag))

    def test_encrypted_rar_scan_can_retry_password_without_reuploading_archive(self):
        from urllib.error import HTTPError
        passwords = []
        def fake_list(_archive, password="", diagnostics=None):
            passwords.append(password)
            if diagnostics is not None:
                diagnostics.update({"reader": "7-Zip", "archiveReadable": password == "test-pass", "scanStage": "list members"})
            if password != "test-pass": raise RuntimeError("RAR is encrypted; retry with a password")
            return [{"entry": "Ready.pkg", "name": "Ready.pkg"}]
        with (
            patch.object(ftp_helper, "rar_pkg_list_entries", side_effect=fake_list),
            tempfile.TemporaryDirectory() as temp_dir,
        ):
            payload = b"synthetic archive transfer"
            begun = self.post("/api/rar-pkg/archive/begin", {"name": "locked.rar", "size": len(payload)})
            self.post_raw("/api/rar-pkg/archive/chunk?id=" + begun["id"], payload)
            request = Request(self.url + "/api/rar-pkg/archive/finish", data=json.dumps({"id": begun["id"], "password": ""}).encode(),
                              method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(HTTPError) as caught: urlopen(request, timeout=3)
            error_payload = json.loads(caught.exception.read())
            self.assertIn("diagnostics", error_payload)
            self.assertEqual(error_payload["diagnostics"]["scanResult"], "scan failed")
            self.assertFalse(error_payload["diagnostics"]["passwordProvided"])
            self.assertNotIn("test-pass", json.dumps(error_payload["diagnostics"]))
            self.assertTrue(Path(ftp_helper.RAR_PKG_ARCHIVES[begun["id"]]["path"]).exists())
            result = self.post("/api/rar-pkg/archive/finish", {"id": begun["id"], "password": "test-pass"})
            self.assertEqual(passwords, ["", "test-pass"])
            session = ftp_helper.RAR_PKG_SESSIONS[result["sessionId"]]
            self.assertEqual(result["candidates"][0]["name"], "Ready.pkg")
            import shutil
            shutil.rmtree(session["tempDir"], ignore_errors=True)
            ftp_helper.RAR_PKG_SESSIONS.pop(result["sessionId"])

    def test_rar_pkg_ftp_upload_streams_exact_bytes_to_selected_segments(self):
        import time
        self.tree = {"data": {"pkg": {}}}
        with tempfile.TemporaryDirectory() as temp_dir:
            pkg_path = Path(temp_dir) / "Existing.pkg"
            payload = b"unchanged package data\x00\r\n\xff"
            pkg_path.write_bytes(payload)
            ticket = "test-ticket"
            ftp_helper.RAR_PKG_FILES[ticket] = {"path": str(pkg_path), "name": "Existing.pkg",
                                                   "size": len(payload), "expires": time.time() + 60}
            result = self.post("/api/rar-pkg/ftp-upload", {"ticket": ticket, "segments": ["data", "pkg"]})
            for _ in range(50):
                request = Request(self.url + "/api/rar-pkg/upload/status?id=" + result["uploadId"],
                                  headers={"X-Nebula-Token": ftp_helper.TOKEN})
                with urlopen(request, timeout=3) as response:
                    status = json.loads(response.read())
                if status["state"] in ("done", "error"):
                    break
                time.sleep(0.02)
            self.assertEqual(status["state"], "done", status.get("error"))
            self.assertEqual(self.tree["data"]["pkg"]["Existing.pkg"], payload)
            self.assertEqual(status["sent"], len(payload))

    def test_7zip_password_listing_sends_password_on_stdin_not_process_args(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "encrypted.rar"
            archive.write_bytes(b"fixture")
            output = (b"Listing archive: encrypted.rar\n\n--\n"
                      b"Path = encrypted.rar\nType = Rar\nPhysical Size = 999\n"
                      b"\n\nPath = folder/Note.txt\nSize = 7\nEncrypted = +\nAttributes = A\n"
                      b"\n\nPath = folder/Existing.pkg\nSize = 123\nEncrypted = +\nAttributes = A\n"
                      b"\n\nPath = nested/\nFolder = +\nSize = 0\nAttributes = D\n"
                      b"\n\nPath = nested/part.pkg.001\nSize = 40\nAttributes = A\n")
            observed = []
            diagnostics = {}
            def fake_run(command, **kwargs):
                observed.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=output, stderr=b"")
            with patch.object(ftp_helper, "_rar_7zip_binary", return_value="/fake/7zz"), \
                 patch.object(ftp_helper.subprocess, "run", side_effect=fake_run):
                candidates = ftp_helper.rar_pkg_list_entries(archive, "synthetic-password", diagnostics)
            self.assertEqual(candidates, [{"entry": "folder/Existing.pkg", "name": "Existing.pkg"}])
            self.assertEqual(diagnostics["reader"], "7-Zip")
            self.assertTrue(diagnostics["archiveReadable"])
            self.assertEqual(diagnostics["memberCount"], 4)
            self.assertEqual(diagnostics["pkgEntriesFound"], 1)
            self.assertEqual(diagnostics["packageLikeNamesNotEndingInPkg"], ["nested/part.pkg.001"])
            self.assertNotIn("synthetic-password", str(diagnostics))
            command, kwargs = observed[0]
            self.assertNotIn("synthetic-password", command)
            self.assertNotIn("-p", command)
            self.assertIn(b"synthetic-password\n", kwargs["input"])

    def test_bsdtar_listing_handles_nested_mixed_case_pkg_and_split_parts(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "plain.rar"
            archive.write_bytes(b"fixture")
            output = b"Updates/patch v1.PKG\nREADME.txt\nparts/fix.pkg.001\nbackup.zip\n"
            diagnostics = {}
            with (
                patch.object(ftp_helper, "_rar_bsdtar", return_value="/fake/bsdtar"),
                patch.object(ftp_helper, "_rar_7zip_binary", side_effect=RuntimeError("7-Zip unavailable")),
                patch.object(ftp_helper.subprocess, "run",
                             return_value=SimpleNamespace(returncode=0, stdout=output, stderr=b"")),
            ):
                candidates = ftp_helper.rar_pkg_list_entries(archive, "", diagnostics)
            self.assertEqual(candidates, [{"entry": "Updates/patch v1.PKG", "name": "patch v1.PKG"}])
            self.assertEqual(diagnostics["reader"], "bsdtar")
            self.assertEqual(diagnostics["pkgEntriesFound"], 1)
            self.assertEqual(diagnostics["nestedArchives"], ["backup.zip"])
            self.assertEqual(diagnostics["packageLikeNamesNotEndingInPkg"], ["parts/fix.pkg.001"])
            self.assertIsNone(diagnostics["members"][0].get("bytes"))

    def test_unencrypted_bsdtar_scan_enriches_member_sizes_with_7zip_when_available(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "plain.rar"
            archive.write_bytes(b"fixture")
            slt = "\n".join([
                "Listing archive: plain.rar", "", "--", "Path = plain.rar", "Type = Rar5", "",
                "Path = folder/Ready.pkg", "Size = 3145728", "Attributes = A", "",
            ]).encode("utf-8")
            def fake_run(command, **_kwargs):
                if command[0] == "/fake/bsdtar":
                    return SimpleNamespace(returncode=0, stdout=b"folder/Ready.pkg\n", stderr=b"")
                return SimpleNamespace(returncode=0, stdout=slt, stderr=b"")
            diagnostics = {}
            with (
                patch.object(ftp_helper, "_rar_bsdtar", return_value="/fake/bsdtar"),
                patch.object(ftp_helper, "_rar_7zip_binary", return_value="/fake/7zz"),
                patch.object(ftp_helper.subprocess, "run", side_effect=fake_run),
            ):
                candidates = ftp_helper.rar_pkg_list_entries(archive, "", diagnostics)
            self.assertEqual(candidates, [{"entry": "folder/Ready.pkg", "name": "Ready.pkg"}])
            self.assertEqual(diagnostics["readerAttempts"], ["bsdtar", "7-Zip metadata listing"])
            self.assertEqual(diagnostics["members"][0]["bytes"], 3145728)

    def test_7zip_listing_variants_preserve_case_and_classify_members(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "variant.rar"
            archive.write_bytes(b"fixture")
            lines = [
                "Listing archive: variant.rar", "", "--",
                "Path = variant.rar", "Type = Rar5", "Physical Size = 99", "",
                r"Path = Game\Update\Update.PKG", "Size = 17", "Attributes = A", "",
                "Path = game/update/update.pkg", "Size = 19", "Attributes = A", "",
                "Path = folder", "Folder = +", "Size = 0", "Attributes = D", "",
                "Path = archive.zip", "Size = 40", "Attributes = A", "",
                "Path = update.pkg.001", "Size = 8", "Attributes = A",
            ]
            output = "\r\n".join(lines).encode("utf-8")
            def fake_run(_command, **_kwargs):
                return SimpleNamespace(returncode=0, stdout=output, stderr=b"")
            diagnostics = {}
            with patch.object(ftp_helper, "_rar_7zip_binary", return_value="/fake/7zz"), \
                 patch.object(ftp_helper.subprocess, "run", side_effect=fake_run):
                candidates = ftp_helper.rar_pkg_list_entries(archive, "local-pass", diagnostics)
            self.assertEqual([item["entry"] for item in candidates], [
                "Game/Update/Update.PKG", "game/update/update.pkg"])
            self.assertEqual(diagnostics["pkgEntriesFound"], 2)
            self.assertEqual(diagnostics["directoryCount"], 1)
            self.assertEqual(diagnostics["nestedArchives"], ["archive.zip"])
            self.assertEqual(diagnostics["packageLikeNamesNotEndingInPkg"], ["update.pkg.001"])
            self.assertEqual([item["bytes"] for item in diagnostics["members"] if item["type"] == "file"],
                             [17, 19, 40, 8])
            self.assertNotIn("local-pass", str(diagnostics))

    def test_7zip_member_extract_streams_password_on_stdin(self):
        import io
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "fixture.rar"
            archive.write_bytes(b"fixture")
            commands = []
            class FakeProcess:
                def __init__(self, command, **_kwargs):
                    commands.append(command)
                    self.stdin = io.BytesIO()
                    self.stdout = io.BytesIO(b"decrypted pkg payload")
                def wait(self, timeout=None): return 0
                def poll(self): return 0
                def kill(self): pass
            with patch.object(ftp_helper, "_rar_7zip_binary", return_value="/fake/7zz"), \
                 patch.object(ftp_helper.subprocess, "Popen", FakeProcess):
                progress = []
                output_dir, output_path, size = ftp_helper.rar_extract_pkg(
                    archive, "Existing.pkg", "synthetic-password", progress_callback=progress.append)
            try:
                self.assertNotIn("synthetic-password", commands[0])
                self.assertNotIn("-p", commands[0])
                self.assertIn("-spd", commands[0])
                self.assertEqual(output_path.read_bytes(), b"decrypted pkg payload")
                self.assertEqual(size, len(b"decrypted pkg payload"))
                self.assertEqual(progress, [len(b"decrypted pkg payload")])
            finally:
                import shutil
                shutil.rmtree(output_dir, ignore_errors=True)

    def test_rar_extractor_escapes_bsdtar_glob_chars_in_pkg_member(self):
        import io
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "fixture.rar"
            archive.write_bytes(b"fixture")
            commands = []
            class FakeProcess:
                def __init__(self, command, **_kwargs):
                    commands.append(command)
                    self.stdout = io.BytesIO(b"existing pkg payload")
                def wait(self, timeout=None): return 0
            member = "Catan_[9.00]_edition.pkg"
            with patch.object(ftp_helper, "_rar_bsdtar", return_value="/fake/bsdtar"), \
                 patch.object(ftp_helper.subprocess, "Popen", FakeProcess):
                output_dir, output_path, size = ftp_helper.rar_extract_pkg(archive, member)
            try:
                self.assertEqual(commands[0][-1], r"Catan_\[9.00\]_edition.pkg")
                self.assertEqual(output_path.read_bytes(), b"existing pkg payload")
                self.assertEqual(size, len(b"existing pkg payload"))
            finally:
                import shutil
                shutil.rmtree(output_dir, ignore_errors=True)

    def test_rar_existing_pkg_extract_download_and_cleanup_routes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "fixture.rar"
            archive.write_bytes(b"not opened; picker/listing are mocked")
            extract_dir = Path(temp_dir) / "extracted"
            extract_dir.mkdir()
            extracted = extract_dir / "Existing.pkg"
            payload = b"PKG bytes stay exactly the same\x00\xff"
            def fake_extract(_archive, _entry, _password="", progress_callback=None):
                extracted.write_bytes(payload)
                if progress_callback: progress_callback(len(payload))
                return extract_dir, extracted, len(payload)
            with (
                patch.object(ftp_helper, "choose_rar_archive", return_value=archive),
                patch.object(ftp_helper, "rar_pkg_list_entries", return_value=[{"entry": "folder/Existing.pkg", "name": "Existing.pkg"}]),
                patch.object(ftp_helper, "rar_extract_pkg", side_effect=fake_extract),
            ):
                selected = self.post("/api/rar-pkg/select", {})
                self.assertEqual(selected["candidates"][0]["name"], "Existing.pkg")
                prepared = self.post("/api/rar-pkg/prepare", {"sessionId": selected["sessionId"], "index": 0})
                self.assertEqual(prepared["size"], len(payload))
                progress_request = Request(self.url + "/api/rar-pkg/extract/status?id=" + selected["sessionId"],
                                           headers={"X-Nebula-Token": ftp_helper.TOKEN})
                with urlopen(progress_request, timeout=3) as response:
                    progress_status = json.loads(response.read())
                self.assertEqual(progress_status["state"], "complete")
                self.assertEqual(progress_status["sent"], len(payload))
                self.assertEqual(progress_status["expected"], len(payload))
                with urlopen(self.url + prepared["downloadUrl"], timeout=3) as response:
                    self.assertEqual(response.read(), payload)
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                self.post("/api/rar-pkg/cleanup", {"ticket": prepared["ticket"]})
                self.assertFalse(extract_dir.exists())

    def test_connect_route_preserves_exact_start_path(self):
        seen = []

        class CaptureFTP:
            def cwd(self, path):
                seen.append(path)
            def pwd(self):
                return "/" + seen[-1]
            def quit(self):
                pass

        with patch.object(ftp_helper, "ftp_login", side_effect=lambda cfg: CaptureFTP()):
            result = self.post("/api/connect", {
                "host": "xbox", "port": 21, "user": "x", "password": "", "basePath": "usb1"
            })
        self.assertEqual(seen, ["usb1"])
        self.assertEqual(result["cwd"], "/usb1")
        self.assertEqual(ftp_helper.CONFIG["basePath"], "usb1")

    def test_connect_route_accepts_goldhen_default_port_and_anonymous_login(self):
        captured = []

        class CaptureFTP:
            def cwd(self, path):
                self.path = path
            def pwd(self):
                return self.path
            def quit(self):
                pass

        def login(cfg):
            captured.append(dict(cfg))
            return CaptureFTP()

        with patch.object(ftp_helper, "ftp_login", side_effect=login):
            result = self.post("/api/connect", {
                "host": "ps4", "port": 2121, "user": "anonymous", "password": "", "basePath": "/"
            })
        self.assertEqual(result["cwd"], "/")
        self.assertEqual(captured[0]["port"], 2121)
        self.assertEqual(captured[0]["user"], "anonymous")
        self.assertEqual(ftp_helper.CONFIG["basePath"], "/")

    def test_storage_route_reports_optional_free_bytes_or_unavailable(self):
        commands = []

        class AVBLFTP(FakeFTP):
            def sendcmd(self, command):
                commands.append(command)
                if command == "AVBL":
                    raise ftp_helper.ftplib.error_perm("AVBL requires a path")
                if command == "AVBL /Saves":
                    return "213 987654321 bytes available"
                raise ftp_helper.ftplib.error_perm("unsupported")

        with patch.object(ftp_helper, "ftp_login", side_effect=lambda cfg: AVBLFTP(self.tree)):
            result = self.post("/api/fs/storage", {"segments": ["Saves"]})
        self.assertEqual(result["availableBytes"], 987654321)
        self.assertEqual(commands, ["AVBL", "AVBL /Saves"])

        unavailable = self.post("/api/fs/storage", {"segments": []})
        self.assertIsNone(unavailable["availableBytes"])

    def test_list_create_and_recursive_delete_routes(self):
        listing = self.post("/api/fs/list", {"segments": []})
        self.assertEqual(listing["cwd"], "/")
        self.assertEqual([(e["name"], e["type"]) for e in listing["entries"]], [("Saves", "dir")])

        created = self.post("/api/fs/mkdir", {"segments": [], "name": "Screenshots"})
        self.assertTrue(created["created"])
        self.assertIn("Screenshots", self.tree)
        existing = self.post("/api/fs/mkdir", {"segments": [], "name": "Screenshots"})
        self.assertFalse(existing["created"])

        deleted = self.post("/api/fs/delete", {"segments": ["Saves"], "recursive": True})
        self.assertEqual(deleted["type"], "dir")
        self.assertEqual(self.tree, {"Screenshots": {}})

    def test_download_route_streams_selected_remote_file(self):
        request = Request(self.url + "/api/fs/download", data=json.dumps({"segments": ["Saves", "slot.dat"]}).encode(), method="POST",
                          headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with urlopen(request, timeout=3) as response:
            self.assertEqual(response.read(), b"save")
            self.assertIn('filename="slot.dat"', response.headers["Content-Disposition"])
            self.assertEqual(response.headers["Content-Type"], "application/octet-stream")

    def test_extensionless_game_save_download_preserves_binary_bytes_and_filename(self):
        ticket = self.post("/api/fs/download-ticket", {"segments": ["Saves", "ALIAS_SKATER"]})
        self.assertEqual(ticket["name"], "ALIAS_SKATER")
        with urlopen(self.url + ticket["url"], timeout=3) as response:
            self.assertEqual(response.read(), self.game_save_bytes)
            self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
            self.assertIn('filename="ALIAS_SKATER"', response.headers["Content-Disposition"])
        self.assertIn("TYPE I", self.ftp_instances[-1].commands)
        with self.assertRaises(Exception):
            urlopen(self.url + ticket["url"], timeout=3)

    def test_upload_staging_allows_large_ps4_pkg_files_and_keeps_hard_ceiling(self):
        size = 20 * 1024 * 1024 * 1024 + 1
        begun = self.post("/api/file/begin", {"segments": ["data", "pkg", "large.pkg"], "size": size})
        self.assertIn(begun["id"], ftp_helper.ACTIVE)
        self.post("/api/file/abort", {"id": begun["id"]})
        request = Request(self.url + "/api/file/begin", data=json.dumps({
            "segments": ["data", "pkg", "too-large.pkg"], "size": ftp_helper.FTP_FILE_MAX_BYTES + 1
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)

    def test_direct_pkg_stream_sends_exact_bytes_without_local_staging_and_confirms_ftp(self):
        self.tree = {"data": {"pkg": {}}}
        ftp_helper.CONFIG["platform"] = "ps4"
        payload = b"PKG header\x00\xff" + bytes(range(256))
        begun = self.post("/api/direct-ftp/pkg/begin", {
            "segments": ["data", "pkg"], "name": "Existing.pkg", "size": len(payload)
        })
        stream_id = begun["id"]
        self.assertEqual(begun["destination"], "/data/pkg")
        first = self.post_raw("/api/direct-ftp/pkg/chunk?id=" + stream_id, payload[:73])
        second = self.post_raw("/api/direct-ftp/pkg/chunk?id=" + stream_id, payload[73:])
        self.assertEqual(first["written"], 73)
        self.assertEqual(second["written"], len(payload))
        finished = self.post("/api/direct-ftp/pkg/finish", {"id": stream_id})
        self.assertEqual(finished["bytes"], len(payload))
        self.assertEqual(self.tree["data"]["pkg"]["Existing.pkg"], payload)
        self.assertEqual(ftp_helper.DIRECT_FTP_PKG_STREAMS[stream_id]["state"], "done")
        self.assertEqual(ftp_helper.ACTIVE, {})

    def test_direct_ps4_file_stream_sends_large_media_bytes_without_staging(self):
        self.tree = {"data": {"pplay": {"Marvel Movies": {}}}}
        ftp_helper.CONFIG["platform"] = "ps4"
        payload = (b"movie-data-" + bytes(range(256))) * 100
        begun = self.post("/api/direct-ftp/file/begin", {
            "segments": ["data", "pplay", "Marvel Movies"], "name": "(32) Ant-Man.mp4", "size": len(payload)
        })
        stream_id = begun["id"]
        self.assertEqual(begun["destination"], "/data/pplay/Marvel Movies")
        first = self.post_raw("/api/direct-ftp/file/chunk?id=" + stream_id, payload[:8192])
        second = self.post_raw("/api/direct-ftp/file/chunk?id=" + stream_id, payload[8192:])
        self.assertEqual(first["written"], 8192)
        self.assertEqual(second["written"], len(payload))
        finished = self.post("/api/direct-ftp/file/finish", {"id": stream_id})
        self.assertEqual(finished["bytes"], len(payload))
        self.assertEqual(self.tree["data"]["pplay"]["Marvel Movies"]["(32) Ant-Man.mp4"], payload)
        self.assertEqual(ftp_helper.ACTIVE, {})
        self.assertFalse(any(Path(item.get("tmp", "")).exists() for item in ftp_helper.ACTIVE.values()))

    def test_direct_ps4_file_stream_refuses_existing_names_and_cleans_its_partial(self):
        self.tree = {"data": {"pplay": {"Marvel Movies": {"Movie.mp4": b"keep"}}}}
        ftp_helper.CONFIG["platform"] = "ps4"
        request = Request(self.url + "/api/direct-ftp/file/begin", data=json.dumps({
            "segments": ["data", "pplay", "Marvel Movies"], "name": "Movie.mp4", "size": 4
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception): urlopen(request, timeout=3)
        self.assertEqual(self.tree["data"]["pplay"]["Marvel Movies"]["Movie.mp4"], b"keep")
        begun = self.post("/api/direct-ftp/file/begin", {
            "segments": ["data", "pplay", "Marvel Movies"], "name": "Partial.mp4", "size": 10
        })
        self.post_raw("/api/direct-ftp/file/chunk?id=" + begun["id"], b"partial")
        aborted = self.post("/api/direct-ftp/file/abort", {"id": begun["id"]})
        self.assertTrue(aborted["partialRemoved"])
        self.assertNotIn("Partial.mp4", self.tree["data"]["pplay"]["Marvel Movies"])
        self.assertEqual(self.tree["data"]["pplay"]["Marvel Movies"]["Movie.mp4"], b"keep")

    def test_direct_pkg_stream_refuses_overwrite_and_only_removes_its_own_partial(self):
        self.tree = {"data": {"pkg": {"Existing.pkg": b"keep"}}}
        ftp_helper.CONFIG["platform"] = "ps4"
        request = Request(self.url + "/api/direct-ftp/pkg/begin", data=json.dumps({
            "segments": ["data", "pkg"], "name": "Existing.pkg", "size": 4
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception): urlopen(request, timeout=3)
        self.assertEqual(self.tree["data"]["pkg"]["Existing.pkg"], b"keep")
        begun = self.post("/api/direct-ftp/pkg/begin", {
            "segments": ["data", "pkg"], "name": "Partial.pkg", "size": 10
        })
        self.post_raw("/api/direct-ftp/pkg/chunk?id=" + begun["id"], b"partial")
        aborted = self.post("/api/direct-ftp/pkg/abort", {"id": begun["id"]})
        self.assertTrue(aborted["partialRemoved"])
        self.assertNotIn("Partial.pkg", self.tree["data"]["pkg"])
        self.assertEqual(self.tree["data"]["pkg"]["Existing.pkg"], b"keep")

    def test_direct_pkg_stream_is_ps4_only_and_requires_pkg_extension(self):
        with self.assertRaises(Exception):
            self.post("/api/direct-ftp/pkg/begin", {"segments": [], "name": "No.pkg", "size": 4})
        ftp_helper.CONFIG["platform"] = "ps4"
        with self.assertRaises(Exception):
            self.post("/api/direct-ftp/pkg/begin", {"segments": [], "name": "Not-a-package.bin", "size": 4})

    def test_extensionless_game_save_upload_preserves_binary_bytes(self):
        begun = self.post("/api/file/begin", {
            "segments": ["Saves", "CFOTO_SKATER"], "size": len(self.game_save_bytes)
        })
        self.post_raw("/api/file/chunk?id=" + begun["id"], self.game_save_bytes)
        result = self.post("/api/file/finish", {"id": begun["id"]})
        self.assertEqual(result["bytes"], len(self.game_save_bytes))
        self.assertEqual(self.tree["Saves"]["CFOTO_SKATER"], self.game_save_bytes)
        self.assertIn("TYPE I", self.ftp_instances[-1].commands)
        self.post("/api/file/ack", {"id": begun["id"]})
        self.assertNotIn(begun["id"], ftp_helper.ACTIVE)

    def test_move_route_moves_remote_file_into_child_folder_without_overwriting(self):
        moved = self.post("/api/fs/move", {
            "sourceSegments": ["Saves", "slot.dat"],
            "destinationSegments": ["Saves", "Archive", "slot.dat"],
        })
        self.assertEqual(moved["name"], "slot.dat")
        self.assertNotIn("slot.dat", self.tree["Saves"])
        self.assertEqual(self.tree["Saves"]["Archive"]["slot.dat"], b"save")

        self.tree["Saves"]["other.dat"] = b"source"
        self.tree["Saves"]["Archive"]["OTHER.DAT"] = b"keep"
        request = Request(self.url + "/api/fs/move", data=json.dumps({
            "sourceSegments": ["Saves", "other.dat"],
            "destinationSegments": ["Saves", "Archive", "other.dat"],
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)
        self.assertEqual(self.tree["Saves"]["other.dat"], b"source")
        self.assertEqual(self.tree["Saves"]["Archive"]["OTHER.DAT"], b"keep")
        self.assertNotIn("other.dat", self.tree["Saves"]["Archive"])

    def test_move_route_rejects_paths_outside_current_folder_tree(self):
        request = Request(self.url + "/api/fs/move", data=json.dumps({
            "sourceSegments": ["Saves", "slot.dat"],
            "destinationSegments": ["Other", "slot.dat"],
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)
        self.assertIn("slot.dat", self.tree["Saves"])

    def test_rename_route_renames_remote_file_and_refuses_collisions(self):
        renamed = self.post("/api/fs/rename", {"segments": ["Saves", "slot.dat"], "newName": "slot-final.dat"})
        self.assertTrue(renamed["renamed"])
        self.assertNotIn("slot.dat", self.tree["Saves"])
        self.assertEqual(self.tree["Saves"]["slot-final.dat"], b"save")

        self.tree["Saves"]["taken.dat"] = b"keep"
        request = Request(self.url + "/api/fs/rename", data=json.dumps({
            "segments": ["Saves", "slot-final.dat"], "newName": "TAKEN.DAT"
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)
        self.assertEqual(self.tree["Saves"]["slot-final.dat"], b"save")
        self.assertEqual(self.tree["Saves"]["taken.dat"], b"keep")

    def test_download_route_enforces_optional_size_limit(self):
        request = Request(self.url + "/api/fs/download", data=json.dumps({
            "segments": ["Saves", "slot.dat"], "maxBytes": 3
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)

    def test_token_route_advertises_macos_folder_picker_support(self):
        with patch.object(ftp_helper, "mac_local_folder_picker_available", return_value=True):
            request = Request(self.url + "/api/token")
            with urlopen(request, timeout=3) as response:
                token_info = json.loads(response.read())
        self.assertEqual(token_info["token"], ftp_helper.TOKEN)
        self.assertTrue(token_info["localFolderPickerAvailable"])

    def test_remote_pkg_file_server_supports_head_and_byte_ranges_without_copying_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "Example [EU] Game.pkg"
            payload = bytes(range(256)) * 100
            source.write_bytes(payload)
            session = ftp_helper.start_remote_pkg_file_server(source, "127.0.0.1")
            try:
                with urlopen(session["url"], timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(response.headers.get("Content-Disposition"), 'attachment; filename="package-0.pkg"')
                    self.assertNotIn(" ", session["url"])
                    self.assertNotIn("[", session["url"])
                    self.assertEqual(response.read(), payload)
                request = Request(session["url"], headers={"Range": "bytes=17-39"})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.headers.get("Content-Range"), f"bytes 17-39/{len(payload)}")
                    self.assertEqual(response.read(), payload[17:40])
                request = Request(session["url"], method="HEAD")
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(int(response.headers["Content-Length"]), len(payload))
                self.assertTrue(source.exists())
                self.assertEqual(source.read_bytes(), payload)
            finally:
                ftp_helper.stop_remote_pkg_file_server(session["id"])

    def test_remote_pkg_install_posts_legacy_api_url_and_keeps_source_file(self):
        class FakeResponse:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self, _size=-1): return b'{"status":"success","task_id":321}'

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "Game.pkg"
            payload = b"original package bytes"
            source.write_bytes(payload)
            requests = []
            def fake_open(request, timeout=None):
                requests.append(request)
                self.assertEqual(timeout, 20)
                return FakeResponse()
            with (
                patch.object(ftp_helper, "choose_remote_pkg_files", return_value=[source]),
                patch.object(ftp_helper, "remote_pkg_lan_address", return_value=("192.168.1.20", "127.0.0.1")),
                patch.object(ftp_helper.urllib.request, "urlopen", side_effect=fake_open),
            ):
                result = self.post("/api/remote-pkg/install", {"host": "ps4", "port": 12800})
            self.assertTrue(result["ok"])
            self.assertEqual(result["taskId"], 321)
            self.assertEqual(requests[0].full_url, "http://192.168.1.20:12800/api/install")
            body = json.loads(requests[0].data)
            self.assertEqual(body["type"], "direct")
            self.assertEqual(len(body["packages"]), 1)
            self.assertTrue(body["packages"][0].endswith("/0.pkg"))
            self.assertEqual(result["fileName"], "Game.pkg")
            with urlopen(body["packages"][0], timeout=3) as response:
                self.assertEqual(response.read(), payload)
            self.assertTrue(source.exists())
            self.assertEqual(source.read_bytes(), payload)
            stopped = self.post("/api/remote-pkg/stop", {"sessionId": result["sessionId"]})
            self.assertTrue(stopped["stopped"])

    def test_remote_pkg_install_surfaces_ps4_http_error_body(self):
        from io import BytesIO
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "Game.pkg"
            source.write_bytes(b"valid-looking pkg bytes")
            error_body = b'{"status":"fail","error":"Unable to load system file object"}'
            def fake_open(_request, timeout=None):
                self.assertEqual(timeout, 20)
                raise HTTPError("http://192.168.1.20:12800/api/install", 500, "Internal server error", {}, BytesIO(error_body))
            with (
                patch.object(ftp_helper, "choose_remote_pkg_files", return_value=[source]),
                patch.object(ftp_helper, "remote_pkg_lan_address", return_value=("192.168.1.20", "127.0.0.1")),
                patch.object(ftp_helper.urllib.request, "urlopen", side_effect=fake_open),
            ):
                request = Request(self.url + "/api/remote-pkg/install",
                                  data=json.dumps({"host": "ps4", "port": 12800}).encode(), method="POST",
                                  headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
                with self.assertRaises(HTTPError) as caught:
                    urlopen(request, timeout=3)
            response_body = json.loads(caught.exception.read())
            self.assertIn("Unable to load system file object", response_body["error"])
            self.assertFalse(ftp_helper.REMOTE_PKG_SERVERS)

    def test_remote_pkg_multipart_is_sorted_and_posted_as_ordered_original_urls(self):
        class FakeResponse:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self, _size=-1): return b'{"status":"success","task_id":654}'

        with tempfile.TemporaryDirectory() as temp_dir:
            pieces = []
            for index in range(3):
                path = Path(temp_dir) / f"GTA-update_{index}.pkg"
                path.write_bytes(f"piece-{index}".encode())
                pieces.append(path)
            requests = []
            def fake_open(request, timeout=None):
                requests.append(request)
                self.assertEqual(timeout, 20)
                return FakeResponse()
            with (
                patch.object(ftp_helper, "choose_remote_pkg_files", return_value=[pieces[2], pieces[0], pieces[1]]),
                patch.object(ftp_helper, "remote_pkg_lan_address", return_value=("192.168.1.20", "127.0.0.1")),
                patch.object(ftp_helper.urllib.request, "urlopen", side_effect=fake_open),
            ):
                result = self.post("/api/remote-pkg/install", {"host": "ps4", "port": 12800})
            self.assertTrue(result["ok"])
            self.assertEqual(result["taskId"], 654)
            self.assertEqual(result["fileCount"], 3)
            self.assertEqual(result["fileNames"], [path.name for path in pieces])
            self.assertEqual(result["fileSize"], sum(path.stat().st_size for path in pieces))
            self.assertEqual(requests[0].full_url, "http://192.168.1.20:12800/api/install")
            body = json.loads(requests[0].data)
            self.assertEqual(body["type"], "direct")
            self.assertEqual(len(body["packages"]), 3)
            for index, package_url in enumerate(body["packages"]):
                with urlopen(package_url, timeout=3) as response:
                    self.assertEqual(response.read(), f"piece-{index}".encode())
            for index, path in enumerate(pieces):
                self.assertEqual(path.read_bytes(), f"piece-{index}".encode())
            stopped = self.post("/api/remote-pkg/stop", {"sessionId": result["sessionId"]})
            self.assertTrue(stopped["stopped"])

    def test_remote_pkg_split_order_requires_complete_numbered_set(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            part0 = Path(temp_dir) / "patch_0.pkg"
            part2 = Path(temp_dir) / "patch_2.pkg"
            part0.write_bytes(b"0")
            part2.write_bytes(b"2")
            with self.assertRaisesRegex(ValueError, "every package piece"):
                ftp_helper._order_remote_pkg_files([part2, part0])

    def test_local_native_folder_output_picks_streams_checks_and_removes_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(ftp_helper, "choose_local_output_folder", return_value=Path(temp_dir)):
                picked = self.post("/api/local-output/pick", {})
            self.assertFalse(picked["cancelled"])
            self.assertEqual(picked["name"], Path(temp_dir).name)
            session_id = picked["sessionId"]
            segments = ["Content", "0000000000000000", "12345678", "00007000", "Game.data", "Data0000"]
            begin = self.post("/api/local-output/file/begin", {
                "sessionId": session_id, "segments": segments, "size": 8
            })
            self.post_raw("/api/local-output/file/chunk?id=" + begin["id"], b"GOD-")
            self.post_raw("/api/local-output/file/chunk?id=" + begin["id"], b"data")
            finished = self.post("/api/local-output/file/finish", {"id": begin["id"]})
            self.assertEqual(finished["bytes"], 8)
            target = Path(temp_dir).joinpath(*segments)
            self.assertEqual(target.read_bytes(), b"GOD-data")
            checked = self.post("/api/local-output/check", {
                "sessionId": session_id, "paths": [segments, ["Content", "missing.bin"]]
            })
            self.assertEqual(checked["exists"], [True, False])
            removed = self.post("/api/local-output/remove", {
                "sessionId": session_id, "segments": segments, "recursive": False
            })
            self.assertTrue(removed["removed"])
            self.assertFalse(target.exists())
            self.post("/api/local-output/release", {"sessionId": session_id})

    def test_local_output_refuses_symlink_escape_from_selected_root(self):
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as outside_dir:
            root = Path(temp_dir)
            (root / "escape").symlink_to(outside_dir, target_is_directory=True)
            with patch.object(ftp_helper, "choose_local_output_folder", return_value=root):
                session_id = self.post("/api/local-output/pick", {})["sessionId"]
            request = Request(self.url + "/api/local-output/file/begin", data=json.dumps({
                "sessionId": session_id, "segments": ["escape", "should-not-exist.bin"], "size": 1
            }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(Exception):
                urlopen(request, timeout=3)
            self.assertFalse((Path(outside_dir) / "should-not-exist.bin").exists())
            self.post("/api/local-output/release", {"sessionId": session_id})

    def test_local_output_rejects_unsafe_paths_and_incomplete_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(ftp_helper, "choose_local_output_folder", return_value=Path(temp_dir)):
                session_id = self.post("/api/local-output/pick", {})["sessionId"]
            bad = Request(self.url + "/api/local-output/file/begin", data=json.dumps({
                "sessionId": session_id, "segments": ["..", "outside.bin"], "size": 1
            }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(Exception):
                urlopen(bad, timeout=3)
            begin = self.post("/api/local-output/file/begin", {
                "sessionId": session_id, "segments": ["partial.bin"], "size": 3
            })
            self.post_raw("/api/local-output/file/chunk?id=" + begin["id"], b"x")
            incomplete = Request(self.url + "/api/local-output/file/finish", data=json.dumps({"id": begin["id"]}).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(Exception):
                urlopen(incomplete, timeout=3)
            self.post("/api/local-output/file/abort", {"id": begin["id"]})
            self.assertFalse((Path(temp_dir) / "partial.bin").exists())
            self.post("/api/local-output/release", {"sessionId": session_id})

    def test_drag_export_stages_and_serves_exact_file_bytes_without_auth_header(self):
        payload = b"Aurora launch settings" + bytes([13, 10]) + b"DashPath = Hdd1:/" + bytes([0, 255])
        begun = self.post("/api/drag-export/begin", {"name": "launch.ini", "size": len(payload)})
        ident = begun["id"]
        try:
            split = len(payload) // 2
            self.post_raw("/api/drag-export/chunk?id=" + ident, payload[:split])
            self.post_raw("/api/drag-export/chunk?id=" + ident, payload[split:])
            ready = self.post("/api/drag-export/finish", {"id": ident})
            self.assertIn("expiresIn", ready)
            head = Request(self.url + ready["url"], method="HEAD")
            with urlopen(head, timeout=3) as response:
                self.assertEqual(response.headers["Content-Length"], str(len(payload)))
                self.assertEqual(response.read(), b"")
            request = Request(self.url + ready["url"], method="GET")
            with urlopen(request, timeout=3) as response:
                self.assertEqual(response.read(), payload)
                self.assertEqual(response.headers["Content-Length"], str(len(payload)))
                self.assertIn('filename="launch.ini"', response.headers["Content-Disposition"])
        finally:
            self.post("/api/drag-export/abort", {"id": ident})

    def test_drag_export_rejects_files_over_size_limit(self):
        request = Request(self.url + "/api/drag-export/begin", data=json.dumps({
            "name": "too-big.bin", "size": ftp_helper.DRAG_EXPORT_MAX_BYTES + 1
        }).encode(), method="POST", headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
        with self.assertRaises(Exception):
            urlopen(request, timeout=3)

    def test_delete_route_refuses_root_and_invalid_path(self):
        for payload in ({"segments": []}, {"segments": ["..", "Saves"]}):
            request = Request(self.url + "/api/fs/delete", data=json.dumps(payload).encode(), method="POST",
                              headers={"Content-Type": "application/json", "X-Nebula-Token": ftp_helper.TOKEN})
            with self.assertRaises(Exception):
                urlopen(request, timeout=3)


if __name__ == "__main__":
    unittest.main()
