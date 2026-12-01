# scan-ocr-watchdog

Watches `~/scan` for new PDFs and OCRs them with `ocrmypdf`.
Runs as a systemd user service.

The OCR language defaults to **French** (`fra`) and is configurable — see
[OCR language](#ocr-language).

## Layout

| Piece | Path |
|---|---|
| Project (this repo) | `~/workspace/scan-ocr-watchdog` |
| Watcher script | `scan_ocr.py` |
| Python venv (watchdog 7.1.1) | `venv/` |
| systemd user service | `~/.config/systemd/user/scan-ocr.service` |
| Log | `~/.local/share/scan-ocr-watchdog/scan-ocr.log` |

`~/.local/share/scan-ocr-watchdog` is a symlink to the repo, so the service
keeps working wherever you clone the project.

Watches `~/scan` (non-recursive) and writes OCR'd PDFs to `~/scan/outputs/`
with the same filename. Originals are left in place.

## Behaviour

- **Waits for the file to settle** — size and mtime must be unchanged for 5 s,
  so a scan still being written is never picked up half-finished.
- **One job at a time** — a single worker thread, so ocrmypdf runs never overlap.
- **Writes to `.part.pdf` then renames** — you never see a truncated output file.
- **Exit code 6 (already has text)** → the file is copied as-is instead of failing.
- **Exit code 8 (encrypted)** and other errors are logged with the ocrmypdf
  stderr tail; the original stays put so you can retry.
- **Ignores** `outputs/`, dotfiles, and non-PDFs.

## OCR language

The language is set with `--language` (default `fra`) and passed straight to
`ocrmypdf --language`, i.e. to Tesseract. It is **not** hardcoded, so you can
change it without touching the script.

```bash
# single language (the default)
--language fra

# several languages at once, joined with '+'
--language fra+eng

# German
--language deu
```

Available languages are whatever Tesseract has installed:

```bash
tesseract --list-langs
```

On Debian/Ubuntu, install more with `sudo apt install tesseract-ocr-<lang>`
(e.g. `tesseract-ocr-deu`, `tesseract-ocr-eng`). The `osd` entry in that list
is orientation/script detection, not a text language.

To change the language used by the service, edit the `ExecStart` line in
`~/.config/systemd/user/scan-ocr.service`:

```ini
ExecStart=%h/.local/share/scan-ocr-watchdog/venv/bin/python %h/.local/share/scan-ocr-watchdog/scan_ocr.py --watch %h/scan --outdir %h/scan/outputs --language fra+eng
```

then reload and restart:

```bash
systemctl --user daemon-reload
systemctl --user restart scan-ocr
```

## Commands

```bash
systemctl --user status scan-ocr      # state
journalctl --user -u scan-ocr -f      # live log
tail -f ~/.local/share/scan-ocr-watchdog/scan-ocr.log
systemctl --user restart scan-ocr
systemctl --user disable --now scan-ocr
```

## Options

```bash
# OCR the PDFs already sitting in ~/scan, then exit
~/.local/share/scan-ocr-watchdog/venv/bin/python ~/.local/share/scan-ocr-watchdog/scan_ocr.py --scan-existing --once

# move originals to ~/scan/done after success
... --archive ~/scan/done

# PDF/A for long-term archiving, plus noise cleanup
... --output-type pdfa-2 --clean

# re-OCR files whose output already exists
... --overwrite

# OCR in another language (or several)
... --language deu
... --language fra+eng
```

Full list: `... scan_ocr.py --help`

## Notes

1. **`--rotate-pages` and `--deskew` are on by default** — good for scans, but
   they add a few seconds per page. Disable with `--no-rotate-pages` /
   `--no-deskew` if you want speed.
2. **`photos a classer/` is not watched** (non-recursive). To include
   subfolders, switch the observer to `recursive=True` and make sure
   `outputs/` stays excluded.
3. The service is `enabled`, so it starts at login. To run it without being
   logged in: `loginctl enable-linger jon`.

## Changing the configuration

Edit the `ExecStart` line in `~/.config/systemd/user/scan-ocr.service`, then:

```bash
systemctl --user daemon-reload
systemctl --user restart scan-ocr
```
