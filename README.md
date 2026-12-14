# HY370 Plotter Sender

Standalone Windows desktop tool for previewing `.plt` cut files and streaming them directly to an **HY370** flatbed / sheet cutter over WiFi (TCP port `8080`).

## Features

- **Zero external dependencies** — built entirely on the Python 3 standard library (`tkinter` + native Win32 `ctypes`).
- **Drag & Drop & Context Menu** — drop one or more `.plt` files (or an entire folder) anywhere onto the window, or drag a `.plt` file directly onto `HY370_Sender.exe` / `Launch_HY370_Sender.bat`. Right-click any listed `.plt` file for **Open Folder Location**, **Copy Full Path**, **Send to HY370**, or **Remove from Dropped List**.
- **Interactive `.plt` Preview** — parses both **HY370 DMPL** (`FSIZE`, `CMD:32`, `TB26`, `P0`/`P1`, `U`/`D`) and **standard HPGL** (`PU`, `PD`, `PA`, `PR`, `SP`) files:
  - Paper sheet boundary, mark-to-mark frame, and 4 corner registration marks
  - Color-coded tool paths (`P0` green dashed creases, `P1` blue cuts, additional tools in distinct colors)
  - Optional pen-up travel moves (**Travel**), 90° feed view (**Feed 90°**), and registration mark overlay (**Marks**)
  - Mouse-wheel zoom, click-and-drag pan, double-click or **Fit** to reset, live `X / Y` mm cursor readout, and path / cut-length / pass statistics
- **Persistent Settings** — saves plotter IP, port, watched folder, pinned/dropped files, window size, and preview toggles in `hy370_sender_config.json`.

## Quick Start

### Option 1: Standalone Windows `.exe` (No Python required)
Download `HY370_Sender.exe` from the [Releases](../../releases) page and double-click to run.

### Option 2: Run from Source (Python 3.10+ on Windows)
```bat
Launch_HY370_Sender.bat
```
Or launch `hy370_sender.pyw` directly with `pythonw`.

## Usage

1. Enter your HY370 IP address (default `192.168.1.200`) and port (`8080`), then verify the status indicator shows **`● Online`**.
2. Drag and drop `.plt` files or folders anywhere onto the window — or click **Browse .plt…** / **Folder…** to watch a directory.
3. Inspect the cut and crease paths in the live preview pane on the right.
4. Click **▶ SEND TO HY370** and confirm to stream the file over TCP.

## Build the Standalone `.exe`

Run `build_exe.bat` (installs PyInstaller if needed and outputs `dist\HY370_Sender.exe`):

```bat
build_exe.bat
```

## License

[MIT](LICENSE)
