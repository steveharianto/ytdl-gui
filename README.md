# ytdl

A lightweight Windows desktop wrapper for `yt-dlp`.

- Download up to **3 videos at once** with live titles, thumbnails, %, MB progress, `MB/s` speed, and ETA.
- **MP4 (Max 1080p, H.264/AAC)** saves to `.\videos`, **MP3 (192 kbps)** saves to `.\audio`.
- Names files `Channel - Title` and embeds the video thumbnail directly into the file.
- Stages downloads in a temp folder so cancelled or failed jobs leave zero residue.
- Multi-line paste (`Paste` or `Ctrl+V`) queues multiple URLs; click a finished thumbnail to play.

## Requirements

- Windows 10/11
- [FFmpeg](https://ffmpeg.org/) in `PATH`
- Python 3.10+ (only to run from source or build)

## Run from source

```powershell
pip install -r requirements.txt
python ytdl.py
```

## Build `.exe`

```powershell
pip install pyinstaller
.\build.ps1
```

Outputs a standalone executable at `release\ytdl.exe` (temp build files are cleaned up automatically).

## Releases

Attach `release\ytdl.exe` to a GitHub Release so users can download and run it without installing Python.

## License

[MIT](LICENSE)
