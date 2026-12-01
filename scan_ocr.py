#!/usr/bin/env python3
"""Watch a folder for new PDFs and OCR them with ocrmypdf.

New files are queued, waited on until their size stops changing (so a
half-written scan is never picked up), then OCR'd one at a time into an
output folder. Originals are left untouched unless --archive is given.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

log = logging.getLogger("scan-ocr")

# ocrmypdf exit codes we care about
EXIT_OK = 0
EXIT_ALREADY_HAS_TEXT = 6
EXIT_ENCRYPTED = 8  # actually 8 = other error; 15 = encrypted in some versions


def is_candidate(path: Path) -> bool:
    if path.suffix.lower() != ".pdf":
        return False
    name = path.name
    if name.startswith(".") or name.startswith("~"):
        return False
    return True


def wait_until_stable(path: Path, settle: float, timeout: float) -> bool:
    """Return True once size+mtime have been unchanged for `settle` seconds."""
    deadline = time.monotonic() + timeout
    last = None
    stable_since = None
    while time.monotonic() < deadline:
        try:
            st = path.stat()
        except FileNotFoundError:
            return False
        current = (st.st_size, st.st_mtime_ns)
        now = time.monotonic()
        if current != last:
            last = current
            stable_since = now
        elif stable_since is not None and now - stable_since >= settle:
            return True
        time.sleep(0.5)
    return False


class OcrWorker(threading.Thread):
    """Single worker so ocrmypdf runs never overlap."""

    def __init__(self, cfg: argparse.Namespace) -> None:
        super().__init__(daemon=True, name="ocr-worker")
        self.cfg = cfg
        self.queue: queue.Queue[Path] = queue.Queue()
        self._stop = threading.Event()

    def submit(self, path: Path) -> None:
        self.queue.put(path)

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                path = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process(path)
            except Exception:
                log.exception("unexpected error while processing %s", path)
            finally:
                self.queue.task_done()

    def build_command(self, src: Path, dst: Path) -> list[str]:
        cfg = self.cfg
        cmd = [
            cfg.ocrmypdf,
            "--language", cfg.language,
            "--output-type", cfg.output_type,
            "--optimize", str(cfg.optimize),
            "--jobs", str(cfg.jobs),
        ]
        if cfg.deskew:
            cmd.append("--deskew")
        if cfg.rotate_pages:
            cmd.append("--rotate-pages")
        if cfg.clean:
            cmd.append("--clean")
        cmd.extend(cfg.extra_args)
        cmd.extend([str(src), str(dst)])
        return cmd

    def process(self, src: Path) -> None:
        cfg = self.cfg
        if not src.exists():
            log.warning("vanished before processing: %s", src)
            return

        dst = cfg.outdir / src.name
        if dst.exists() and not cfg.overwrite:
            log.info("skip (output exists): %s", src.name)
            return

        if not wait_until_stable(src, cfg.settle, cfg.settle_timeout):
            log.warning("file never settled, giving up: %s", src)
            return

        cfg.outdir.mkdir(parents=True, exist_ok=True)
        tmp = cfg.outdir / (src.stem + ".part.pdf")
        cmd = self.build_command(src, tmp)

        log.info("OCR start: %s", src.name)
        started = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.monotonic() - started

        if proc.returncode == EXIT_OK:
            tmp.replace(dst)
            log.info("OCR done in %.1fs: %s -> %s", elapsed, src.name, dst)
            self._post_success(src)
            return

        tmp.unlink(missing_ok=True)

        if proc.returncode == EXIT_ALREADY_HAS_TEXT:
            log.info("already has a text layer, copying as-is: %s", src.name)
            shutil.copy2(src, dst)
            self._post_success(src)
            return

        log.error(
            "ocrmypdf failed (exit %s) on %s\n%s",
            proc.returncode,
            src.name,
            (proc.stderr or proc.stdout).strip()[-2000:],
        )

    def _post_success(self, src: Path) -> None:
        if self.cfg.archive:
            self.cfg.archive.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(src), str(self.cfg.archive / src.name))
                log.info("archived original: %s", src.name)
            except OSError:
                log.exception("could not archive %s", src)


class PdfHandler(FileSystemEventHandler):
    def __init__(self, worker: OcrWorker, cfg: argparse.Namespace) -> None:
        self.worker = worker
        self.cfg = cfg

    def _maybe_submit(self, raw_path: str) -> None:
        path = Path(raw_path)
        if not is_candidate(path):
            return
        # never re-ingest our own output folder
        try:
            path.resolve().relative_to(self.cfg.outdir.resolve())
            return
        except ValueError:
            pass
        log.info("new file detected: %s", path.name)
        self.worker.submit(path)

    def on_created(self, event) -> None:
        if not event.is_directory:
            self._maybe_submit(event.src_path)

    def on_moved(self, event) -> None:
        if not event.is_directory:
            self._maybe_submit(event.dest_path)


def setup_logging(logfile: Path, verbose: bool) -> None:
    logfile.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)

    fh = logging.handlers.RotatingFileHandler(
        logfile, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--watch", type=Path, default=Path.home() / "scan",
                   help="folder to watch (default: ~/scan)")
    p.add_argument("--outdir", type=Path, default=None,
                   help="output folder (default: <watch>/outputs)")
    p.add_argument("--archive", type=Path, default=None,
                   help="move originals here after a successful OCR")
    p.add_argument("--language", default="fra", help="tesseract language (default: fra)")
    p.add_argument("--output-type", default="pdf",
                   choices=["pdf", "pdfa", "pdfa-1", "pdfa-2", "pdfa-3", "none"],
                   help="ocrmypdf --output-type (default: pdf)")
    p.add_argument("--optimize", type=int, default=1, choices=[0, 1, 2, 3],
                   help="ocrmypdf --optimize level (default: 1)")
    p.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1),
                   help="ocrmypdf --jobs (default: min(4, cpus))")
    p.add_argument("--deskew", action="store_true", default=True)
    p.add_argument("--no-deskew", dest="deskew", action="store_false")
    p.add_argument("--rotate-pages", action="store_true", default=True)
    p.add_argument("--no-rotate-pages", dest="rotate_pages", action="store_false")
    p.add_argument("--clean", action="store_true", default=False,
                   help="pass --clean (slower, removes scanner noise)")
    p.add_argument("--extra-args", default="",
                   help="extra ocrmypdf arguments, space separated")
    p.add_argument("--settle", type=float, default=5.0,
                   help="seconds the file size must stay unchanged (default: 5)")
    p.add_argument("--settle-timeout", type=float, default=300.0,
                   help="max seconds to wait for a file to settle (default: 300)")
    p.add_argument("--overwrite", action="store_true",
                   help="re-OCR even if the output file already exists")
    p.add_argument("--scan-existing", action="store_true",
                   help="queue PDFs already present in the watch folder at startup")
    p.add_argument("--once", action="store_true",
                   help="process --scan-existing files then exit (no watching)")
    p.add_argument("--ocrmypdf", default=shutil.which("ocrmypdf") or "ocrmypdf")
    p.add_argument("--logfile", type=Path,
                   default=Path.home() / ".local/share/scan-ocr-watchdog/scan-ocr.log")
    p.add_argument("-v", "--verbose", action="store_true")
    cfg = p.parse_args(argv)

    cfg.watch = cfg.watch.expanduser()
    cfg.outdir = (cfg.outdir or cfg.watch / "outputs").expanduser()
    if cfg.archive:
        cfg.archive = cfg.archive.expanduser()
    cfg.logfile = cfg.logfile.expanduser()
    cfg.extra_args = cfg.extra_args.split() if cfg.extra_args else []
    return cfg


def main(argv: list[str] | None = None) -> int:
    cfg = parse_args(argv)
    setup_logging(cfg.logfile, cfg.verbose)

    if not cfg.watch.is_dir():
        log.error("watch folder does not exist: %s", cfg.watch)
        return 2
    if not shutil.which(cfg.ocrmypdf) and not Path(cfg.ocrmypdf).exists():
        log.error("ocrmypdf not found: %s", cfg.ocrmypdf)
        return 2

    cfg.outdir.mkdir(parents=True, exist_ok=True)
    log.info("watching %s -> %s (lang=%s)", cfg.watch, cfg.outdir, cfg.language)

    worker = OcrWorker(cfg)
    worker.start()

    if cfg.scan_existing or cfg.once:
        existing = sorted(
            p for p in cfg.watch.iterdir() if p.is_file() and is_candidate(p)
        )
        log.info("queueing %d existing file(s)", len(existing))
        for p in existing:
            worker.submit(p)

    if cfg.once:
        worker.queue.join()
        worker.stop()
        return 0

    observer = Observer()
    observer.schedule(PdfHandler(worker, cfg), str(cfg.watch), recursive=False)
    observer.start()

    stop = threading.Event()

    def _shutdown(signum, _frame):
        log.info("signal %s received, shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        while not stop.is_set():
            stop.wait(1.0)
    finally:
        observer.stop()
        observer.join()
        worker.stop()
        worker.queue.join()
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
