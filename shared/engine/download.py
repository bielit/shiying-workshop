import hashlib
import http.client
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from email.message import Message
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import unquote
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from .errors import MediaError, describe
from .file_types import FILE_GROUPS, MEDIA_SUFFIXES
from .filenames import clean_name
from .policy import check_dash, check_hls, check_metadata, check_mp4
from .transport import NETWORK_TIMEOUT

BLOCK = 65536
MIN_PARALLEL = 1024**2
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
TRANSIENT = {"NETWORK", "SERVER", "RATE_LIMIT"}


def file_extension(name):
    return Path(name).suffix.removeprefix(".").lower()


def _validator(etag, modified):
    """Choose a strong entity tag or a valid HTTP modification date for If-Range."""
    if re.fullmatch(r'"[!#-~\x80-\xff]*"', etag or ""):
        return "ETag", etag
    if modified:
        try:
            if format_datetime(parsedate_to_datetime(modified), usegmt=True) == modified:
                return "Last-Modified", modified
        except (ValueError, OverflowError):
            pass
    return None, None


def file_metadata(res, ranges, total):
    header = res.headers.get("Content-Disposition", "")
    extended = re.search(r"(?:^|;)\s*filename\*\s*=\s*UTF-8'[^']*'([^;]+)", header, re.I)
    message = Message()
    message["Content-Disposition"] = header
    name = unquote(extended[1].strip(), encoding="utf-8") if extended else message.get_filename()
    name = (name or unquote(urlsplit(res.url).path.rsplit("/", 1)[-1])).replace("\\", "/").rsplit("/", 1)[-1]
    name = clean_name(name, fallback="下载文件", replace_hash=False)
    suffix = file_extension(name)
    etag = res.headers.get("ETag")
    modified = res.headers.get("Last-Modified")
    return {
        "filename": name, "extension": suffix, "sizeBytes": total,
        "mime": res.headers.get("Content-Type", "application/octet-stream").split(";", 1)[0].strip()
        or "application/octet-stream",
        "acceptRanges": res.headers.get("Accept-Ranges"), "supportsRange": ranges,
        "supportsMultiThread": bool(ranges and total is not None and total >= MIN_PARALLEL
                                    and _validator(etag, modified)[1]),
        "etag": etag, "lastModified": modified,
        "category": next((group for group, extensions in FILE_GROUPS.items()
                          if suffix in extensions.split()), "其他"),
    }


def request_headers(headers):
    return {k:v for k,v in (headers or {}).items() if k.lower() not in ("range", "if-range")}


def direct_track(fmt):
    return (fmt.get("protocol", "") in ("http", "https", "") and not fmt.get("fragments")
            and not urlsplit(fmt["url"]).path.lower().endswith((".m3u8", ".mpd"))
            and not urlsplit(fmt.get("manifest_url") or "").path.lower().endswith((".m3u8", ".mpd")))


def response_length(res):
    length = res.headers.get("Content-Length", "")
    return int(length) if length.isascii() and length.isdigit() else None


def identity_encoding(res):
    return res.headers.get("Content-Encoding", "identity").strip().lower() == "identity"


def probe_file(url, net, headers=None):
    """Inspect headers with a one-byte range, closing immediately if it is ignored."""
    headers = request_headers(headers)
    try:
        with net.open(url, headers={**headers, "Range": "bytes=0-0"}, timeout=5) as res:
            match = CONTENT_RANGE.fullmatch(res.headers.get("Content-Range", ""))
            if (res.status == 206 and match and (int(match[1]), int(match[2])) == (0, 0)
                    and int(match[3]) > 0 and identity_encoding(res)):
                return file_metadata(res, True, int(match[3]))
            if res.status == 200:
                return file_metadata(res, False, response_length(res))
    except HTTPError as exc:
        if exc.code not in (400, 405, 416, 501):
            raise
    with net.open(url, headers=headers, method="HEAD", timeout=5) as res:
        return file_metadata(res, False, response_length(res))



