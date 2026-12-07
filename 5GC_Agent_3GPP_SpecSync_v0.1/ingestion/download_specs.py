"""Download versioned 3GPP specifications; Python 3.10+, standard library only."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

ARCHIVE = "https://www.3gpp.org/ftp/Specs/archive"
CORE_SPECS = ("23.501", "23.502", "24.501", "33.501", "38.413", "29.500", "29.502", "29.244")
MAX_ARCHIVE = 256 * 1024**2
MAX_EXTRACT = 1024**3
CHUNK = 128 * 1024


class DownloadError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def spec_dir(spec: str) -> str:
    if not re.fullmatch(r"\d{2}\.\d{3}", spec):
        raise ValueError(f"Unsupported specification ID: {spec!r}; use e.g. 23.502")
    return f"{ARCHIVE}/{spec[:2]}_series/{spec}/"


def official_url(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    return (p.scheme == "https" and p.netloc.lower() in {"www.3gpp.org", "3gpp.org"}
            and p.path.lower().startswith("/ftp/specs/archive/") and not p.fragment)


class OfficialRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not official_url(newurl):
            raise DownloadError(f"Refusing non-archive redirect: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ArchiveClient:
    def __init__(self, timeout: float = 30, retries: int = 3):
        self.timeout = timeout
        self.retries = retries
        self.opener = urllib.request.build_opener(OfficialRedirect())

    def open(self, url: str, headers: dict | None = None):
        if not official_url(url):
            raise DownloadError(f"Not an official archive URL: {url}")
        req = urllib.request.Request(url, headers={
            "User-Agent": "5GC-TR-Agent-SpecSync/0.1",
            "Accept-Encoding": "identity", **(headers or {})
        })
        return self.opener.open(req, timeout=self.timeout)

    def retry(self, fn):
        for attempt in range(self.retries + 1):
            try:
                return fn()
            except urllib.error.HTTPError as exc:
                if exc.code not in (408, 416, 429, 500, 502, 503, 504):
                    raise
                retry_after = exc.headers.get("Retry-After", "")
                exc.close()
                if attempt >= self.retries:
                    raise
                delay = min(60, int(retry_after)) if retry_after.isdigit() else min(30, 2 ** attempt)
            except (OSError, http.client.HTTPException, DownloadError) as exc:
                if attempt >= self.retries:
                    raise
                delay = min(30, 2 ** attempt)
            print(f"Retry {attempt + 1}/{self.retries} in {delay}s", file=sys.stderr)
            time.sleep(delay)

    def listing(self, spec: str) -> str:
        def fetch():
            with self.open(spec_dir(spec)) as response:
                data = response.read(4 * 1024**2 + 1)
                if len(data) > 4 * 1024**2:
                    raise DownloadError("Directory response too large")
                return data.decode("utf-8", errors="replace")
        return self.retry(fetch)


@dataclass(frozen=True)
class SpecVersion:
    spec_id: str
    version: str
    filename: str
    source_url: str

    @property
    def numbers(self):
        return tuple(map(int, self.version.split(".")))

    @property
    def release(self):
        return self.numbers[0]

    def validate(self):
        spec_dir(self.spec_id)
        if not re.fullmatch(r"\d+\.\d+\.\d+", self.version):
            raise ValueError("Invalid version")
        code = "".join("0123456789abcdefghijklmnopqrstuvwxyz"[n] for n in self.numbers)
        if self.filename != self.spec_id.replace(".", "") + "-" + code + ".zip":
            raise ValueError("Version/filename mismatch")
        if self.source_url != spec_dir(self.spec_id) + self.filename:
            raise ValueError("URL does not match official archive entry")


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


def parse_listing(spec: str, html: str) -> list[SpecVersion]:
    directory = spec_dir(spec)
    parser = Links()
    parser.feed(html)
    versions = {}
    pattern = re.compile(rf"{spec.replace('.', '')}-([0-9a-z]{{3}})\.zip", re.I)
    for href in parser.hrefs:
        url = urllib.parse.urljoin(directory, href)
        p = urllib.parse.urlsplit(url)
        filename = urllib.parse.unquote(PurePosixPath(p.path).name).lower()
        match = pattern.fullmatch(filename)
        if (not match or not official_url(url) or
                p.path.rsplit("/", 1)[0].lower() != urllib.parse.urlsplit(directory).path.rstrip("/").lower()):
            continue
        version = ".".join(str(int(c, 36)) for c in match.group(1).lower())
        entry = SpecVersion(spec, version, filename, directory + filename)
        versions[version] = entry
    if not versions:
        raise DownloadError(f"No supported ZIP versions found for {spec}; listing format/access may have changed")
    return sorted(versions.values(), key=lambda v: v.numbers)


def select_version(versions: list[SpecVersion], release: int | None, version: str | None = None):
    matches = [v for v in versions if (release is None or v.release == release)
               and (version is None or v.version == version)]
    if not matches:
        raise DownloadError(f"No matching release={release}, version={version}")
    return matches[-1]


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def validator(headers):
    etag = headers.get("ETag")
    if etag and not etag.startswith("W/"):
        return etag
    return headers.get("Last-Modified")


def stream_download(client: ArchiveClient, entry: SpecVersion, target: Path):
    """Resume only with an origin validator; restart if Range is ignored."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".zip.part")
    meta = part.with_suffix(".part.json")

    def reset():
        part.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)

    def transfer():
        state = load_json(meta, {})
        offset = part.stat().st_size if part.exists() else 0
        resume = 0 < offset < MAX_ARCHIVE and state.get("url") == entry.source_url and state.get("validator")
        if not resume:
            reset()
            offset = 0
        headers = {"Range": f"bytes={offset}-", "If-Range": state["validator"]} if resume else {}
        try:
            response = client.open(entry.source_url, headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                reset()
            raise
        with response:
            status = response.status
            if status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if (not resume or not match or int(match[1]) != offset
                        or int(match[2]) != int(match[3]) - 1
                        or validator(response.headers) != state["validator"]):
                    reset()
                    raise DownloadError("Invalid or changed partial response; restarting")
                total = int(match[3])
            elif status == 200:
                offset = 0
                length = response.headers.get("Content-Length")
                total = int(length) if length and length.isdigit() else None
                reset()
            else:
                raise DownloadError(f"Unexpected HTTP status: {status}")
            if total is not None and total > MAX_ARCHIVE:
                raise DownloadError("Archive exceeds configured byte limit")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                reset()
                raise DownloadError("Unexpected transfer encoding")
            write_json(meta, {"url": entry.source_url, "validator": validator(response.headers)})
            count = offset
            last_report = 0.0
            with part.open("ab" if offset else "wb") as f:
                while block := response.read(CHUNK):
                    count += len(block)
                    if count > MAX_ARCHIVE:
                        raise DownloadError("Archive exceeds byte limit")
                    f.write(block)
                    if time.monotonic() - last_report >= 0.5:
                        progress = f"{100*count/total:.1f}%" if total else f"{count / 1024**2:.1f} MiB"
                        print(f"\r{entry.filename}: {progress}", end="", file=sys.stderr, flush=True)
                        last_report = time.monotonic()
                f.flush()
                os.fsync(f.fileno())
            print(file=sys.stderr)
            if total is not None and count != total:
                raise DownloadError(f"Incomplete transfer: {count}/{total}")
        if not zipfile.is_zipfile(part):
            reset()
            raise DownloadError("Response is not a ZIP archive")
        # ZIP CRC and exact extraction integrity are checked before publishing the manifest.
        try:
            validate_archive(part)
        except (zipfile.BadZipFile, DownloadError):
            reset()
            raise
        part.replace(target)
        meta.unlink(missing_ok=True)

    client.retry(transfer)
    return sha256(target)


def safe_member(name: str) -> tuple[str, ...]:
    if "\\" in name or "\x00" in name:
        raise DownloadError(f"Unsafe ZIP path: {name!r}")
    parts = name.rstrip("/").split("/")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if any(not p or p in (".", "..") or p[-1] in " ."
           or any(ord(c) < 32 or c in '<>:"|?*' for c in p)
           or p.split(".")[0].upper() in reserved for p in parts):
        raise DownloadError(f"Unsafe ZIP path: {name!r}")
    return tuple(parts)


def checked_members(zf):
    infos = zf.infolist()
    if len(infos) > 5000 or sum(i.file_size for i in infos) > MAX_EXTRACT:
        raise DownloadError("ZIP exceeds member count or expanded size limit")
    seen = set()
    for info in infos:
        parts = safe_member(info.orig_filename)
        if info.flag_bits & 1:
            raise DownloadError("Encrypted ZIP members are unsupported")
        key = "/".join(parts).casefold()
        mode = stat.S_IFMT(info.external_attr >> 16)
        if key in seen or mode not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise DownloadError(f"Duplicate or special ZIP entry: {info.filename}")
        seen.add(key)
        yield info, parts


def validate_archive(path: Path):
    with zipfile.ZipFile(path) as zf:
        list(checked_members(zf))
        bad = zf.testzip()
        if bad is not None:
            raise DownloadError(f"ZIP CRC failed: {bad}")


def extracted_ok(directory: Path, files: list[dict]) -> bool:
    if not directory.is_dir() or directory.is_symlink():
        return False
    actual = {}
    for p in directory.rglob("*"):
        if p.is_symlink():
            return False
        if p.is_file():
            actual[p.relative_to(directory).as_posix()] = (p.stat().st_size, sha256(p))
    return actual == {f["path"]: (f["bytes"], f["sha256"]) for f in files}


def extract_zip(archive: Path, dest: Path) -> list[dict]:
    # Staging is private and inside the same parent, for a rename commit.
    with tempfile.TemporaryDirectory(prefix=".extract-", dir=dest.parent) as tmp:
        staging = Path(tmp) / "payload"
        staging.mkdir()
        files = []
        with zipfile.ZipFile(archive) as zf:
            members = list(checked_members(zf))
            for info, parts in members:
                path = staging.joinpath(*parts)
                if info.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, path.open("xb") as out:
                    shutil.copyfileobj(src, out, CHUNK)
                files.append({"path": path.relative_to(staging).as_posix(),
                              "bytes": path.stat().st_size, "sha256": sha256(path)})
        if not files:
            raise DownloadError("Empty archive")
        if dest.exists():
            if extracted_ok(dest, files):
                return files
            quarantine = dest.with_name(dest.name + ".corrupt-" + str(time.time_ns()))
            dest.rename(quarantine)
            print(f"Previous extraction quarantined: {quarantine}", file=sys.stderr)
        staging.rename(dest)
    return files


def manifest_path(root: Path) -> Path:
    return root / "data" / "manifests" / "3gpp_specs.json"


def download(client: ArchiveClient, root: Path, entry: SpecVersion) -> dict:
    entry.validate()
    vdir = root / "data" / "raw" / "3gpp" / entry.spec_id / entry.version
    vdir.mkdir(parents=True, exist_ok=True)
    target = vdir / entry.filename
    dest = vdir / "extracted"
    mp = manifest_path(root)
    manifest = load_json(mp, {"schema_version": 1, "specifications": {}})
    key = entry.spec_id + "@" + entry.version
    previous = manifest["specifications"].get(key, {})
    usable = (target.is_file() and previous.get("sha256") and
              previous.get("source_url") == entry.source_url and sha256(target) == previous["sha256"])
    if usable and previous.get("status") == "complete" and extracted_ok(dest, previous.get("files", [])):
        print(f"SKIP verified {key}", file=sys.stderr)
        return previous
    digest = previous["sha256"] if usable else stream_download(client, entry, target)
    record = {**asdict(entry), "release": entry.release, "sha256": digest,
              "archive_bytes": target.stat().st_size, "archive_path": target.relative_to(root).as_posix(),
              "extracted_path": dest.relative_to(root).as_posix(),
              "downloaded_at": previous.get("downloaded_at", now()) if usable else now(),
              "status": "downloaded"}
    manifest["specifications"][key] = record
    write_json(mp, manifest)
    record["files"] = extract_zip(target, dest)
    record["status"] = "complete"
    record["extracted_at"] = now()
    manifest["specifications"][key] = record
    write_json(mp, manifest)
    print(f"OK {key}: {record['archive_bytes']} bytes, {len(record['files'])} files", file=sys.stderr)
    return record


def verify(root: Path) -> int:
    manifest = load_json(manifest_path(root), {"specifications": {}})
    records = manifest["specifications"]
    errors = 0
    for key, row in sorted(records.items()):
        try:
            target = root / row["archive_path"]
            ok = (row["status"] == "complete" and target.is_file() and
                  sha256(target) == row["sha256"] and
                  extracted_ok(root / row["extracted_path"], row["files"]))
        except (OSError, KeyError):
            ok = False
        print(f"{'PASS' if ok else 'FAIL'} {key}")
        errors += not ok
    if not records:
        print("No downloaded specifications", file=sys.stderr)
        return 1
    return int(bool(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--retries", type=int, default=3)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "plan", "download"):
        command = sub.add_parser(name)
        command.add_argument("--spec", nargs="+", default=list(CORE_SPECS))
        command.add_argument("--release", type=int)
        command.add_argument("--version")
        if name == "plan":
            command.add_argument("--output", type=Path, required=True)
        if name == "download":
            command.add_argument("--plan", type=Path)
    sub.add_parser("verify")
    args = parser.parse_args(argv)
    if args.timeout <= 0 or args.retries < 0:
        parser.error("timeout must be positive; retries must be non-negative")
    root = args.root.resolve()
    client = ArchiveClient(args.timeout, args.retries)
    try:
        if args.command == "verify":
            return verify(root)
        if args.command == "download" and args.plan:
            entries = [SpecVersion(**v) for v in load_json(args.plan)["versions"]]
        else:
            if args.command != "list" and args.release is None and not args.version:
                parser.error("Pin --release or --version; do not silently mix releases")
            if args.version and len(args.spec) != 1:
                parser.error("--version requires exactly one --spec")
            entries = []
            for spec in dict.fromkeys(args.spec):
                versions = parse_listing(spec, client.listing(spec))
                if args.command == "list":
                    for v in versions:
                        if (args.release is None or v.release == args.release) and (not args.version or v.version == args.version):
                            print(f"{v.spec_id} {v.version:>8}  {v.source_url}")
                else:
                    entries.append(select_version(versions, args.release, args.version))
            if args.command == "list":
                return 0
        for entry in entries:
            entry.validate()
        if args.command == "plan":
            write_json(args.output, {"created_at": now(), "versions": [asdict(v) for v in entries]})
            print(f"Plan written: {args.output}")
            return 0
        failures = 0
        for entry in entries:
            try:
                download(client, root, entry)
            except (OSError, DownloadError, ValueError, zipfile.BadZipFile, http.client.HTTPException) as exc:
                failures += 1
                print(f"FAIL {entry.spec_id}@{entry.version}: {exc}", file=sys.stderr)
        return int(bool(failures))
    except (OSError, DownloadError, ValueError, KeyError, http.client.HTTPException) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