def media_file(info, head=b""):
    mime, ext = info["mime"].lower(), info["extension"].lower()
    if ext in MEDIA_SUFFIXES or mime.startswith(("audio/", "video/")) or mime in (
            "application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml",
            "application/ogg", "application/vnd.rn-realmedia", "application/x-matroska"):
        return True
    return (head[4:8] in (b"ftyp", b"moov", b"moof", b"mdat")
            or head.startswith((b"\x1aE\xdf\xa3", b"ID3", b"OggS", b"fLaC", b"FLV",
                                b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"))
            or head.startswith(b"RIFF") and head[8:12] in (b"WAVE", b"AVI ")
            or head.startswith(b"FORM") and head[8:12] in (b"AIFF", b"AIFC")
            or head.lstrip(b"\xef\xbb\xbf\t\r\n ").startswith(b"#EXTM3U")
            or b"<MPD" in head[:2048]
            or len(head) >= 377 and head[0] == head[188] == head[376] == 0x47
            or len(head) >= 4 and head[0] == 0xff and head[1] & 0xe0 == 0xe0)


def sample(url, net, headers=None, limit=512 * 1024):
    with net.open(url, headers={**request_headers(headers), "Range": f"bytes=0-{limit-1}"}, timeout=5) as res:
        if not identity_encoding(res):
            raise MediaError("UNSUPPORTED")
        return res.read(limit), res.url


class RangeIgnored(Exception):
    pass



class Control:
    def __init__(self):
        self.event = threading.Event()
        self.reason = "PAUSED"
        self.lock = threading.Lock()
        self.responses = set()

    def stop(self, cancel=False):
        self.reason = "CANCELLED" if cancel else "PAUSED"
        self.event.set()
        with self.lock:
            for response in self.responses:
                response.abort()

    @contextmanager
    def reading(self, response):
        with self.lock:
            self.check()
            self.responses.add(response)
        try:
            yield response
        finally:
            with self.lock:
                self.responses.remove(response)

    def check(self):
        if self.event.is_set():
            raise MediaError(self.reason)


def digest(path, *, stop=None):
    with Path(path).open("rb") as src:
        if stop is None:
            return hashlib.file_digest(src, "sha256").hexdigest()
        checksum = hashlib.sha256()
        while not stop.is_set():
            block = src.read(1024 * 1024)
            if not block:
                return checksum.hexdigest()
            checksum.update(block)
    return None


def file_signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def key(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError,ValueError):
        return {}


def save(path, state):
    temp = path.with_name(uuid.uuid4().hex+".json.tmp")
    with temp.open("x",encoding="utf-8") as dst:
        json.dump(state,dst)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(temp,path)


class Downloader:
    def __init__(self, net, work, control=None, progress=None, checkpoint=None,
                 *, work_budget=None, file_limit=None, admit_file=None):
        self.net, self.root = net, Path(work).resolve()
        self.root.mkdir(parents=True,exist_ok=True)
        self.control = control or Control()
        self.progress = progress or (lambda data: None)
        self.checkpoint = checkpoint or (lambda data: None)
        self.last = 0
        self.work_budget, self.file_limit, self.admit_file = work_budget, file_limit, admit_file
        self.budget_lock = threading.Lock()
        self.used = sum(p.stat().st_size for p in self.root.iterdir() if p.is_file()) if work_budget else 0

    def _space(self, size):
        if self.work_budget is not None:
            with self.budget_lock:
                if self.used + size > self.work_budget:
                    raise MediaError("TEMP_FULL")
                self.used += size

    def _file_size(self, size):
        if self.file_limit is not None and size is not None and size > self.file_limit:
            raise MediaError("FILE_TOO_LARGE")

    def _report(self, count, total, start, initial, force=False, threads=1):
        now = time.monotonic()
        if force or now-self.last >= .25:
            self.last = now
            speed = (count-initial)/max(now-start,.001)
            self.progress({"stage":"download","receivedBytes":count,"totalBytes":total,
                           "threads":threads,"bytesPerSecond":speed,"etaSeconds":(total-count)/speed if total and speed else None,
                           "percent":min(99,int(count*100/total)) if total else None})

    def _file(self, state):
        name = state.get("file","")
        if re.fullmatch(r"[0-9a-f]{32}\.part",name):
            path = self.root/name
            if path.is_file() and not path.is_symlink():
                return path

    def direct(self, url, identity, headers=None, *, reuse=True, threads=1, max_retries=5):
        if threads > 1:
            return self.multi_direct(url, identity, threads, max_retries, headers=headers, media=True)
        return self._single(url, identity, headers, reuse=reuse, media=True)

    def _single(self, url, identity, headers=None, *, reuse=True, media=False, info=None):
        statepath = self.root/(key(identity)+".json")
        state = read_state(statepath)
        old = self._file(state)
        if reuse and old and state.get("sha256") and digest(old)==state["sha256"]:
            self._file_size(old.stat().st_size)
            if self.admit_file:
                with old.open("rb") as content:
                    self.admit_file(info, content.read(4096))
            return {"path":str(old),"sizeBytes":old.stat().st_size,"sha256":state["sha256"]}
        offset = old.stat().st_size if old else 0
        header, validator = _validator(state.get("etag"), state.get("modified") if state.get("total") else None)
        resume = bool(offset and validator and not state.get("sha256"))
        headers = request_headers(headers)
        self.control.check()
        try:
            res = self.net.open(url,headers={**headers,**({"Range":f"bytes={offset}-","If-Range":validator} if resume else {})})
        except HTTPError as exc:
            if not resume or exc.code!=416:
                raise
            resume = False
            res = self.net.open(url,headers=headers)
        if resume and res.status==206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",res.headers.get("Content-Range",""))
            valid = (match and int(match[1])==offset and int(match[2])+1==int(match[3])
                     and (not state.get("total") or int(match[3])==state["total"])
                     and validator == res.headers.get(header))
            if not valid:
                res.close()
                resume = False
                res = self.net.open(url,headers=headers)
        else:
            resume = False
        with res, self.control.reading(res):
            if (resume and res.status!=206) or (not resume and res.status!=200):
                raise MediaError("SOURCE_CHANGED")
            if not identity_encoding(res):
                raise MediaError("UNSUPPORTED")
            offset = offset if resume else 0
            length = response_length(res)
            total = length + offset if length is not None else (int(match[3]) if resume else None)
            self._file_size(total)
            if info is not None and not self._same_representation(res, info, total):
                raise MediaError("SOURCE_CHANGED")
            if resume and total!=int(match[3]):
                raise MediaError("SOURCE_CHANGED")
            path = old if resume else self.root/(uuid.uuid4().hex+".part")
            state = {"file":path.name,"total":total,"etag":res.headers.get("ETag"),
                     "modified":res.headers.get("Last-Modified")}
            count, start = offset, time.monotonic()
            with path.open("ab" if resume else "xb") as dst:
                save(statepath,state)
                try:
                    while True:
                        self.control.check()
                        block = res.read(BLOCK)
                        if not block:
                            break
                        self._file_size(count + len(block))
                        if self.admit_file and not count:
                            self.admit_file(file_metadata(res, False, total), block)
                        if media and not count:
                            check_mp4(block)
                            if block.lstrip().startswith((b"#EXTM3U",b"<?xml",b"<MPD")):
                                raise MediaError("DAMAGED")
                        self._space(len(block))
                        dst.write(block)
                        count += len(block)
                        self._report(count,total,start,offset)
                finally:
                    dst.flush()
                    os.fsync(dst.fileno())
                    self.checkpoint({"stage":"download","file":path.name,"receivedBytes":count})
            self.control.check()
            if (media and not count) or (total is not None and total != count):
                raise MediaError("NETWORK")
        sha = self._verified_hash(path, media)
        result = {"path":str(path),"sizeBytes":count,"sha256":sha}
        save(statepath,{**state,"sha256":result["sha256"]})
        self._report(count,total,start,offset,True,threads=0)
        return result

    def _verified_hash(self, path, media):
        sha = hashlib.sha256()
        with path.open("rb") as src:
            if media:
                magic = src.read(BLOCK).lstrip()
                if magic.removeprefix(b"\xef\xbb\xbf").lstrip().startswith((b"#EXTM3U", b"<?xml", b"<MPD")):
                    raise MediaError("DAMAGED")
                src.seek(0)
                check_mp4(src)
                src.seek(0)
            while block := src.read(BLOCK):
                self.control.check()
                sha.update(block)
        return sha.hexdigest()

    def _same_representation(self, res, info, total):
        header, validator = _validator(info["etag"], info["lastModified"])
        return ((info["sizeBytes"] is None or total is None or total == info["sizeBytes"])
                and (not validator or res.headers.get(header) == validator))

    def _retry(self, run, retries, stop=None):
        for failure in range(retries + 1):
            self.control.check()
            if stop is not None and stop.is_set():
                return
            try:
                return run()
            except Exception as exc:
                self.control.check()
                if failure == retries or describe(exc, "download")["code"] not in TRANSIENT:
                    raise
                self.control.event.wait(min(.25 * 2**failure, 8))

    def multi_direct(self, url, name, threads=8, max_retries=5, *, headers=None, media=False,
                     expected_filename=None, probed=None):
        if not 1 <= threads <= 16 or not 0 <= max_retries <= 10:
            raise MediaError("PARAMETER")
        self.last = 0
        headers = request_headers(headers)
        info = probed if probed is not None else self._retry(lambda: probe_file(url, self.net, headers), max_retries)
        self._file_size(info["sizeBytes"])
        self.control.check()
        if (expected_filename is not None
                and clean_name(expected_filename, fallback="下载文件", replace_hash=False) != info["filename"]):
            raise MediaError("SOURCE_CHANGED")
        identity = key(json.dumps([url, name, media, headers, info["etag"], info["lastModified"],
                                   info["sizeBytes"]], sort_keys=True))
        if threads > 1 and info["supportsMultiThread"] and (
                self.work_budget is None or self.work_budget - self.used >= 2 * info["sizeBytes"]):
            try:
                result = self._parallel(url, identity, headers, info, media, threads, max_retries)
            except RangeIgnored:
                result = None
        else:
            result = None
        if result is None:
            result = self._retry(
                lambda: self._single(url, identity, headers, media=media, info=info), max_retries)
        return {**result, "filename": info["filename"], "mime": info["mime"]}

    def _parallel(self, url, identity, headers, info, media, threads, retries):
        total = info["sizeBytes"]
        _, validator = _validator(info["etag"], info["lastModified"])
        if not validator:
            # A caller may supply cached probe flags. Never join unvalidated parts.
            return None
        statepath = self.root / (key(f"{identity}:parallel:{threads}") + ".json")
        state = read_state(statepath)
        old = self._file(state)
        if old and state.get("sha256") and self._verified_hash(old, media) == state["sha256"]:
            if self.admit_file:
                with old.open("rb") as content:
                    self.admit_file(info, content.read(4096))
            return {"path": str(old), "sizeBytes": old.stat().st_size, "sha256": state["sha256"]}
        prefix = state.get("prefix", "")
        if not re.fullmatch(r"[0-9a-f]{32}", prefix):
            prefix = uuid.uuid4().hex
            save(statepath, {"prefix": prefix})
        paths = [self.root / f"{prefix}.part.{i}" for i in range(threads)]
        received = [0] * threads
        ends = [(i + 1) * total // threads for i in range(threads)]
        starts = [0, *ends[:-1]]
        notes = [p.with_suffix(p.suffix + ".json") for p in paths]
        for i, (path, note) in enumerate(zip(paths, notes)):
            saved = read_state(note).get("receivedBytes", 0)
            if path.is_file() and not path.is_symlink() and 0 <= saved <= ends[i] - starts[i]:
                if path.stat().st_size >= saved:
                    received[i] = saved
        initial = sum(received)
        started = time.monotonic()
        lock = threading.Lock()
        stop = threading.Event()
        active = 0

        def update(i, count, delta=0, force=False):
            nonlocal active
            with lock:
                active += delta
                received[i] = count
                self._report(sum(received), total, started, initial, force, threads=active)

        def part(i):
            path, note, start, end = paths[i], notes[i], starts[i], ends[i]
            if path.is_symlink():
                raise MediaError("DESTINATION")

            def transfer():
                count = received[i]
                if start + count == end:
                    return
                update(i, count, 1, force=True)
                try:
                    request = {**headers, "Range": f"bytes={start + count}-{end - 1}", "If-Range": validator}
                    with self.net.open(url, headers=request, timeout=NETWORK_TIMEOUT) as res, self.control.reading(res):
                        if res.status == 200 and self._same_representation(res, info, response_length(res)):
                            raise RangeIgnored()
                        match = CONTENT_RANGE.fullmatch(res.headers.get("Content-Range", ""))
                        if (res.status != 206 or not match or not identity_encoding(res)
                                or tuple(map(int, match.groups())) != (start + count, end - 1, total)
                                or not self._same_representation(res, info, total)
                                or response_length(res) not in (None, end - start - count)):
                            raise MediaError("SOURCE_CHANGED")
                        with path.open("r+b" if path.exists() else "xb") as dst:
                            dst.truncate(count)
                            dst.seek(count)
                            last_saved = count

                            def persist():
                                dst.flush()
                                os.fsync(dst.fileno())
                                save(note, {"receivedBytes": count})
                                self.checkpoint({"stage": "download", "partIndex": i,
                                                 "partReceivedBytes": count})

                            try:
                                while count < end - start and not stop.is_set():
                                    self.control.check()
                                    block = res.read(min(BLOCK, end - start - count))
                                    if not block:
                                        raise MediaError("NETWORK")
                                    if self.admit_file and i == 0 and count == 0:
                                        self.admit_file(file_metadata(res, True, total), block)
                                    self._space(len(block))
                                    dst.write(block)
                                    count += len(block)
                                    update(i, count)
                                    if count - last_saved >= 4 * MIN_PARALLEL:
                                        persist()
                                        last_saved = count
                            finally:
                                persist()
                finally:
                    update(i, count, -1, force=True)

            self._retry(transfer, retries, stop)

        self._report(initial, total, started, initial, True, threads=0)
        with ThreadPoolExecutor(max_workers=threads, thread_name_prefix="range") as pool:
            futures = [pool.submit(part, i) for i in range(threads)]
            try:
                for future in as_completed(futures):
                    future.result()
            finally:
                stop.set()
        self.control.check()
        output = self.root / (uuid.uuid4().hex + ".part")
        joined = hashlib.sha256()
        with output.open("xb") as dst:
            for i, path in enumerate(paths):
                if path.stat().st_size != ends[i] - starts[i]:
                    raise MediaError("DAMAGED")
                with path.open("rb") as src:
                    if self.admit_file and i == 0:
                        self.admit_file(info, src.read(4096))
                        src.seek(0)
                    while block := src.read(BLOCK):
                        self.control.check()
                        self._space(len(block))
                        dst.write(block)
                        joined.update(block)
            dst.flush()
            os.fsync(dst.fileno())
        sha = self._verified_hash(output, media) if media else joined.hexdigest()
        if output.stat().st_size != total or joined.hexdigest() != sha:
            raise MediaError("DAMAGED")
        save(statepath, {"file": output.name, "sha256": sha})
        for path, note in zip(paths, notes):
            for temporary in (path, note):
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self._report(total, total, started, initial, True, threads=0)
        return {"path": str(output), "sizeBytes": total, "sha256": sha}

    def _join(self, pieces):
        output = self.root/(uuid.uuid4().hex+".part")
        with output.open("xb") as dst:
            for item in pieces:
                with Path(item["path"]).open("rb") as src:
                    while block := src.read(BLOCK):
                        self.control.check()
                        self._space(len(block))
                        dst.write(block)
        with output.open("rb") as src:
            check_mp4(src)
        return {"path":str(output),"sizeBytes":output.stat().st_size,"sha256":digest(output)}

    def hls(self, url, identity, headers=None, depth=0):
        self.control.check()
        if depth>4:
            raise MediaError("DAMAGED")
        raw, base = self.net.small(url,headers=headers)
        text = raw.decode("utf-8-sig")
        check_hls(text)
        lines = [s.strip() for s in text.splitlines() if s.strip()]
        variants = []
        for i,line in enumerate(lines[:-1]):
            if line.startswith("#EXT-X-STREAM-INF:"):
                rate = re.search(r"(?:[:,])BANDWIDTH=(\d+)",line)
                variants.append((int(rate[1]) if rate else 0,urljoin(base,lines[i+1])))
        if variants:
            return self.hls(max(variants)[1],identity,headers,depth+1)
        if "#EXT-X-ENDLIST" not in lines:
            raise MediaError("LIVE")
        if any(s.startswith(("#EXT-X-BYTERANGE","#EXT-X-GAP","#EXT-X-I-FRAMES-ONLY")) or
               s.startswith("#EXT-X-MAP:") and "BYTERANGE=" in s for s in lines):
            raise MediaError("UNSUPPORTED")
        urls = []
        for line in lines:
            if line.startswith("#EXT-X-MAP:"):
                match = re.search(r'(?:[:,])URI="([^"]+)"',line)
                if not match:
                    raise MediaError("DAMAGED")
                urls.append(urljoin(base,match[1]))
            elif not line.startswith("#"):
                urls.append(urljoin(base,line))
        if not urls:
            raise MediaError("NO_MEDIA")
        timeline = key(base+"\n"+text)
        pieces = []
        for i,link in enumerate(urls):
            # A VOD timeline is immutable; signed URL changes invalidate the timeline.
            pieces.append(self.direct(link,f"{identity}:{timeline}:{i}",headers))
            self.checkpoint({"stage":"download","timeline":timeline,"completedSegments":i+1,
                             "segmentHash":pieces[-1]["sha256"]})
        return self._join(pieces)

    def track(self, fmt, identity, threads=1, max_retries=5):
        check_metadata(fmt)
        headers = fmt.get("http_headers")
        proto = fmt.get("protocol","")
        manifest = fmt.get("manifest_url")
        url = fmt["url"]
        if "m3u8" in proto or urlsplit(url).path.lower().endswith(".m3u8"):
            if manifest and manifest!=url:
                master,_ = self.net.small(manifest,headers=headers)
                check_hls(master.decode("utf-8-sig"))
            return self.hls(url,identity,headers)
        if manifest and ("dash" in proto or urlsplit(manifest).path.lower().endswith(".mpd")):
            data,_ = self.net.small(manifest,headers=headers)
            check_dash(data)
        if fmt.get("fragments"):
            if not manifest and "dash" in proto:
                raise MediaError("DAMAGED")
            pieces = []
            for i,frag in enumerate(fmt["fragments"]):
                if frag.get("decrypt_info") or frag.get("key"):
                    raise MediaError("DRM")
                link = urljoin(fmt.get("fragment_base_url") or url,frag.get("url") or frag["path"])
                segment_id = f"{identity}:{i}:{key(link)}"
                pieces.append(self.extractor_fragment(link,segment_id,headers))
                self.checkpoint({"stage":"download","completedSegments":i+1,
                                 "segmentHash":pieces[-1]["sha256"]})
            return self._join(pieces)
        if proto not in ("http","https",""):
            raise MediaError("UNSUPPORTED")
        return self.direct(url,identity,headers,threads=threads,max_retries=max_retries)

    def extractor_fragment(self, url, identity, headers):
        """Use only yt-dlp's HTTP downloader, never its external downloader dispatch."""
        if self.work_budget is not None:
            return self._single(url, identity, headers, media=True)
        from .extract import youtube_dl
        from yt_dlp.downloader.http import HttpFD
        statepath = self.root/(key(identity)+".json")
        state = read_state(statepath)
        old = self._file(state)
        if old and state.get("sha256")==digest(old):
            return {"path":str(old),"sha256":state["sha256"],"sizeBytes":old.stat().st_size}
        self.control.check()
        path = self.root/(uuid.uuid4().hex+".part")
        with youtube_dl(self.net) as ydl:
            fd = HttpFD(ydl,{"nopart":True,"continuedl":False,"retries":0,
                             "quiet":True,"noprogress":True,"xattr_set_filesize":False})
            start = time.monotonic()
            def on_progress(event):
                self.control.check()
                self._report(event.get("downloaded_bytes",0),event.get("total_bytes"),start,0)
            fd.add_progress_hook(on_progress)
            if not fd.real_download(str(path),{"url":url,"http_headers":headers or {},"ctx_id":identity}):
                raise MediaError("NETWORK")
        self.control.check()
        if not path.stat().st_size:
            raise MediaError("DAMAGED")
        with path.open("rb") as src:
            check_mp4(src)
        sha = digest(path)
        save(statepath,{"file":path.name,"sha256":sha})
        return {"path":str(path),"sha256":sha,"sizeBytes":path.stat().st_size}

