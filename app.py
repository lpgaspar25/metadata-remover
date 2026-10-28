#!/usr/bin/env python3
"""
Ferramenta de Metadados — Frontend Web
Remoção e substituição de metadados de fotos e vídeos em massa.
Sem perda de qualidade (copy codec para vídeos, qualidade máxima para fotos).
"""

import os
import sys
import re
import shutil
import random
import string
import subprocess
import json
import uuid
import tempfile
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, request, jsonify, send_file, send_from_directory

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500MB max upload


@app.after_request
def add_headers(response):
    origin = request.headers.get("Origin", "")
    if origin.startswith("chrome-extension://") or origin.startswith("http://localhost"):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    # Disable caching for HTML
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# ─────────────────────────────────────────────
# Google Drive
# ─────────────────────────────────────────────
DRIVE_CREDENTIALS = Path(__file__).parent / "drive_credentials.json"
_drive_service = None


def get_drive_service():
    """Get Google Drive API service (lazy init, uses service account)."""
    global _drive_service
    if _drive_service:
        return _drive_service
    if not DRIVE_CREDENTIALS.exists():
        return None
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        creds = service_account.Credentials.from_service_account_file(
            str(DRIVE_CREDENTIALS),
            scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        _drive_service = build("drive", "v3", credentials=creds)
        return _drive_service
    except Exception as e:
        print(f"[Drive] Erro ao inicializar: {e}")
        return None


def drive_find_or_create_folder(service, folder_name, parent_id=None):
    """Find or create a folder in Google Drive."""
    query = f"name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        query += f" and '{parent_id}' in parents"
    results = service.files().list(q=query, spaces="drive", fields="files(id, name)").execute()
    files = results.get("files", [])
    if files:
        return files[0]["id"]
    # Create
    meta = {"name": folder_name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        meta["parents"] = [parent_id]
    folder = service.files().create(body=meta, fields="id").execute()
    return folder["id"]


def drive_upload_file(service, filepath, folder_id):
    """Upload a single file to Google Drive folder."""
    from googleapiclient.http import MediaFileUpload
    fname = Path(filepath).name
    file_meta = {"name": fname, "parents": [folder_id]}

    ext = Path(filepath).suffix.lower()
    mime_map = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
        ".mkv": "video/x-matroska", ".webm": "video/webm",
    }
    mimetype = mime_map.get(ext, "application/octet-stream")

    media = MediaFileUpload(filepath, mimetype=mimetype, resumable=True)
    uploaded = service.files().create(body=file_meta, media_body=media, fields="id, name, webViewLink").execute()
    # Make viewable by anyone with link
    service.permissions().create(
        fileId=uploaded["id"],
        body={"type": "anyone", "role": "reader"}
    ).execute()
    return {
        "id": uploaded["id"],
        "name": uploaded["name"],
        "link": uploaded.get("webViewLink", f"https://drive.google.com/file/d/{uploaded['id']}/view")
    }


# ─────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────
UPLOAD_DIR = Path(tempfile.gettempdir()) / "metadata_tool_uploads"
OUTPUT_DIR = Path(tempfile.gettempdir()) / "metadata_tool_output"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".tiff", ".tif", ".png", ".heic", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".wmv", ".flv", ".3gp", ".webm"}
PDF_EXTS = {".pdf"}
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
EXIFTOOL = shutil.which("exiftool") or "/opt/homebrew/bin/exiftool"

# Jobs in progress
jobs = {}

# Donor metadata store: donor_id -> filepath
donors = {}

CAMERAS = [
    "Apple iPhone 15 Pro", "Samsung Galaxy S24 Ultra", "Google Pixel 8 Pro",
    "Sony Xperia 1 V", "Xiaomi 14 Ultra", "Canon EOS R5", "Nikon Z9",
    "Sony A7R V", "Fujifilm X-T5", "Olympus OM-1", "Apple iPhone 14",
    "Samsung Galaxy S23", "OnePlus 12", "Huawei P60 Pro"
]
SOFTWARE_LIST = [
    "Adobe Lightroom 7.2", "Apple Photos 9.0", "Google Photos 6.0",
    "Snapseed 2.21", "VSCO 350", "Darkroom 7.1", "Camera+ 2"
]
CITIES = [
    ("São Paulo", -23.5505, -46.6333), ("Rio de Janeiro", -22.9068, -43.1729),
    ("Lisboa", 38.7169, -9.1395), ("Porto", 41.1579, -8.6291),
    ("Paris", 48.8566, 2.3522), ("New York", 40.7128, -74.0060),
    ("Tokyo", 35.6762, 139.6503), ("London", 51.5074, -0.1278),
    ("Berlin", 52.5200, 13.4050), ("Buenos Aires", -34.6037, -58.3816),
    ("Miami", 25.7617, -80.1918), ("Los Angeles", 34.0522, -118.2437),
    ("Dubai", 25.2048, 55.2708), ("Sydney", -33.8688, 151.2093),
    ("Roma", 41.9028, 12.4964), ("Madrid", 40.4168, -3.7038),
]


def random_date():
    start = datetime(2020, 1, 1)
    delta = (datetime(2025, 12, 31) - start).days
    dt = start + timedelta(days=random.randint(0, delta),
                           hours=random.randint(6, 22),
                           minutes=random.randint(0, 59),
                           seconds=random.randint(0, 59))
    return dt.strftime("%Y:%m:%d %H:%M:%S"), dt


def random_gps():
    city = random.choice(CITIES)
    lat = city[1] + random.uniform(-0.05, 0.05)
    lon = city[2] + random.uniform(-0.05, 0.05)
    return lat, lon, city[0]


def decimal_to_dms(val):
    d = int(abs(val))
    m = int((abs(val) - d) * 60)
    s = ((abs(val) - d) * 60 - m) * 60
    return [(d, 1), (m, 1), (int(s * 100), 100)]


def get_file_metadata(filepath):
    """Read current metadata from file."""
    ext = Path(filepath).suffix.lower()
    meta = {"file": Path(filepath).name, "size": os.path.getsize(filepath), "type": "unknown"}

    if ext in IMAGE_EXTS:
        meta["type"] = "image"
        try:
            import piexif
            exif = piexif.load(filepath)
            for ifd in exif:
                if ifd == "thumbnail":
                    continue
                if isinstance(exif[ifd], dict):
                    for tag, val in exif[ifd].items():
                        try:
                            if isinstance(val, bytes):
                                val = val.decode(errors="ignore")
                            elif isinstance(val, tuple) and len(val) == 2:
                                val = f"{val[0]}/{val[1]}"
                            meta[f"{ifd}_{tag}"] = str(val)[:100]
                        except Exception:
                            pass
        except Exception:
            pass
        try:
            from PIL import Image
            img = Image.open(filepath)
            meta["dimensions"] = f"{img.width}x{img.height}"
            meta["format"] = img.format or ext
        except Exception:
            pass

    elif ext in VIDEO_EXTS:
        meta["type"] = "video"
        try:
            result = subprocess.run(
                [FFPROBE, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", filepath],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                info = json.loads(result.stdout)
                fmt = info.get("format", {})
                meta["duration"] = f"{float(fmt.get('duration', 0)):.1f}s"
                meta["bitrate"] = f"{int(fmt.get('bit_rate', 0)) // 1000} kbps"
                tags = fmt.get("tags", {})
                for k, v in tags.items():
                    meta[f"tag_{k}"] = str(v)[:100]
                for stream in info.get("streams", []):
                    if stream.get("codec_type") == "video":
                        meta["dimensions"] = f"{stream.get('width', '?')}x{stream.get('height', '?')}"
                        meta["codec"] = stream.get("codec_name", "?")
                        meta["fps"] = stream.get("r_frame_rate", "?")
        except Exception:
            pass

    return meta


def save_image_lossless(img, output_path, ext, exif_bytes=None):
    """Save image in the best quality for each format."""
    if ext in (".jpg", ".jpeg"):
        kwargs = {"format": "JPEG", "quality": 100, "subsampling": 0}
        if exif_bytes:
            kwargs["exif"] = exif_bytes
        img.save(output_path, **kwargs)
    elif ext == ".png":
        img.save(output_path, "PNG", compress_level=1)
    elif ext == ".webp":
        img.save(output_path, "WEBP", quality=100, lossless=True)
    elif ext == ".gif":
        # Preserve animation if present
        if getattr(img, "is_animated", False):
            frames = []
            durations = []
            for i in range(img.n_frames):
                img.seek(i)
                frame = img.copy()
                if frame.mode != "RGBA":
                    frame = frame.convert("RGBA")
                frames.append(frame)
                durations.append(img.info.get("duration", 100))
            frames[0].save(
                output_path, "GIF", save_all=True,
                append_images=frames[1:], duration=durations,
                loop=img.info.get("loop", 0), optimize=False
            )
        else:
            img.save(output_path, "GIF")
    elif ext == ".bmp":
        img.save(output_path, "BMP")
    elif ext in (".tiff", ".tif"):
        kwargs = {"format": "TIFF", "compression": "tiff_lzw"}
        img.save(output_path, **kwargs)
    elif ext == ".heic":
        # PIL can read HEIC (with pillow-heif) but save as PNG to preserve quality
        # since HEIC writing requires special encoder
        output_path_str = str(output_path)
        if output_path_str.lower().endswith(".heic"):
            # Try saving as HEIC, fall back to lossless PNG
            try:
                img.save(output_path, quality=100)
            except Exception:
                new_path = output_path_str.rsplit(".", 1)[0] + ".png"
                img.save(new_path, "PNG", compress_level=1)
        else:
            img.save(output_path, quality=100)
    else:
        img.save(output_path)


def _apply_anti_ocr(input_path, output_path):
    """Anti-OCR/Logo detection: distorts text and logos so AI can't read them.
    Keeps image visually good for humans but defeats OCR and logo recognition."""
    from PIL import Image, ImageEnhance, ImageFilter
    import numpy as np
    from scipy.ndimage import gaussian_filter, map_coordinates

    ext = Path(input_path).suffix.lower()
    img = Image.open(input_path)
    if img.mode != "RGB":
        img = img.convert("RGB")

    w, h = img.size
    pixels = np.array(img, dtype=np.float64)

    # 1. Detect high-contrast edges (where text/logos likely are)
    gray = np.mean(pixels, axis=2)
    # Sobel-like edge detection
    edge_x = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    edge_y = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    edges = np.sqrt(edge_x**2 + edge_y**2)
    # Dilate edges to cover full text strokes
    edges = gaussian_filter(edges, sigma=2.0)
    edge_mask = np.clip(edges / max(np.percentile(edges, 95), 1), 0, 1)

    # 2. Micro-warp displacement field — distorts text shapes
    #    Creates smooth random displacement that bends letter strokes
    warp_strength = random.uniform(1.5, 3.0)
    # Low-frequency displacement field
    disp_x = np.random.randn(h, w) * warp_strength
    disp_y = np.random.randn(h, w) * warp_strength
    # Smooth it so displacement is gradual (no tearing)
    disp_x = gaussian_filter(disp_x, sigma=max(h, w) / 60)
    disp_y = gaussian_filter(disp_y, sigma=max(h, w) / 60)
    # Apply stronger warp near edges (text), less in smooth areas
    disp_x *= (0.3 + edge_mask * 2.0)
    disp_y *= (0.3 + edge_mask * 2.0)

    # Apply displacement via interpolation
    coords_y, coords_x = np.mgrid[0:h, 0:w]
    map_y = coords_y.astype(np.float64) + disp_y
    map_x = coords_x.astype(np.float64) + disp_x
    map_y = np.clip(map_y, 0, h - 1)
    map_x = np.clip(map_x, 0, w - 1)

    warped = np.zeros_like(pixels)
    for c in range(3):
        warped[:, :, c] = map_coordinates(pixels[:, :, c], [map_y, map_x], order=1, mode='reflect')
    pixels = warped

    # 3. Edge-targeted noise — breaks letter contours that OCR relies on
    noise = np.random.uniform(-12, 12, size=pixels.shape)
    # Apply noise strongest on edges (text), minimal on smooth areas
    noise *= edge_mask[:, :, np.newaxis]
    pixels += noise

    # 4. Micro color-shift on edges — changes letter color slightly per region
    #    This defeats color-based text segmentation
    color_shift = np.zeros_like(pixels)
    block = max(min(h, w) // 6, 10)
    for by in range(0, h, block):
        for bx in range(0, w, block):
            shift = np.random.uniform(-8, 8, size=3)
            color_shift[by:by+block, bx:bx+block] = shift
    for c in range(3):
        color_shift[:, :, c] = gaussian_filter(color_shift[:, :, c], sigma=block * 0.8)
    color_shift *= edge_mask[:, :, np.newaxis] * 1.5
    pixels += color_shift

    # 5. Invisible high-frequency pattern overlay — confuses CNN feature extraction
    #    Creates a subtle moiré-like pattern that disrupts neural network features
    freq_x = random.uniform(0.05, 0.15)
    freq_y = random.uniform(0.05, 0.15)
    phase_x = random.uniform(0, 2 * np.pi)
    phase_y = random.uniform(0, 2 * np.pi)
    yy, xx = np.mgrid[0:h, 0:w]
    pattern = np.sin(xx * freq_x + phase_x) * np.cos(yy * freq_y + phase_y)
    pattern_strength = random.uniform(3, 6)
    pixels += (pattern * pattern_strength)[:, :, np.newaxis]

    # 6. Selective blur on high-detail areas — softens sharp text edges
    pixels_uint8 = np.clip(pixels, 0, 255).astype(np.uint8)
    blurred = gaussian_filter(pixels_uint8.astype(np.float64), sigma=0.6)
    # Mix: more blur on edges (text), keep smooth areas sharp
    blend = edge_mask[:, :, np.newaxis] * 0.4  # 40% blur on text edges
    pixels = pixels * (1 - blend) + blurred * blend

    pixels = np.clip(pixels, 0, 255).astype(np.uint8)
    clean = Image.fromarray(pixels, "RGB")

    # 7. Save with high quality
    if ext in (".jpg", ".jpeg"):
        clean.save(output_path, "JPEG", quality=random.randint(93, 98), subsampling=0)
    elif ext == ".png":
        clean.save(output_path, "PNG", compress_level=random.randint(1, 3))
    elif ext == ".webp":
        clean.save(output_path, "WEBP", quality=random.randint(92, 98))
    else:
        clean.save(output_path)

    return {
        "status": "ok",
        "action": "anti_ocr",
        "warp_strength": f"{warp_strength:.2f}",
        "pattern_strength": f"{pattern_strength:.1f}",
        "new_dimensions": f"{w}x{h}",
    }


def _apply_facebook_bypass(input_path, output_path):
    """Core Facebook bypass processing (single attempt)."""
    from PIL import Image, ImageEnhance
    import numpy as np

    ext = Path(input_path).suffix.lower()
    img = Image.open(input_path)

    # Ensure RGB mode (strip palette, alpha, ICC profile data)
    if img.mode != "RGB":
        img = img.convert("RGB")

    w, h = img.size

    from scipy.ndimage import gaussian_filter

    # 1. Strip metadata: copy raw pixels to new image
    pixels = np.array(img, dtype=np.float64)

    # 1b. Shadow lift — continuous curve that lifts dark pixels proportionally
    #     Darker pixels get lifted more, bright pixels unaffected (like "shadows" slider)
    luminance = np.mean(pixels, axis=2)
    dark_ratio = np.sum(luminance < 30) / (h * w)
    if dark_ratio > 0.3:  # If >30% of image is very dark
        lift_strength = random.uniform(20, 32)
        # Continuous curve: max lift at 0, tapering to 0 lift at threshold
        threshold = 50
        lift_factor = np.clip((threshold - luminance) / threshold, 0, 1) ** 2.0
        # Heavy gaussian blur so there are no edges at all
        lift_factor = gaussian_filter(lift_factor, sigma=max(h, w) / 10)
        # Apply UNIFORM lift (same to all 3 channels) to avoid color cast
        lift_map = lift_factor * lift_strength
        # Add tiny per-pixel noise to break uniformity
        lift_map += np.random.uniform(-1.5, 1.5, size=(h, w)) * lift_factor
        pixels[:, :, 0] += lift_map
        pixels[:, :, 1] += lift_map
        pixels[:, :, 2] += lift_map

    # 2. Smooth color shifts, scaled by brightness (dark areas get less shift)
    grid = 32
    block_h = max(h // grid, 1)
    block_w = max(w // grid, 1)
    shift_map = np.zeros_like(pixels)
    for by in range(0, h, block_h):
        for bx in range(0, w, block_w):
            shift = np.random.uniform(-4, 4, size=3)
            shift_map[by:by+block_h, bx:bx+block_w] = shift
    for c in range(3):
        shift_map[:, :, c] = gaussian_filter(shift_map[:, :, c], sigma=max(h, w) / 40)
    # Scale shifts by pixel brightness — dark areas barely change color
    brightness_scale = np.clip(luminance / 120.0, 0.05, 1.0)
    shift_map *= brightness_scale[:, :, np.newaxis]
    pixels += shift_map * 3

    # 3. Smooth gradient overlay — defeats wHash (wavelet-based)
    grad_strength = random.uniform(5, 10)
    grad_angle = random.choice(["diag1", "diag2", "horizontal", "vertical"])
    gy, gx = np.mgrid[0:h, 0:w]
    if grad_angle == "diag1":
        gradient = (gx / w + gy / h) / 2
    elif grad_angle == "diag2":
        gradient = (gx / w + (1 - gy / h)) / 2
    elif grad_angle == "horizontal":
        gradient = gx / w
    else:
        gradient = gy / h
    gradient = (gradient - 0.5) * grad_strength
    pixels += gradient[:, :, np.newaxis]

    # 4. Fine per-pixel noise (invisible at normal viewing)
    pixels += np.random.uniform(-2, 2, size=pixels.shape)
    pixels += np.random.uniform(-2, 2, size=3)

    # 5. Targeted aHash defeat — adaptive per-cell brightness adjustment
    #    Uses radial gradient per cell to avoid hard edges while ensuring hash flips
    pixels_clipped = np.clip(pixels, 0, 255).astype(np.uint8)
    from PIL import Image as _PILImg
    temp_img = _PILImg.fromarray(pixels_clipped, "RGB")
    small = temp_img.resize((8, 8), _PILImg.LANCZOS).convert("L")
    small_arr = np.array(small, dtype=np.float64)
    mean_val = np.mean(small_arr)

    cell_h = max(h // 8, 1)
    cell_w = max(w // 8, 1)
    target_flips = random.randint(12, 20)
    diffs = []
    for cy in range(8):
        for cx in range(8):
            diff = small_arr[cy, cx] - mean_val
            diffs.append((abs(diff), cy, cx, diff))
    diffs.sort(key=lambda x: x[0])

    # Build adjustment map for all target cells, then blur globally
    adjust_map = np.zeros((h, w), dtype=np.float64)
    for idx, (abs_diff, cy, cx, diff) in enumerate(diffs):
        if idx >= target_flips:
            break
        if abs_diff < 3:
            margin = random.uniform(15, 25)
        elif abs_diff < 8:
            margin = random.uniform(10, 16)
        else:
            margin = random.uniform(6, 12)
        shift = -(abs_diff + margin) if diff > 0 else (abs_diff + margin)
        y0 = cy * cell_h
        x0 = cx * cell_w
        y1 = min(y0 + cell_h, h)
        x1 = min(x0 + cell_w, w)
        adjust_map[y0:y1, x0:x1] += shift

    # Moderate gaussian blur — smooths edges while preserving enough strength
    adjust_map = gaussian_filter(adjust_map, sigma=max(cell_h, cell_w) * 0.8)
    pixels += adjust_map[:, :, np.newaxis]

    pixels = np.clip(pixels, 0, 255).astype(np.uint8)
    clean = Image.fromarray(pixels, "RGB")

    # 6. Micro-crop (1-4px from each side — nearly invisible)
    crop_left = random.randint(1, 4)
    crop_top = random.randint(1, 4)
    crop_right = random.randint(1, 4)
    crop_bottom = random.randint(1, 4)
    cw, ch = clean.size
    if cw > (crop_left + crop_right + 100) and ch > (crop_top + crop_bottom + 100):
        clean = clean.crop((crop_left, crop_top, cw - crop_right, ch - crop_bottom))

    # 7. Slight scale (98-102%) — subtle dimension change
    scale = random.uniform(0.98, 1.02)
    new_w = int(clean.width * scale)
    new_h = int(clean.height * scale)
    clean = clean.resize((new_w, new_h), Image.LANCZOS)

    # 8. Very slight rotation (0.1-0.5 degrees) — breaks grid without visible tilt
    angle = random.uniform(0.1, 0.5) * random.choice([-1, 1])
    clean = clean.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=(255, 255, 255))

    # 9. Brightness/contrast/color enhancement
    clean = ImageEnhance.Brightness(clean).enhance(random.uniform(0.97, 1.03))
    clean = ImageEnhance.Contrast(clean).enhance(random.uniform(0.97, 1.03))
    clean = ImageEnhance.Color(clean).enhance(random.uniform(0.97, 1.03))

    # 10. Re-encode with high quality (subtle randomization)
    if ext in (".jpg", ".jpeg"):
        clean.save(output_path, "JPEG", quality=random.randint(93, 98), subsampling=0)
    elif ext == ".png":
        clean.save(output_path, "PNG", compress_level=random.randint(1, 3))
    elif ext == ".webp":
        clean.save(output_path, "WEBP", quality=random.randint(92, 98))
    else:
        clean.save(output_path)

    final_w, final_h = clean.size
    return {
        "status": "ok",
        "action": "facebook_bypass",
        "crop": f"{crop_left}px,{crop_top}px,{crop_right}px,{crop_bottom}px",
        "scale": f"{scale:.3f}",
        "rotation": f"{angle:.2f} deg",
        "gradient": grad_angle,
        "new_dimensions": f"{final_w}x{final_h}",
    }


# Strings that betray an AI image generator in the file's metadata.
AI_GEN_MARKERS = (
    "midjourney", "dall-e", "dall·e", "dalle", "openai", "sora",
    "stable diffusion", "stablediffusion", "sdxl", "sd-webui", "automatic1111",
    "comfyui", "invokeai", "novelai", "firefly", "leonardo", "ideogram",
    "black forest", "runway", "niji", "playground", "imagen", "grok", "gemini",
    "trainedalgorithmicmedia", "c2pa", "contentcredentials", "content credentials",
    "jumbf", "ai-generated", "ai generated", "generated by ai", "latent",
    # Contents of the parameter blob A1111/ComfyUI write into PNG text chunks.
    # No camera writes any of these, so they are safe to match on.
    "negative prompt", "cfg scale", "denoising", "sampler:", "steps:",
    "model hash", "clip skip", "lora:", "checkpoint",
)


def _detect_ai_markers(filepath):
    """Names of metadata tags whose contents reveal AI generation."""
    found = set()
    for key, value in (get_all_metadata_exiftool(filepath) or {}).items():
        blob = f"{key} {value}".lower()
        if any(marker in blob for marker in AI_GEN_MARKERS):
            found.add(key.split(":")[-1])
    return sorted(found)


# Authorship fields the user can stamp onto a cleaned file, each written to
# EXIF, IPTC and XMP at once so every reader reports the same thing.
IDENTITY_FIELDS = {
    "artist":      ("-Artist=", "-XMP-dc:Creator=", "-IPTC:By-line="),
    "copyright":   ("-Copyright=", "-XMP-dc:Rights=", "-IPTC:CopyrightNotice="),
    "title":       ("-XMP-dc:Title=", "-IPTC:ObjectName="),
    "description": ("-ImageDescription=", "-XMP-dc:Description=", "-IPTC:Caption-Abstract="),
    "url":         ("-XMP-iptcCore:CreatorWorkURL=", "-IPTC:Credit="),
    "keywords":    ("-XMP-dc:Subject=", "-IPTC:Keywords="),
}


def _identity_exif_args(meta=None, video=False):
    """exiftool arguments giving a stripped file an ordinary, non-AI identity.

    With nothing supplied it invents a plausible camera, which is what the
    file needs to stop looking suspiciously bare. Every field the caller
    passes replaces the invented one, and the authorship fields are written
    only when given. Returns the args plus the camera and date actually used,
    so the caller can report them.
    """
    meta = meta or {}
    date_str = (meta.get("date") or random_date())[0]
    camera = (meta.get("camera") or random.choice(CAMERAS)).strip()
    software = (meta.get("software") or random.choice(SOFTWARE_LIST)).strip()
    make = camera.split()[0] if camera else ""

    if video:
        # The mov muxer drops plain Make/Model and stamps its own Encoder.
        args = [
            f"-QuickTime:Make={make}",
            f"-QuickTime:Model={camera}",
            f"-QuickTime:Software={software}",
            "-Encoder=",
        ]
    else:
        args = [
            f"-Make={make}",
            f"-Model={camera}",
            f"-Software={software}",
            f"-DateTimeOriginal={date_str}",
            f"-CreateDate={date_str}",
            f"-ModifyDate={date_str}",
            f"-ISO={meta.get('iso') or random.choice([64, 100, 200, 400, 800])}",
            f"-FNumber={random.choice([1.8, 2.0, 2.8, 4.0])}",
            f"-ExposureTime=1/{random.choice([60, 125, 250, 500])}",
            f"-FocalLength={random.randint(24, 85)}",
        ]
        if meta.get("gps"):
            lat, lon = float(meta["gps"][0]), float(meta["gps"][1])
            args += [
                f"-GPSLatitude={abs(lat)}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                f"-GPSLongitude={abs(lon)}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
            ]

    for field, tags in IDENTITY_FIELDS.items():
        value = str(meta.get(field) or "").strip()
        if value:
            args += [tag + value for tag in tags]

    return args, camera, date_str


def _apply_ai_meta_clean(input_path, output_path, custom_meta=None):
    """Erase every AI-generation trace from metadata without touching one pixel.

    Removes C2PA / Content Credentials (JUMBF manifests embedded by DALL·E 3,
    Firefly and Leonardo), the IPTC XMP DigitalSourceType flag, the PNG text
    chunks Stable Diffusion and ComfyUI write their prompts into, and any
    Software tag naming a generator — then writes the caller's own metadata in
    their place, or a plausible camera when none is given. exiftool rewrites
    only the metadata segments, so the compressed pixel data is copied byte
    for byte.
    """
    import shutil as _shutil
    _shutil.copy2(input_path, output_path)

    markers = _detect_ai_markers(input_path)

    strip = subprocess.run(
        [EXIFTOOL, "-all=", "-overwrite_original", str(output_path)],
        capture_output=True, text=True, timeout=60)
    if strip.returncode != 0:
        return {"status": "error", "action": "ai_meta_clean",
                "error": strip.stderr[-200:] or "exiftool falhou"}

    # Tags the container cannot hold are skipped by exiftool; the strip above
    # is what actually removes the AI trace.
    args, camera, date_str = _identity_exif_args(custom_meta)
    subprocess.run([EXIFTOOL, *args, "-overwrite_original", str(output_path)],
                   capture_output=True, text=True, timeout=60)

    stamped = [f for f in IDENTITY_FIELDS if str((custom_meta or {}).get(f) or "").strip()]
    return {
        "status": "ok", "action": "ai_meta_clean",
        "pixels": "intactos — 0 alterações",
        "ai_markers_found": ", ".join(markers) if markers else "nenhum",
        "marker_count": len(markers),
        "new_camera": camera, "new_date": date_str[:10],
        "campos_gravados": ", ".join(stamped) if stamped else "câmera padrão",
    }


# grain, vignette, chromatic-aberration shift (px), blur sigma, JPEG quality
AI_BYPASS_LEVELS = {
    "invisivel": ((0.8, 1.6), (0.000, 0.000), 0.00, 0.00, (96, 98)),
    "sutil":     ((2.0, 3.2), (0.010, 0.020), 0.35, 0.00, (93, 96)),
    "forte":     ((5.0, 10.0), (0.040, 0.100), 1.50, 0.60, (87, 94)),
}


def _shift_h(channel, amount):
    """Shift a 2-D channel horizontally by a possibly fractional pixel amount."""
    import numpy as np
    if not amount:
        return channel
    base = int(np.floor(amount))
    frac = amount - base
    shifted = np.roll(channel, base, axis=1)
    if not frac:
        return shifted
    return shifted * (1 - frac) + np.roll(channel, base + 1, axis=1) * frac


def _apply_ai_img_bypass(input_path, output_path, level="invisivel"):
    """Bypass AI-image detectors (Hive, AI or Not, Illuminarty, CNNSpot).

    Diffusion models leave high-frequency spectral fingerprints and a noise
    floor too clean to have come off a sensor. Detectors read those statistics,
    not the picture — so perturbations far below the threshold of vision are
    enough to break them. At the default "invisivel" level only two things
    happen: a sub-level-of-quantisation grain, and a high-quality JPEG
    re-encode that resamples the DCT coefficients. Higher levels add the
    optical defects of a real lens, which do become visible.
    """
    import numpy as np
    from scipy.ndimage import gaussian_filter
    from PIL import Image

    g_rng, v_rng, ca, blur, q_rng = AI_BYPASS_LEVELS.get(
        level, AI_BYPASS_LEVELS["invisivel"])

    img = Image.open(input_path).convert("RGB")
    w, h = img.size
    px = np.array(img, dtype=np.float64)

    # Film grain — heavier in shadows, the way sensor read-noise behaves.
    grain = random.uniform(*g_rng)
    luma = 0.299 * px[:, :, 0] + 0.587 * px[:, :, 1] + 0.114 * px[:, :, 2]
    shadow_w = np.clip((255 - luma) / 255, 0.15, 1.0)
    shared = gaussian_filter(np.random.randn(h, w) * grain, sigma=0.5)
    for c in range(3):
        per_channel = np.random.randn(h, w) * (grain * 0.25)
        px[:, :, c] += (shared + per_channel) * shadow_w

    # Lens vignette — light falls off toward the corners of a real frame.
    vign = random.uniform(*v_rng)
    if vign:
        cy, cx = h / 2.0, w / 2.0
        Y, X = np.mgrid[0:h, 0:w]
        dist = np.sqrt(((X - cx) / cx) ** 2 + ((Y - cy) / cy) ** 2)
        px *= np.clip(1.0 - dist * vign, 0.8, 1.0)[:, :, None]

    # Lateral chromatic aberration — glass disperses red and blue apart.
    if ca:
        px[:, :, 0] = _shift_h(px[:, :, 0], ca)
        px[:, :, 2] = _shift_h(px[:, :, 2], -ca)

    # Focus roll-off — no lens resolves as sharply as a diffusion model draws.
    if blur:
        for c in range(3):
            px[:, :, c] = gaussian_filter(px[:, :, c], sigma=blur)

    result = Image.fromarray(np.clip(px, 0, 255).astype(np.uint8))

    # JPEG re-encode — the step that actually breaks the spectral fingerprint.
    jpeg_q = random.randint(*q_rng)
    final_path = str(Path(output_path).with_suffix(".jpg"))
    result.save(final_path, "JPEG", quality=jpeg_q,
                subsampling=0 if level == "invisivel" else 2, optimize=True)

    # Report the worst-case visible deviation so the choice is verifiable.
    delta = np.abs(np.array(Image.open(final_path).convert("RGB"), dtype=np.int16)
                   - np.array(img, dtype=np.int16))
    return final_path, {
        "nivel": level,
        "grain": f"{grain:.1f}",
        "vignette": f"{vign:.3f}",
        "ca_shift": f"{ca:.2f}px",
        "blur": f"{blur:.2f}",
        "jpeg_q": jpeg_q,
        "desvio_medio": f"{delta.mean():.2f}/255",
        "desvio_max": f"{int(delta.max())}/255",
    }


def process_image_facebook(input_path, output_path, max_retries=8):
    """Facebook/Ads bypass with self-verification.

    Processes the image and verifies all perceptual hashes pass detection
    thresholds. Retries up to max_retries times if any hash is too similar.
    """
    try:
        import imagehash
        has_imagehash = True
    except ImportError:
        has_imagehash = False

    from PIL import Image as _Img

    for attempt in range(max_retries):
        result = _apply_facebook_bypass(input_path, output_path)

        if not has_imagehash:
            result["verified"] = False
            return result

        # Self-verify: check all perceptual hashes
        orig = _Img.open(input_path)
        proc = _Img.open(output_path)
        thresholds = {"phash": 8, "dhash": 10, "ahash": 8, "whash": 8}
        hash_fns = {
            "phash": imagehash.phash,
            "dhash": imagehash.dhash,
            "ahash": imagehash.average_hash,
            "whash": imagehash.whash,
        }

        all_pass = True
        distances = {}
        for name, fn in hash_fns.items():
            dist = fn(orig) - fn(proc)
            distances[name] = int(dist)
            if dist < thresholds[name]:
                all_pass = False

        if all_pass:
            result["verified"] = True
            result["attempt"] = attempt + 1
            result["distances"] = distances
            return result

    # Return last result even if not fully passing
    result["verified"] = False
    result["attempt"] = max_retries
    result["distances"] = distances
    return result


def process_image(input_path, output_path, mode, custom_meta=None, donor_path=None):
    """Process image without quality loss."""
    from PIL import Image
    import piexif

    ext = Path(input_path).suffix.lower()
    img = Image.open(input_path)

    if mode == "copy_meta":
        if not donor_path or not os.path.exists(donor_path):
            return {"status": "error", "action": "copy_meta", "error": "Arquivo doador não encontrado"}
        return copy_metadata_from_donor(donor_path, input_path, output_path)

    if mode == "ai_meta_clean":
        return _apply_ai_meta_clean(input_path, output_path, custom_meta)

    if mode in ("ai_img_bypass", "ai_img_bypass_forte"):
        level = "forte" if mode.endswith("_forte") else "invisivel"
        actual, meta = _apply_ai_img_bypass(input_path, output_path, level)
        return {"status": "ok", "action": mode, "actual_out": actual, **meta}

    if mode == "facebook":
        return process_image_facebook(input_path, output_path)

    if mode == "anti_ocr":
        return _apply_anti_ocr(input_path, output_path)

    if mode == "facebook_full":
        # Both: first anti-OCR, then hash bypass on the result
        temp_path = str(Path(output_path).parent / ("_temp_ocr_" + Path(output_path).name))
        _apply_anti_ocr(input_path, temp_path)
        result = process_image_facebook(temp_path, output_path)
        result["action"] = "facebook_full"
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return result

    if mode == "remove":
        if ext == ".gif" and getattr(img, "is_animated", False):
            # For animated GIFs, re-save without metadata
            save_image_lossless(img, output_path, ext)
        else:
            # Strip metadata by copying pixel data to a new image
            if img.mode == "P":
                img = img.convert("RGBA")
            data = list(img.getdata())
            clean = Image.new(img.mode, img.size)
            clean.putdata(data)
            save_image_lossless(clean, output_path, ext)
        return {"status": "ok", "action": "removed"}

    # Replace mode
    meta = custom_meta or {}
    date_str, dt = meta.get("date") or random_date()
    camera = meta.get("camera") or random.choice(CAMERAS)
    software = meta.get("software") or random.choice(SOFTWARE_LIST)
    lat, lon, city_name = meta.get("gps") or random_gps()

    exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}}
    exif_dict["0th"][piexif.ImageIFD.Make] = camera.split()[0].encode()
    exif_dict["0th"][piexif.ImageIFD.Model] = camera.encode()
    exif_dict["0th"][piexif.ImageIFD.Software] = software.encode()
    exif_dict["0th"][piexif.ImageIFD.DateTime] = date_str.encode()
    exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = date_str.encode()
    exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = date_str.encode()
    exif_dict["Exif"][piexif.ExifIFD.LensModel] = f"f/{random.choice([1.8,2.0,2.8])} {random.randint(24,85)}mm".encode()
    exif_dict["Exif"][piexif.ExifIFD.ISOSpeedRatings] = random.choice([100, 200, 400, 800])
    exif_dict["Exif"][piexif.ExifIFD.FNumber] = (random.choice([18, 20, 28]), 10)
    exif_dict["Exif"][piexif.ExifIFD.ExposureTime] = (1, random.choice([60, 125, 250, 500]))
    exif_dict["Exif"][piexif.ExifIFD.FocalLength] = (random.randint(24, 85), 1)

    lat_ref = b"N" if lat >= 0 else b"S"
    lon_ref = b"E" if lon >= 0 else b"W"
    exif_dict["GPS"][piexif.GPSIFD.GPSLatitudeRef] = lat_ref
    exif_dict["GPS"][piexif.GPSIFD.GPSLatitude] = decimal_to_dms(lat)
    exif_dict["GPS"][piexif.GPSIFD.GPSLongitudeRef] = lon_ref
    exif_dict["GPS"][piexif.GPSIFD.GPSLongitude] = decimal_to_dms(lon)

    try:
        exif_bytes = piexif.dump(exif_dict)
        if ext in (".jpg", ".jpeg"):
            save_image_lossless(img, output_path, ext, exif_bytes)
        elif ext == ".gif":
            # GIFs don't support EXIF — just save clean
            save_image_lossless(img, output_path, ext)
        else:
            save_image_lossless(img, output_path, ext)
            try:
                piexif.insert(exif_bytes, str(output_path))
            except Exception:
                pass
    except Exception:
        save_image_lossless(img, output_path, ext)

    return {
        "status": "ok", "action": "replaced",
        "new_camera": camera, "new_date": date_str[:10],
        "new_gps": f"{city_name} ({lat:.4f}, {lon:.4f})"
    }


# ─────────────────────────────────────────────
# Copy Metadata (donor → target)
# ─────────────────────────────────────────────

def copy_metadata_from_donor(donor_path, target_path, output_path):
    """Copy ALL metadata from donor image to target image using exiftool.
    Works for: JPG, PNG, WebP, TIFF, BMP, GIF, HEIC and all video formats.
    """
    import shutil as _shutil
    _shutil.copy2(target_path, output_path)

    # Use exiftool to copy all tags from donor to output (in-place)
    cmd = [
        EXIFTOOL,
        "-TagsFromFile", donor_path,
        "-all:all",
        "--FileModifyDate",
        "-overwrite_original",
        output_path
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        # Fallback: try piexif for JPG→JPG
        donor_ext = Path(donor_path).suffix.lower()
        target_ext = Path(target_path).suffix.lower()
        if donor_ext in (".jpg", ".jpeg") and target_ext in (".jpg", ".jpeg"):
            import piexif
            try:
                exif_data = piexif.load(donor_path)
                exif_bytes = piexif.dump(exif_data)
                piexif.insert(exif_bytes, output_path)
            except Exception as e:
                return {"status": "error", "action": "copy_meta", "error": str(e)}
        else:
            return {"status": "error", "action": "copy_meta", "error": result.stderr[:200]}

    return {"status": "ok", "action": "copy_meta"}


def get_all_metadata_exiftool(filepath):
    """Read all metadata from a file using exiftool, returning a dict."""
    cmd = [EXIFTOOL, "-json", "-G", "-a", "-u", filepath]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
            if data:
                return data[0]
        except Exception:
            pass
    return {}


def process_video(input_path, output_path, mode, custom_meta=None):
    """Process video with codec copy (zero quality loss)."""
    if mode == "remove":
        cmd = [
            FFMPEG, "-i", str(input_path),
            "-map", "0",
            "-map_metadata", "-1",
            "-c", "copy",
            "-y", str(output_path)
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            return {"status": "error", "msg": r.stderr[-300:]}
        return {"status": "ok", "action": "removed"}

    # Replace mode
    meta = custom_meta or {}
    date_str, dt = meta.get("date") or random_date()
    camera = meta.get("camera") or random.choice(CAMERAS)
    software = meta.get("software") or random.choice(SOFTWARE_LIST)
    lat, lon, city_name = meta.get("gps") or random_gps()
    iso_date = dt.strftime("%Y-%m-%dT%H:%M:%S")

    cmd = [
        FFMPEG, "-i", str(input_path),
        "-map", "0",
        "-map_metadata", "-1",
        "-c", "copy",
        "-metadata", f"creation_time={iso_date}",
        "-metadata", f"date={iso_date}",
        "-metadata", f"make={camera.split()[0]}",
        "-metadata", f"model={camera}",
        "-metadata", f"software={software}",
        "-metadata", f"location={lat:+.4f}{lon:+.4f}/",
        "-metadata", f"com.apple.quicktime.make={camera.split()[0]}",
        "-metadata", f"com.apple.quicktime.model={camera}",
        "-metadata", f"com.apple.quicktime.creationdate={iso_date}",
        "-y", str(output_path)
    ]

    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        return {"status": "error", "msg": r.stderr[-300:]}

    return {
        "status": "ok", "action": "replaced",
        "new_camera": camera, "new_date": date_str[:10],
        "new_gps": f"{city_name} ({lat:.4f}, {lon:.4f})"
    }


def get_friendly_metadata(filepath):
    """Get metadata in a clean, human-readable dict with friendly labels."""
    ext = Path(filepath).suffix.lower()
    meta = {}

    if ext in IMAGE_EXTS:
        try:
            import piexif
            LABELS = {
                piexif.ImageIFD.Make: "Fabricante",
                piexif.ImageIFD.Model: "Modelo/Camera",
                piexif.ImageIFD.Software: "Software",
                piexif.ImageIFD.DateTime: "Data/Hora",
                piexif.ImageIFD.Artist: "Artista",
                piexif.ImageIFD.Copyright: "Copyright",
            }
            EXIF_LABELS = {
                piexif.ExifIFD.DateTimeOriginal: "Data Original",
                piexif.ExifIFD.DateTimeDigitized: "Data Digitalizada",
                piexif.ExifIFD.LensModel: "Lente",
                piexif.ExifIFD.ISOSpeedRatings: "ISO",
                piexif.ExifIFD.FNumber: "Abertura (f/)",
                piexif.ExifIFD.ExposureTime: "Velocidade",
                piexif.ExifIFD.FocalLength: "Distancia Focal",
                piexif.ExifIFD.Flash: "Flash",
            }
            GPS_LABELS = {
                piexif.GPSIFD.GPSLatitudeRef: "Latitude Ref",
                piexif.GPSIFD.GPSLatitude: "Latitude",
                piexif.GPSIFD.GPSLongitudeRef: "Longitude Ref",
                piexif.GPSIFD.GPSLongitude: "Longitude",
                piexif.GPSIFD.GPSAltitude: "Altitude",
            }
            exif = piexif.load(filepath)
            for tag, label in LABELS.items():
                val = exif.get("0th", {}).get(tag)
                if val is not None:
                    meta[label] = val.decode(errors="ignore") if isinstance(val, bytes) else str(val)
            for tag, label in EXIF_LABELS.items():
                val = exif.get("Exif", {}).get(tag)
                if val is not None:
                    if isinstance(val, bytes):
                        meta[label] = val.decode(errors="ignore")
                    elif isinstance(val, tuple) and len(val) == 2:
                        meta[label] = f"{val[0]}/{val[1]}"
                    else:
                        meta[label] = str(val)
            for tag, label in GPS_LABELS.items():
                val = exif.get("GPS", {}).get(tag)
                if val is not None:
                    if isinstance(val, bytes):
                        meta[label] = val.decode(errors="ignore")
                    elif isinstance(val, list):
                        degs = sum(n/d * (60**-i) for i, (n, d) in enumerate(val) if d != 0)
                        meta[label] = f"{degs:.6f}"
                    elif isinstance(val, tuple) and len(val) == 2:
                        meta[label] = f"{val[0]}/{val[1]}"
                    else:
                        meta[label] = str(val)
        except Exception:
            pass
        try:
            from PIL import Image
            img = Image.open(filepath)
            meta["Dimensoes"] = f"{img.width}x{img.height}"
            meta["Formato"] = img.format or ext.upper()
        except Exception:
            pass

    elif ext in VIDEO_EXTS:
        TAG_LABELS = {
            "creation_time": "Data de Criacao",
            "date": "Data",
            "make": "Fabricante",
            "model": "Modelo/Camera",
            "software": "Software",
            "location": "Localizacao GPS",
            "location-eng": "Localizacao GPS (eng)",
            "encoder": "Encoder",
            "com.apple.quicktime.make": "Apple Make",
            "com.apple.quicktime.model": "Apple Model",
            "com.apple.quicktime.creationdate": "Apple Data Criacao",
            "major_brand": "Formato (brand)",
            "compatible_brands": "Formatos Compativeis",
            "minor_version": "Versao Minor",
        }
        try:
            result = subprocess.run(
                [FFPROBE, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", filepath],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                info = json.loads(result.stdout)
                fmt = info.get("format", {})
                meta["Duracao"] = f"{float(fmt.get('duration', 0)):.1f}s"
                meta["Bitrate"] = f"{int(fmt.get('bit_rate', 0)) // 1000} kbps"
                meta["Tamanho"] = f"{int(fmt.get('size', 0)) / 1024 / 1024:.2f} MB"
                tags = fmt.get("tags", {})
                for k, v in tags.items():
                    label = TAG_LABELS.get(k, k)
                    meta[label] = str(v)[:100]
                for stream in info.get("streams", []):
                    if stream.get("codec_type") == "video":
                        meta["Dimensoes"] = f"{stream.get('width', '?')}x{stream.get('height', '?')}"
                        meta["Codec Video"] = stream.get("codec_name", "?")
                        meta["FPS"] = stream.get("r_frame_rate", "?")
                    elif stream.get("codec_type") == "audio":
                        meta["Codec Audio"] = stream.get("codec_name", "?")
                        meta["Sample Rate"] = f"{stream.get('sample_rate', '?')} Hz"
        except Exception:
            pass

    if not meta:
        meta["Info"] = "Nenhum metadado encontrado"

    return meta


def process_job(job_id, files_info, mode, custom_meta, donor_path=None):
    """Background processing of files."""
    job = jobs[job_id]
    job["status"] = "processing"
    results = []

    for i, finfo in enumerate(files_info):
        job["current"] = i + 1
        src = Path(finfo["path"])
        ext = src.suffix.lower()
        out_name = src.stem + "_clean" + src.suffix
        out_path = OUTPUT_DIR / job_id / out_name
        (OUTPUT_DIR / job_id).mkdir(parents=True, exist_ok=True)

        # Capture original metadata BEFORE processing
        original_meta = get_friendly_metadata(str(src))

        try:
            if ext in IMAGE_EXTS:
                res = process_image(str(src), str(out_path), mode, custom_meta, donor_path=donor_path)
            elif ext in VIDEO_EXTS:
                if mode == "copy_meta":
                    if donor_path and os.path.exists(donor_path):
                        res = copy_metadata_from_donor(donor_path, str(src), str(out_path))
                    else:
                        res = {"status": "error", "action": "copy_meta", "error": "Doador não encontrado"}
                elif mode == "ai_meta_clean":
                    res = _apply_ai_meta_clean_video(str(src), str(out_path), custom_meta)
                elif mode in ("ai_img_bypass", "ai_img_bypass_forte"):
                    res = process_video_ai_bypass(
                        str(src), str(out_path),
                        "forte" if mode.endswith("_forte") else "invisivel")
                elif mode in ("anti_ocr", "facebook_full"):
                    res = {"status": "skipped",
                           "msg": "Modo disponível apenas para imagens"}
                elif mode == "facebook":
                    # For videos, facebook mode strips all metadata
                    res = process_video(str(src), str(out_path), "remove", None)
                    res["action"] = "facebook_bypass"
                else:
                    res = process_video(str(src), str(out_path), mode, custom_meta)
            else:
                res = {"status": "skipped", "msg": "Formato não suportado"}

            # Some modes (e.g. ai_img_bypass) change the extension — update out_path accordingly
            if res.get("actual_out") and res["actual_out"] != str(out_path):
                out_path = Path(res["actual_out"])
                out_name = out_path.name

            res["file"] = src.name
            res["output"] = out_name
            res["output_size"] = os.path.getsize(out_path) if out_path.exists() else 0
            res["original_size"] = finfo.get("size", 0)
            res["original_meta"] = original_meta

            # Capture NEW metadata AFTER processing
            if out_path.exists():
                res["new_meta"] = get_friendly_metadata(str(out_path))
            else:
                res["new_meta"] = {}

        except Exception as e:
            res = {"status": "error", "file": src.name, "msg": str(e)}

        results.append(res)
        job["results"] = results

    job["status"] = "done"
    job["results"] = results


# ─────────────────────────────────────────────
# PDF Editor (PyMuPDF)
# ─────────────────────────────────────────────
pdf_sessions = {}  # session_id -> {"path": str, "doc": fitz.Document}


def get_pdf_session(session_id):
    import fitz
    s = pdf_sessions.get(session_id)
    if s and os.path.exists(s["path"]):
        if "doc" not in s or s["doc"].is_closed:
            s["doc"] = fitz.open(s["path"])
        return s
    return None


def pdf_snapshot(session_id):
    """Save a snapshot of the current PDF before an edit (for undo)."""
    s = pdf_sessions.get(session_id)
    if not s:
        return
    history = s.setdefault("history", [])
    history_dir = s.get("history_dir") or str(Path(s["path"]).parent / "history")
    os.makedirs(history_dir, exist_ok=True)
    snap_path = os.path.join(history_dir, f"snap_{len(history):04d}.pdf")
    shutil.copy2(s["path"], snap_path)
    history.append(snap_path)
    # Keep max 30 snapshots to save disk space
    if len(history) > 30:
        old = history.pop(0)
        try:
            os.remove(old)
        except OSError:
            pass


# ─────────────────────────────────────────────
# PDF Unlock
# ─────────────────────────────────────────────
QPDF = shutil.which("qpdf") or "/opt/homebrew/bin/qpdf"


def unlock_pdf_pikepdf(input_path, output_path, password=""):
    """Remove PDF password/encryption using pikepdf. Tries common passwords if none given."""
    import pikepdf

    passwords_to_try = [password] if password else [""]
    # Add common Brazilian bank passwords
    common = ["", "123", "1234", "12345", "123456", "000000", "111111"]
    for p in common:
        if p not in passwords_to_try:
            passwords_to_try.append(p)

    last_error = None
    for pwd in passwords_to_try:
        try:
            with pikepdf.open(input_path, password=pwd) as pdf:
                # Save without encryption
                pdf.save(output_path, encryption=False)
            return {"status": "ok", "action": "unlocked", "password_used": pwd or "(vazia)"}
        except pikepdf.PasswordError:
            last_error = "Senha incorreta"
            continue
        except Exception as e:
            last_error = str(e)
            continue

    return {"status": "error", "action": "unlock_failed", "error": last_error or "Senha incorreta — tente informar a senha manualmente"}


def unlock_pdf_qpdf(input_path, output_path, password=""):
    """Fallback: use qpdf CLI to decrypt PDF."""
    cmd = [QPDF, "--decrypt"]
    if password:
        cmd += [f"--password={password}"]
    cmd += [input_path, output_path]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode == 0:
        return {"status": "ok", "action": "unlocked"}
    return {"status": "error", "action": "unlock_failed", "error": r.stderr[:200]}


def unlock_pdf(input_path, output_path, password=""):
    """Try pikepdf first, then qpdf."""
    try:
        result = unlock_pdf_pikepdf(input_path, output_path, password)
        if result["status"] == "ok":
            return result
    except Exception:
        pass
    # Fallback to qpdf
    return unlock_pdf_qpdf(input_path, output_path, password)


def pdf_unlock_job(job_id, files_info, password=""):
    """Background job to unlock multiple PDFs."""
    job = jobs[job_id]
    job["status"] = "processing"
    results = []
    out_dir = OUTPUT_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    for i, finfo in enumerate(files_info):
        job["current"] = i
        src = Path(finfo["path"])
        out_name = src.stem + "_unlocked.pdf"
        out_path = out_dir / out_name

        try:
            res = unlock_pdf(str(src), str(out_path), password)
            res["file"] = src.name
            res["output"] = out_name
            res["output_size"] = os.path.getsize(str(out_path)) if out_path.exists() else 0
            res["original_size"] = finfo.get("size", 0)
        except Exception as e:
            res = {"status": "error", "file": src.name, "error": str(e)}

        results.append(res)
        job["results"] = results
        job["current"] = i + 1

    job["status"] = "done"
    job["results"] = results


# ─────────────────────────────────────────────
# Video AI Bypass
# ─────────────────────────────────────────────

def _apply_ai_meta_clean_video(input_path, output_path, custom_meta=None):
    """Erase AI-generation traces from a video without re-encoding a frame.

    ffmpeg copies the encoded streams verbatim (-c copy), so the picture data
    comes out bit-identical; only the container metadata is rewritten. This is
    the video counterpart of _apply_ai_meta_clean.
    """
    markers = _detect_ai_markers(input_path)
    custom_meta = custom_meta or {}
    dt = (custom_meta.get("date") or random_date())[1]
    iso_date = dt.strftime("%Y-%m-%dT%H:%M:%S")

    # ffmpeg drops every existing tag and sets the date atoms consistently.
    cmd = [
        FFMPEG, "-i", str(input_path), "-map", "0",
        "-map_metadata", "-1", "-c", "copy",
        "-metadata", f"creation_time={iso_date}",
        "-y", str(output_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        return {"status": "error", "action": "ai_meta_clean", "msg": r.stderr[-300:]}

    # The mov muxer silently drops make/model, and stamps its own Encoder tag
    # that gives the processing away. exiftool writes the identity into the
    # QuickTime atoms properly — still without touching the streams.
    args, camera, date_str = _identity_exif_args(custom_meta, video=True)
    subprocess.run([EXIFTOOL, *args, "-overwrite_original", str(output_path)],
                   capture_output=True, text=True, timeout=120)

    stamped = [f for f in IDENTITY_FIELDS if str(custom_meta.get(f) or "").strip()]
    return {
        "status": "ok", "action": "ai_meta_clean",
        "pixels": "intactos — streams copiados sem recodificar",
        "ai_markers_found": ", ".join(markers) if markers else "nenhum",
        "marker_count": len(markers),
        "new_camera": camera, "new_date": date_str[:10],
        "campos_gravados": ", ".join(stamped) if stamped else "câmera padrão",
    }


def process_video_ai_bypass(input_path, output_path, level="invisivel"):
    """Break the fingerprints generative video models leave (Sora, Runway,
    Kling, Veo): frequency-domain artifacts and temporal noise patterns too
    regular to have come off a sensor.

    Unlike a photo there is no lossless path here — touching pixels in a video
    means re-encoding it. At "invisivel" the grain sits near the noise floor
    and the CRF is low enough to be visually lossless; "forte" adds the hue
    shift and micro-sharpening, which do become visible.
    """
    if level == "forte":
        noise = random.randint(3, 8)
        crf = random.randint(17, 24)
        sat = random.uniform(0.97, 1.03)
        vf = (
            f"noise=alls={noise}:allf=t+u,"
            f"hue=s={sat:.3f}:b={random.uniform(-0.03, 0.03):.3f},"
            f"unsharp=3:3:{random.uniform(-0.2, 0.3):.2f}"
        )
    else:
        noise = random.randint(2, 3)
        crf = random.randint(15, 17)
        sat = 1.0
        vf = f"noise=alls={noise}:allf=t+u"

    cmd = [
        FFMPEG, "-i", str(input_path),
        "-vf", vf,
        "-c:v", "libx264", "-crf", str(crf), "-preset", "medium",
        "-c:a", "copy",
        "-map_metadata", "-1",
        "-y", str(output_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        return {"status": "error", "msg": r.stderr[-300:]}
    return {
        "status": "ok", "action": "video_ai_bypass",
        "nivel": level, "noise": noise, "crf": crf, "sat": f"{sat:.3f}"
    }


def video_bypass_job(job_id, files_info):
    job = jobs[job_id]
    job["status"] = "processing"
    results = []
    out_dir = OUTPUT_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    for i, finfo in enumerate(files_info):
        job["current"] = i + 1
        src = Path(finfo["path"])
        out_name = src.stem + "_bypass.mp4"
        out_path = out_dir / out_name
        try:
            res = process_video_ai_bypass(str(src), str(out_path))
            res["file"] = src.name
            res["output"] = out_name
            res["original_size"] = finfo.get("size", 0)
            res["output_size"] = os.path.getsize(str(out_path)) if out_path.exists() else 0
        except Exception as e:
            res = {"status": "error", "file": src.name, "error": str(e)}
        results.append(res)
        job["results"] = results

    job["status"] = "done"
    job["results"] = results


# ─────────────────────────────────────────────
# Text AI Humanizer
# ─────────────────────────────────────────────

def humanize_text_with_claude(text, style="balanced"):
    """Use Anthropic API to rewrite text in a natural human style."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY não configurada no .env")

    import urllib.request as _req
    import json as _json

    style_instructions = {
        "casual": "Tom casual, conversacional, como alguém falando com um amigo. Use contrações, gírias sutis e linguagem do dia a dia.",
        "balanced": "Tom equilibrado: natural e fluente, nem muito formal nem muito casual. Lembra um profissional escrevendo com naturalidade.",
        "formal": "Tom formal mas humano: como um especialista que escreve com clareza sem ser robótico. Evite linguagem de IA.",
    }

    prompt = f"""Reescreva o texto abaixo para soar completamente humano e natural, sem marcas de IA.

Estilo: {style_instructions.get(style, style_instructions['balanced'])}

Regras obrigatórias:
- Varie o comprimento das frases (misture curtas e longas)
- Use conectivos naturais e transições variadas
- Adicione opiniões sutis, incertezas ou nuances pessoais quando couber
- Evite padrões repetitivos ou frases excessivamente perfeitas
- Preserve 100% das informações, dados e argumentos originais
- Mantenha o mesmo idioma do texto original
- Retorne APENAS o texto reescrito, sem comentários ou explicações

TEXTO ORIGINAL:
{text}"""

    payload = _json.dumps({
        "model": "claude-sonnet-4-20250514",
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": prompt}]
    }).encode()

    req = _req.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST"
    )
    with _req.urlopen(req, timeout=60) as resp:
        data = _json.loads(resp.read())

    return data["content"][0]["text"]


# ─────────────────────────────────────────────
# Image Compression
# ─────────────────────────────────────────────

def compress_image_file(input_path, output_path_base, quality=85, max_w=0, max_h=0, output_fmt=""):
    """Compress/resize an image. Returns the final output path (ext may change)."""
    from PIL import Image

    img = Image.open(input_path)
    input_ext = Path(input_path).suffix.lower()

    # Determine output format
    fmt_map = {"jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP", "png": "PNG"}
    if output_fmt:
        out_fmt = fmt_map.get(output_fmt.lower().strip("."), "JPEG")
        out_ext = ".jpg" if out_fmt == "JPEG" else ("." + output_fmt.lower().strip("."))
    else:
        out_fmt = fmt_map.get(input_ext.lstrip("."), "JPEG")
        out_ext = input_ext if input_ext in (".jpg", ".jpeg", ".webp", ".png") else ".jpg"
        if out_ext == ".jpeg":
            out_ext = ".jpg"

    # Convert mode for JPEG
    if out_fmt == "JPEG" and img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    # Resize while preserving aspect ratio
    if max_w or max_h:
        mw = int(max_w) if max_w else 99999
        mh = int(max_h) if max_h else 99999
        img.thumbnail((mw, mh), Image.LANCZOS)

    final_path = str(Path(output_path_base).with_suffix(out_ext))

    if out_fmt == "JPEG":
        img.save(final_path, "JPEG", quality=quality, optimize=True)
    elif out_fmt == "WEBP":
        img.save(final_path, "WEBP", quality=quality, method=6)
    elif out_fmt == "PNG":
        # Map quality 1-100 → compress_level 9-0
        compress_level = max(0, min(9, int((100 - quality) / 11)))
        img.save(final_path, "PNG", optimize=True, compress_level=compress_level)

    return final_path


def compress_job(job_id, files_info, quality, max_w, max_h, output_fmt, renames=None):
    """Background job: compress images, optionally rename."""
    job = jobs[job_id]
    job["status"] = "processing"
    results = []
    out_dir = OUTPUT_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    renames = renames or {}
    for i, finfo in enumerate(files_info):
        job["current"] = i + 1
        src = Path(finfo["path"])
        orig_size = finfo.get("size", 0) or os.path.getsize(str(src))

        # Custom name (without extension — extension added after compression)
        custom_stem = renames.get(finfo["name"], "")
        if custom_stem:
            out_base = str(out_dir / custom_stem)
        else:
            out_base = str(out_dir / (src.stem + "_comprimido"))

        try:
            final_path = compress_image_file(str(src), out_base, quality, max_w, max_h, output_fmt)
            new_size = os.path.getsize(final_path)
            reduction = round((1 - new_size / max(orig_size, 1)) * 100, 1)

            results.append({
                "status": "ok",
                "file": src.name,
                "output": Path(final_path).name,
                "original_size": orig_size,
                "output_size": new_size,
                "reduction": f"{reduction}%"
            })
        except Exception as e:
            results.append({"status": "error", "file": src.name, "error": str(e)})

        job["results"] = results

    job["status"] = "done"
    job["results"] = results


# ─────────────────────────────────────────────
# API Endpoints
# ─────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/pdf-editor")
def pdf_editor():
    return send_from_directory(".", "pdf-editor.html")


@app.route("/api/upload", methods=["POST"])
def upload_files():
    """Upload files for processing."""
    uploaded = request.files.getlist("files")
    if not uploaded:
        return jsonify({"error": "Nenhum arquivo enviado"}), 400

    job_id = str(uuid.uuid4())[:8]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    files_info = []
    for f in uploaded:
        if not f.filename:
            continue
        safe_name = f.filename.replace("/", "_").replace("\\", "_")
        save_path = job_dir / safe_name
        f.save(str(save_path))
        meta = get_file_metadata(str(save_path))
        files_info.append({
            "name": safe_name,
            "path": str(save_path),
            "size": os.path.getsize(str(save_path)),
            "metadata": meta
        })

    return jsonify({"job_id": job_id, "files": files_info})


@app.route("/api/upload-pdf", methods=["POST"])
def upload_pdfs():
    """Upload PDFs for batch unlocking."""
    uploaded = request.files.getlist("files")
    if not uploaded:
        return jsonify({"error": "Nenhum arquivo enviado"}), 400

    job_id = str(uuid.uuid4())[:8]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    files_info = []
    for f in uploaded:
        if not f.filename:
            continue
        safe_name = f.filename.replace("/", "_").replace("\\", "_")
        if not safe_name.lower().endswith(".pdf"):
            continue
        save_path = job_dir / safe_name
        f.save(str(save_path))
        files_info.append({
            "name": safe_name,
            "path": str(save_path),
            "size": os.path.getsize(str(save_path))
        })

    if not files_info:
        return jsonify({"error": "Nenhum PDF encontrado"}), 400

    return jsonify({"job_id": job_id, "files": files_info, "count": len(files_info)})


@app.route("/api/unlock-pdf", methods=["POST"])
def start_unlock_pdf():
    """Start PDF unlock job."""
    data = request.json
    job_id = data.get("job_id", str(uuid.uuid4())[:8])
    files_info = data.get("files", [])
    password = data.get("password", "")

    if not files_info:
        return jsonify({"error": "Nenhum arquivo"}), 400

    jobs[job_id] = {
        "status": "queued",
        "total": len(files_info),
        "current": 0,
        "results": []
    }

    t = threading.Thread(target=pdf_unlock_job, args=(job_id, files_info, password))
    t.daemon = True
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/api/compress", methods=["POST"])
def start_compress():
    """Start image compression + optional rename job."""
    data = request.json
    job_id = data.get("job_id") or str(uuid.uuid4())[:8]
    files_info = data.get("files", [])
    quality = max(1, min(100, int(data.get("quality", 85))))
    max_w = int(data.get("max_width") or 0)
    max_h = int(data.get("max_height") or 0)
    output_fmt = (data.get("format") or "").lower().strip(".")
    renames = data.get("renames", {})  # {original_filename: desired_stem_without_ext}

    if not files_info:
        return jsonify({"error": "Nenhum arquivo"}), 400

    jobs[job_id] = {"status": "queued", "total": len(files_info), "current": 0, "results": []}
    t = threading.Thread(target=compress_job, args=(job_id, files_info, quality, max_w, max_h, output_fmt, renames))
    t.daemon = True
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/video-bypass", methods=["POST"])
def start_video_bypass():
    """Start AI-bypass re-encode for videos."""
    data = request.json
    job_id = data.get("job_id") or str(uuid.uuid4())[:8]
    files_info = data.get("files", [])
    if not files_info:
        return jsonify({"error": "Nenhum arquivo"}), 400
    jobs[job_id] = {"status": "queued", "total": len(files_info), "current": 0, "results": []}
    t = threading.Thread(target=video_bypass_job, args=(job_id, files_info))
    t.daemon = True
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/humanize-text", methods=["POST"])
def api_humanize_text():
    """Humanize AI-generated text using Claude API."""
    data = request.json
    text = (data.get("text") or "").strip()
    style = data.get("style", "balanced")
    if not text:
        return jsonify({"error": "Texto vazio"}), 400
    if len(text) > 50000:
        return jsonify({"error": "Texto muito longo (máx 50.000 caracteres)"}), 400
    try:
        result = humanize_text_with_claude(text, style)
        return jsonify({
            "result": result,
            "original_chars": len(text),
            "result_chars": len(result),
            "original_words": len(text.split()),
            "result_words": len(result.split()),
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": f"Erro na API: {str(e)[:200]}"}), 500


@app.route("/api/upload-donor", methods=["POST"])
def upload_donor():
    """Upload a donor image whose metadata will be copied to target images."""
    f = request.files.get("donor")
    if not f or not f.filename:
        return jsonify({"error": "Nenhum arquivo enviado"}), 400

    donor_id = str(uuid.uuid4())[:8]
    donor_dir = UPLOAD_DIR / ("donor_" + donor_id)
    donor_dir.mkdir(parents=True, exist_ok=True)

    safe_name = f.filename.replace("/", "_").replace("\\", "_")
    save_path = donor_dir / safe_name
    f.save(str(save_path))

    # Read rich metadata via exiftool
    meta_rich = get_all_metadata_exiftool(str(save_path))
    meta_friendly = get_friendly_metadata(str(save_path))

    donors[donor_id] = str(save_path)

    return jsonify({
        "donor_id": donor_id,
        "filename": safe_name,
        "metadata": meta_friendly,
        "metadata_full": meta_rich,
        "tag_count": len(meta_rich)
    })


@app.route("/api/donor-meta/<donor_id>")
def donor_meta(donor_id):
    """Get metadata of uploaded donor file."""
    path = donors.get(donor_id)
    if not path or not os.path.exists(path):
        return jsonify({"error": "Doador não encontrado"}), 404
    meta = get_all_metadata_exiftool(path)
    return jsonify({"metadata": meta, "tag_count": len(meta)})


@app.route("/api/upload-folder", methods=["POST"])
def upload_folder_path():
    """Process files from a local folder path."""
    data = request.json
    folder = data.get("path", "")
    if not folder or not os.path.isdir(folder):
        return jsonify({"error": "Pasta não encontrada"}), 400

    job_id = str(uuid.uuid4())[:8]
    files_info = []

    for f in Path(folder).rglob("*"):
        if f.suffix.lower() in IMAGE_EXTS | VIDEO_EXTS:
            meta = get_file_metadata(str(f))
            files_info.append({
                "name": f.name,
                "path": str(f),
                "size": os.path.getsize(str(f)),
                "metadata": meta
            })

    if not files_info:
        return jsonify({"error": "Nenhum arquivo de mídia encontrado na pasta"}), 400

    return jsonify({"job_id": job_id, "files": files_info})


@app.route("/api/process", methods=["POST"])
def start_processing():
    """Start processing uploaded files."""
    data = request.json
    job_id = data.get("job_id", str(uuid.uuid4())[:8])
    mode = data.get("mode", "remove")  # remove | replace | facebook
    files_info = data.get("files", [])
    custom_meta = {}

    if data.get("camera"):
        custom_meta["camera"] = data["camera"]
    if data.get("software"):
        custom_meta["software"] = data["software"]
    if data.get("date"):
        try:
            dt = datetime.strptime(data["date"], "%Y-%m-%d")
            dt = dt.replace(hour=random.randint(8, 20), minute=random.randint(0, 59))
            custom_meta["date"] = (dt.strftime("%Y:%m:%d %H:%M:%S"), dt)
        except ValueError:
            pass
    if data.get("lat") and data.get("lon"):
        try:
            custom_meta["gps"] = (float(data["lat"]), float(data["lon"]), "Custom")
        except ValueError:
            pass
    for field in IDENTITY_FIELDS:
        if str(data.get(field) or "").strip():
            custom_meta[field] = str(data[field]).strip()

    # Copy metadata mode: resolve donor path
    donor_path = None
    if mode == "copy_meta":
        donor_id = data.get("donor_id")
        if donor_id:
            donor_path = donors.get(donor_id)
        if not donor_path or not os.path.exists(str(donor_path)):
            return jsonify({"error": "Arquivo doador não encontrado. Faça o upload do doador primeiro."}), 400

    jobs[job_id] = {
        "status": "queued",
        "total": len(files_info),
        "current": 0,
        "results": []
    }

    t = threading.Thread(target=process_job, args=(job_id, files_info, mode, custom_meta or None, donor_path))
    t.daemon = True
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job não encontrado"}), 404
    return jsonify(job)


@app.route("/api/download/<job_id>/<filename>")
def download_file(job_id, filename):
    file_path = OUTPUT_DIR / job_id / filename
    if not file_path.exists():
        return jsonify({"error": "Arquivo não encontrado"}), 404
    return send_file(str(file_path), as_attachment=True)


@app.route("/api/download-all/<job_id>")
def download_all(job_id):
    job_dir = OUTPUT_DIR / job_id
    if not job_dir.exists():
        return jsonify({"error": "Job não encontrado"}), 404

    zip_path = OUTPUT_DIR / f"{job_id}.zip"
    shutil.make_archive(str(zip_path).replace(".zip", ""), "zip", str(job_dir))
    return send_file(str(zip_path), as_attachment=True, download_name="metadados_limpos.zip")


@app.route("/api/verify/<job_id>/<filename>")
def verify_metadata(job_id, filename):
    """Check metadata of processed file."""
    file_path = OUTPUT_DIR / job_id / filename
    if not file_path.exists():
        return jsonify({"error": "Arquivo não encontrado"}), 404
    meta = get_file_metadata(str(file_path))
    return jsonify(meta)


# ─────────────────────────────────────────────
# Extension API Endpoints
# ─────────────────────────────────────────────

@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "version": "1.0"})


def download_url(url, dest_dir):
    """Download a file from URL to dest_dir. Returns (filepath, filename)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "image/*,video/*,*/*",
        "Referer": url,
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            # Get filename from URL or Content-Disposition
            content_disp = resp.headers.get("Content-Disposition", "")
            if "filename=" in content_disp:
                fname = content_disp.split("filename=")[-1].strip('"\'')
            else:
                fname = url.split("?")[0].split("/")[-1]
                if not fname or "." not in fname:
                    ct = resp.headers.get("Content-Type", "image/jpeg")
                    ext_map = {
                        "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
                        "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tiff",
                        "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
                    }
                    ext = ext_map.get(ct.split(";")[0].strip(), ".bin")
                    fname = f"media_{uuid.uuid4().hex[:8]}{ext}"
            # Sanitize
            fname = re.sub(r'[^\w\-.]', '_', fname)[:200]
            dest = Path(dest_dir) / fname
            with open(str(dest), "wb") as f:
                shutil.copyfileobj(resp, f)
            return str(dest), fname
    except Exception as e:
        raise ValueError(f"Falha ao baixar {url[:80]}: {e}")


def pipeline_job(job_id, urls, metadata_mode, convert_webp, webp_quality,
                 resize_opts, custom_meta, save_to_drive=False, drive_folder="Media Processada"):
    """Background pipeline: download URLs -> process metadata -> convert -> resize -> drive."""
    job = jobs[job_id]
    job["status"] = "processing"
    results = []
    dl_dir = UPLOAD_DIR / job_id
    out_dir = OUTPUT_DIR / job_id
    dl_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    for i, url in enumerate(urls):
        job["current"] = i + 1
        try:
            # 1. Download
            src_path, fname = download_url(url, str(dl_dir))
            ext = Path(fname).suffix.lower()
            original_meta = get_friendly_metadata(src_path)

            # 2. Process metadata
            out_name = Path(fname).stem + "_processed" + ext
            out_path = str(out_dir / out_name)

            if ext in IMAGE_EXTS:
                if metadata_mode == "facebook":
                    res = process_image_facebook(src_path, out_path)
                else:
                    mode = "remove" if metadata_mode == "remove" else "replace"
                    res = process_image(src_path, out_path, mode, custom_meta or None)
            elif ext in VIDEO_EXTS:
                if metadata_mode == "facebook":
                    res = process_video(src_path, out_path, "remove", None)
                    res["action"] = "facebook_bypass"
                else:
                    mode = "remove" if metadata_mode == "remove" else "replace"
                    res = process_video(src_path, out_path, mode, custom_meta or None)
            else:
                # Unknown format — just copy
                shutil.copy2(src_path, out_path)
                res = {"status": "ok", "action": "copied"}

            # 3. Convert to WebP (images only)
            if convert_webp and ext in IMAGE_EXTS and ext != ".gif":
                from PIL import Image as PILImage
                webp_name = Path(fname).stem + "_processed.webp"
                webp_path = str(out_dir / webp_name)
                img = PILImage.open(out_path)
                if img.mode in ("RGBA", "LA", "PA"):
                    img.save(webp_path, "WEBP", quality=webp_quality, lossless=False)
                else:
                    img.save(webp_path, "WEBP", quality=webp_quality)
                # Replace output with webp
                os.remove(out_path)
                out_path = webp_path
                out_name = webp_name

            # 4. Resize (images only)
            if resize_opts and ext in IMAGE_EXTS:
                from PIL import Image as PILImage
                img = PILImage.open(out_path)
                w = resize_opts.get("width", 0)
                h = resize_opts.get("height", 0)
                if w or h:
                    if resize_opts.get("maintain_aspect", True):
                        target_w = w or 99999
                        target_h = h or 99999
                        img.thumbnail((target_w, target_h), PILImage.LANCZOS)
                    else:
                        if w and h:
                            img = img.resize((w, h), PILImage.LANCZOS)
                    save_ext = Path(out_path).suffix.lower()
                    save_image_lossless(img, out_path, save_ext)

            new_meta = get_friendly_metadata(out_path)
            res["file"] = fname
            res["output"] = Path(out_path).name
            res["original_size"] = os.path.getsize(src_path)
            res["output_size"] = os.path.getsize(out_path)
            res["original_meta"] = original_meta
            res["new_meta"] = new_meta
            res["url"] = url

        except Exception as e:
            res = {"status": "error", "file": url.split("/")[-1][:60], "msg": str(e), "url": url}

        results.append(res)
        job["results"] = results

    # Upload to Google Drive if requested
    if save_to_drive:
        service = get_drive_service()
        if service:
            try:
                folder_id = drive_find_or_create_folder(service, drive_folder)
                drive_links = []
                for r in results:
                    if r.get("status") == "ok" and r.get("output"):
                        fpath = str(out_dir / r["output"])
                        if os.path.exists(fpath):
                            link_info = drive_upload_file(service, fpath, folder_id)
                            r["drive_link"] = link_info["link"]
                            drive_links.append(link_info)
                job["drive_links"] = drive_links
            except Exception as e:
                job["drive_error"] = str(e)

    job["status"] = "done"
    job["results"] = results


@app.route("/api/process-pipeline", methods=["POST", "OPTIONS"])
def process_pipeline():
    """Extension endpoint: download URLs, process metadata, convert, resize."""
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.json
    urls = data.get("urls", [])
    if not urls:
        return jsonify({"error": "Nenhuma URL fornecida"}), 400

    job_id = str(uuid.uuid4())[:8]
    metadata_mode = data.get("metadata_mode", "remove")
    convert_webp = data.get("convert_webp", False)
    webp_quality = data.get("webp_quality", 85)
    resize_opts = data.get("resize")
    custom_meta = {}

    cm = data.get("custom_meta", {})
    if cm.get("camera"):
        custom_meta["camera"] = cm["camera"]
    if cm.get("software"):
        custom_meta["software"] = cm["software"]
    if cm.get("date"):
        try:
            dt = datetime.strptime(cm["date"], "%Y-%m-%d")
            dt = dt.replace(hour=random.randint(8, 20), minute=random.randint(0, 59))
            custom_meta["date"] = (dt.strftime("%Y:%m:%d %H:%M:%S"), dt)
        except ValueError:
            pass
    if cm.get("lat") and cm.get("lon"):
        try:
            custom_meta["gps"] = (float(cm["lat"]), float(cm["lon"]), "Custom")
        except ValueError:
            pass

    jobs[job_id] = {
        "status": "queued",
        "total": len(urls),
        "current": 0,
        "results": []
    }

    save_to_drive = data.get("save_to_drive", False)
    drive_folder = data.get("drive_folder", "Media Processada")

    t = threading.Thread(target=pipeline_job, args=(
        job_id, urls, metadata_mode, convert_webp, webp_quality,
        resize_opts, custom_meta or None, save_to_drive, drive_folder
    ))
    t.daemon = True
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/api/upload-drive", methods=["POST", "OPTIONS"])
def upload_drive():
    """Upload processed files from a job to Google Drive."""
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.json
    job_id = data.get("job_id")
    folder_name = data.get("folder_name", "Media Processada")

    if not job_id:
        return jsonify({"error": "job_id obrigatorio"}), 400

    service = get_drive_service()
    if not service:
        return jsonify({"error": "Google Drive nao configurado. Coloque drive_credentials.json na pasta do projeto."}), 400

    job_dir = OUTPUT_DIR / job_id
    if not job_dir.exists():
        return jsonify({"error": "Job nao encontrado"}), 404

    try:
        folder_id = drive_find_or_create_folder(service, folder_name)
        links = []
        for f in job_dir.iterdir():
            if f.is_file():
                info = drive_upload_file(service, str(f), folder_id)
                links.append(info)
        return jsonify({"success": True, "files": links, "count": len(links)})
    except Exception as e:
        return jsonify({"error": f"Erro ao enviar para Drive: {e}"}), 500


# ─────────────────────────────────────────────
# PDF Editor Endpoints
# ─────────────────────────────────────────────

@app.route("/api/pdf-edit/open", methods=["POST"])
def pdf_edit_open():
    """Upload a PDF for editing. Returns session_id and page count."""
    import fitz
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "Nenhum arquivo"}), 400

    session_id = str(uuid.uuid4())[:10]
    save_dir = UPLOAD_DIR / ("pdfedit_" + session_id)
    save_dir.mkdir(parents=True, exist_ok=True)
    safe_name = (f.filename or "document.pdf").replace("/", "_")
    save_path = save_dir / safe_name
    f.save(str(save_path))

    # Try to open (may need password)
    password = request.form.get("password", "")
    try:
        doc = fitz.open(str(save_path))
        if doc.needs_pass:
            if not doc.authenticate(password):
                return jsonify({"error": "Senha incorreta"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    # Save a working copy
    work_path = save_dir / ("work_" + safe_name)
    doc.save(str(work_path))
    doc.close()

    pdf_sessions[session_id] = {
        "path": str(work_path),
        "original": str(save_path),
        "name": safe_name,
        "history": [],       # stack of snapshot paths (for undo)
        "history_dir": str(save_dir / "history"),
    }
    os.makedirs(str(save_dir / "history"), exist_ok=True)

    doc2 = fitz.open(str(work_path))
    page_count = doc2.page_count
    doc2.close()

    return jsonify({"session_id": session_id, "page_count": page_count, "filename": safe_name})


@app.route("/api/pdf-edit/page/<session_id>/<int:page_num>")
def pdf_edit_page(session_id, page_num):
    """Render a page as PNG image (base64) and return word positions."""
    import fitz, base64
    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404

    doc = fitz.open(s["path"])
    if page_num < 0 or page_num >= doc.page_count:
        doc.close()
        return jsonify({"error": "Página inválida"}), 400

    page = doc[page_num]
    # Render at 2x for crispness
    mat = fitz.Matrix(2, 2)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    img_bytes = pix.tobytes("png")
    img_b64 = base64.b64encode(img_bytes).decode()

    # Get words with positions (scaled x2)
    words = []
    for w in page.get_text("words"):
        x0, y0, x1, y1, text, block_no, line_no, word_no = w
        words.append({
            "x0": x0 * 2, "y0": y0 * 2,
            "x1": x1 * 2, "y1": y1 * 2,
            "text": text,
            "block": block_no, "line": line_no, "word": word_no
        })

    page_w = page.rect.width * 2
    page_h = page.rect.height * 2
    doc.close()

    return jsonify({
        "image": img_b64,
        "width": page_w,
        "height": page_h,
        "words": words
    })


@app.route("/api/pdf-edit/word-info/<session_id>/<int:page_num>", methods=["POST"])
def pdf_edit_word_info(session_id, page_num):
    """Get font info for a word at given coordinates (unscaled PDF coords)."""
    import fitz
    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404

    data = request.json
    x, y = data.get("x", 0), data.get("y", 0)  # PDF coords (unscaled)

    doc = fitz.open(s["path"])
    page = doc[page_num]

    # Search for text spans at this position
    best = None
    best_area = float("inf")
    blocks = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]
    for block in blocks:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                r = fitz.Rect(span["bbox"])
                if r.contains(fitz.Point(x, y)):
                    area = r.width * r.height
                    if area < best_area:
                        best_area = area
                        best = span

    doc.close()
    if not best:
        return jsonify({"error": "Nenhum texto encontrado neste ponto"})

    return jsonify({
        "text": best["text"],
        "font": best["font"],
        "size": round(best["size"], 1),
        "color": best["color"],
        "bbox": list(best["bbox"]),
        "flags": best["flags"]
    })


def _get_bg_color(page, rect):
    """Sample background color from the area being replaced."""
    import fitz
    # Render a small region and sample the corner pixel
    clip = fitz.Rect(rect.x0 - 2, rect.y0 - 2, rect.x0 + 4, rect.y0 + 4)
    clip = clip & page.rect
    if clip.is_empty:
        return (1, 1, 1)
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(1, 1))
    samples = pix.samples
    if len(samples) >= 3:
        return (samples[0] / 255.0, samples[1] / 255.0, samples[2] / 255.0)
    return (1, 1, 1)


SYSTEM_FONT_MAP = {
    "arial":              "/System/Library/Fonts/Supplemental/Arial.ttf",
    "arialbold":          "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "arialnarrow":        "/System/Library/Fonts/Supplemental/Arial Narrow.ttf",
    "arialnarrowbold":    "/System/Library/Fonts/Supplemental/Arial Narrow Bold Italic.ttf",
    "times":              "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "timesbold":          "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
    "courier":            "/System/Library/Fonts/Supplemental/Courier New.ttf",
    "courierbold":        "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    "helvetica":          "/System/Library/Fonts/Helvetica.ttc",
    "georgia":            "/System/Library/Fonts/Supplemental/Georgia.ttf",
    "verdana":            "/System/Library/Fonts/Supplemental/Verdana.ttf",
    "trebuchet":          "/System/Library/Fonts/Supplemental/Trebuchet MS.ttf",
    "calibri":            "/Library/Fonts/Calibri.ttf",
}


def _find_system_font(span_font_name):
    """Try to find a system font file that matches the span font name."""
    import fitz
    fn = span_font_name.lower().replace("-", "").replace(" ", "").replace("+", "")
    # strip subset prefix like "2DE5IB"
    fn = fn.split("+")[-1]

    # Direct match
    for key, path in SYSTEM_FONT_MAP.items():
        if key in fn or fn in key:
            if os.path.exists(path):
                try:
                    return fitz.Font(fontfile=path)
                except Exception:
                    pass

    # Fuzzy: ArialMT → arial, ArialNarrow-Bold → arialnarrowbold
    fn_simple = ''.join(c for c in fn if c.isalpha())
    for key, path in SYSTEM_FONT_MAP.items():
        key_simple = key.replace("-", "").replace(" ", "")
        if key_simple in fn_simple or fn_simple in key_simple:
            if os.path.exists(path):
                try:
                    return fitz.Font(fontfile=path)
                except Exception:
                    pass
    return None


def _extract_embedded_font(doc, page, span_font_name):
    """Try to extract the embedded font bytes that match span_font_name."""
    import fitz
    try:
        fonts = page.get_fonts(full=True)
        for xref, ext, ftype, basefont, name, encoding, *_ in fonts:
            clean_base = basefont.split("+")[-1].lower()
            clean_span = span_font_name.split("+")[-1].lower()
            if clean_span in clean_base or clean_base in clean_span:
                if xref > 0:
                    font_data = doc.extract_font(xref)
                    content = font_data[3] if len(font_data) > 3 else b""
                    if content:
                        return fitz.Font(fontbuffer=content)
    except Exception:
        pass
    return None


def _insert_text_preserve_font(page, doc, point, text, span_font_name, font_size, color):
    """Insert text using: 1) embedded font, 2) system font, 3) built-in fallback."""
    import fitz

    # 1. Try embedded font from PDF
    font = _extract_embedded_font(doc, page, span_font_name)

    # 2. Try system font
    if not font:
        font = _find_system_font(span_font_name)

    if font:
        try:
            page.insert_text(point, text, font=font, fontsize=font_size, color=color)
            return
        except Exception:
            pass

    # 3. Fall back to MuPDF built-in fonts
    fn = span_font_name.lower()
    if "bold" in fn and ("italic" in fn or "oblique" in fn):
        builtin = "hebi"
    elif "bold" in fn:
        builtin = "hebo"
    elif "italic" in fn or "oblique" in fn:
        builtin = "heit"
    elif "times" in fn or "roman" in fn:
        builtin = "tiro"
    elif "courier" in fn or "mono" in fn:
        builtin = "cour"
    else:
        builtin = "helv"

    try:
        page.insert_text(point, text, fontname=builtin, fontsize=font_size, color=color)
    except Exception:
        page.insert_text(point, text, fontsize=font_size, color=color)


@app.route("/api/pdf-edit/replace", methods=["POST"])
def pdf_edit_replace():
    """Replace text in the PDF at given bbox with new text, preserving font/size/color."""
    import fitz
    data = request.json
    session_id = data.get("session_id")
    page_num = data.get("page", 0)
    new_text = data.get("new_text", "")
    font_name = data.get("font", "Helvetica")
    font_size = data.get("size", 12)
    color_int = data.get("color", 0)
    bbox = data.get("bbox")

    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404

    doc = fitz.open(s["path"])
    page = doc[page_num]

    color = (((color_int >> 16) & 0xFF) / 255.0,
             ((color_int >> 8) & 0xFF) / 255.0,
             (color_int & 0xFF) / 255.0)

    rect = fitz.Rect(bbox)
    bg = _get_bg_color(page, rect)

    page.add_redact_annot(rect, fill=bg)
    page.apply_redactions()

    # If new_text is empty string → erase mode (just redact, don't insert)
    if new_text:
        insert_pt = fitz.Point(rect.x0, rect.y1 - 1)
        _insert_text_preserve_font(page, doc, insert_pt, new_text, font_name, font_size, color)

    pdf_snapshot(session_id)
    doc.save(s["path"], incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()
    return jsonify({"status": "ok", "action": "replaced" if new_text else "erased"})


@app.route("/api/pdf-edit/erase", methods=["POST"])
def pdf_edit_erase():
    """Erase (delete) text in the PDF at given bbox — redact with background color, no replacement."""
    import fitz
    data = request.json
    session_id = data.get("session_id")
    page_num = data.get("page", 0)
    bbox = data.get("bbox")

    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404

    doc = fitz.open(s["path"])
    page = doc[page_num]
    rect = fitz.Rect(bbox)
    bg = _get_bg_color(page, rect)
    page.add_redact_annot(rect, fill=bg)
    page.apply_redactions()
    pdf_snapshot(session_id)
    doc.save(s["path"], incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()
    return jsonify({"status": "ok", "action": "erased"})


@app.route("/api/pdf-edit/move", methods=["POST"])
def pdf_edit_move():
    """Move text from old_bbox to new position, preserving font/size/color."""
    import fitz
    data = request.json
    session_id = data.get("session_id")
    page_num = data.get("page", 0)
    old_bbox = data.get("old_bbox")   # [x0,y0,x1,y1] PDF coords
    new_x = data.get("new_x")         # new baseline-left x (PDF coord)
    new_y = data.get("new_y")         # new baseline y (PDF coord)

    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404

    doc = fitz.open(s["path"])
    page = doc[page_num]

    old_rect = fitz.Rect(old_bbox)

    # 1. Read font info from old position
    span_font = "Helvetica"
    font_size = 10.0
    color = (0, 0, 0)
    text_to_move = ""
    blocks = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]
    for block in blocks:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                sr = fitz.Rect(span["bbox"])
                if sr.intersects(old_rect):
                    span_font = span.get("font", "Helvetica")
                    font_size = span["size"]
                    c = span["color"]
                    color = (((c >> 16) & 0xFF) / 255.0,
                             ((c >> 8) & 0xFF) / 255.0,
                             (c & 0xFF) / 255.0)
                    if not text_to_move:
                        text_to_move = span["text"]

    # Fallback: read from words if spans didn't give text
    if not text_to_move:
        for w in page.get_text("words"):
            wr = fitz.Rect(w[:4])
            if wr.intersects(old_rect):
                text_to_move = w[4]
                break

    if not text_to_move:
        doc.close()
        return jsonify({"error": "Texto não encontrado na posição original"}), 400

    # 2. Redact original position
    bg = _get_bg_color(page, old_rect)
    page.add_redact_annot(old_rect, fill=bg)
    page.apply_redactions()

    # 3. Insert at new position
    insert_pt = fitz.Point(new_x, new_y)
    _insert_text_preserve_font(page, doc, insert_pt, text_to_move, span_font, font_size, color)

    pdf_snapshot(session_id)
    doc.save(s["path"], incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()
    return jsonify({"status": "ok", "action": "moved", "text": text_to_move})


@app.route("/api/pdf-edit/undo/<session_id>", methods=["POST"])
def pdf_edit_undo(session_id):
    """Restore the last snapshot (undo last edit)."""
    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404
    history = s.get("history", [])
    if not history:
        return jsonify({"error": "Nenhuma edição para desfazer"}), 400
    snap_path = history.pop()
    shutil.copy2(snap_path, s["path"])
    try:
        os.remove(snap_path)
    except OSError:
        pass
    return jsonify({"status": "ok", "remaining": len(history)})


@app.route("/api/pdf-edit/history/<session_id>")
def pdf_edit_history(session_id):
    """Return number of undo steps available."""
    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"steps": 0})
    return jsonify({"steps": len(s.get("history", []))})


@app.route("/api/pdf-edit/download/<session_id>")
def pdf_edit_download(session_id):
    """Download the edited PDF."""
    s = pdf_sessions.get(session_id)
    if not s or not os.path.exists(s["path"]):
        return jsonify({"error": "Sessão não encontrada"}), 404
    name = Path(s["name"]).stem + "_editado.pdf"
    return send_file(s["path"], as_attachment=True, download_name=name)


@app.route("/api/pdf-edit/find-replace", methods=["POST"])
def pdf_edit_find_replace():
    """Find all occurrences of a text across the whole PDF and replace them.
    Preserves the font, size and color of the original text at each location."""
    import fitz
    data = request.json
    session_id = data.get("session_id")
    find_text = data.get("find", "").strip()
    replace_text = data.get("replace", "").strip()
    pages_only = data.get("pages")  # None = all pages, or list of page numbers

    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404
    if not find_text:
        return jsonify({"error": "Texto de busca vazio"}), 400

    doc = fitz.open(s["path"])
    total_replaced = 0
    pages_affected = []

    page_range = pages_only if pages_only else range(doc.page_count)

    for pnum in page_range:
        page = doc[pnum]
        hits = page.search_for(find_text, quads=False)
        if not hits:
            continue

        pages_affected.append(pnum)

        # Get text dict once per page for font extraction
        blocks = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]

        for rect in hits:
            # Find font info for this hit
            span_font = "Helvetica"
            font_size = 10.0
            color = (0, 0, 0)
            found = False
            for block in blocks:
                if block.get("type") != 0 or found:
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        sr = fitz.Rect(span["bbox"])
                        if sr.intersects(rect):
                            font_size = span["size"]
                            c = span["color"]
                            color = (((c >> 16) & 0xFF) / 255.0,
                                     ((c >> 8) & 0xFF) / 255.0,
                                     (c & 0xFF) / 255.0)
                            span_font = span.get("font", "Helvetica")
                            found = True
                            break
                    if found:
                        break

            # Sample background color, redact, then insert with embedded font
            bg = _get_bg_color(page, rect)
            page.add_redact_annot(rect, fill=bg)
            page.apply_redactions()

            insert_pt = fitz.Point(rect.x0, rect.y1 - 1)
            try:
                _insert_text_preserve_font(page, doc, insert_pt, replace_text, span_font, font_size, color)
            except Exception:
                page.insert_text(insert_pt, replace_text,
                                 fontsize=font_size,
                                 color=color)
            total_replaced += 1

    pdf_snapshot(session_id)
    doc.save(s["path"], incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()

    return jsonify({
        "status": "ok",
        "replaced": total_replaced,
        "pages": pages_affected
    })


@app.route("/api/pdf-edit/search", methods=["POST"])
def pdf_edit_search():
    """Return bounding rects of all occurrences of a query on a page (PDF coords)."""
    import fitz
    data = request.json
    s = pdf_sessions.get(data.get("session_id"))
    if not s:
        return jsonify({"rects": []})
    query = data.get("query", "").strip()
    page_num = data.get("page", 0)
    if not query:
        return jsonify({"rects": []})
    doc = fitz.open(s["path"])
    page = doc[page_num]
    hits = page.search_for(query)
    rects = [[r.x0, r.y0, r.x1, r.y1] for r in hits]
    doc.close()
    return jsonify({"rects": rects, "count": len(rects)})


@app.route("/api/pdf-edit/add-text", methods=["POST"])
def pdf_edit_add_text():
    """Add free text at a given position on a page."""
    import fitz
    data = request.json
    session_id = data.get("session_id")
    page_num = data.get("page", 0)
    x = data.get("x", 100)          # PDF coords (unscaled)
    y = data.get("y", 100)
    text = data.get("text", "")
    font_size = data.get("size", 12)
    color_hex = data.get("color", "#000000").lstrip("#")
    bold = data.get("bold", False)

    s = pdf_sessions.get(session_id)
    if not s:
        return jsonify({"error": "Sessão não encontrada"}), 404
    if not text:
        return jsonify({"error": "Texto vazio"}), 400

    # Parse color
    try:
        r = int(color_hex[0:2], 16) / 255.0
        g = int(color_hex[2:4], 16) / 255.0
        b = int(color_hex[4:6], 16) / 255.0
    except Exception:
        r, g, b = 0, 0, 0

    doc = fitz.open(s["path"])
    page = doc[page_num]
    font_name = "hebo" if bold else "helv"
    page.insert_text(fitz.Point(x, y), text,
                     fontname=font_name,
                     fontsize=font_size,
                     color=(r, g, b))
    pdf_snapshot(session_id)
    doc.save(s["path"], incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()

    return jsonify({"status": "ok"})


@app.route("/api/drive-status")
def drive_status():
    """Check if Google Drive is configured."""
    service = get_drive_service()
    return jsonify({"configured": service is not None})


@app.route("/api/extract-links", methods=["POST", "OPTIONS"])
def extract_links():
    """Extract media URLs from a page URL (Instagram, TikTok, Facebook, etc.)."""
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL não fornecida"}), 400

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,*/*",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    }

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        return jsonify({"error": f"Falha ao acessar URL: {e}"}), 400

    media = []
    seen = set()

    def add_media(u, mtype="image", source=""):
        if not u or u in seen or len(u) < 10:
            return
        if u.startswith("//"):
            u = "https:" + u
        elif u.startswith("/"):
            from urllib.parse import urlparse
            parsed = urlparse(url)
            u = f"{parsed.scheme}://{parsed.netloc}{u}"
        # Filter out tiny/tracking
        skip_patterns = ["1x1", "pixel", "spacer", "blank", "data:image", ".svg", "emoji"]
        if any(p in u.lower() for p in skip_patterns):
            return
        seen.add(u)
        media.append({"url": u, "type": mtype, "source": source})

    # og:image, og:video
    for match in re.finditer(r'<meta[^>]+property=["\']og:(image|video)["\'][^>]+content=["\'](.*?)["\']', html, re.I):
        mtype = "image" if match.group(1) == "image" else "video"
        add_media(match.group(2), mtype, "og:" + match.group(1))
    # Also reversed attribute order
    for match in re.finditer(r'<meta[^>]+content=["\'](.*?)["\'][^>]+property=["\']og:(image|video)["\']', html, re.I):
        mtype = "image" if match.group(2) == "image" else "video"
        add_media(match.group(1), mtype, "og:" + match.group(2))

    # twitter:image
    for match in re.finditer(r'<meta[^>]+(?:name|property)=["\']twitter:image["\'][^>]+content=["\'](.*?)["\']', html, re.I):
        add_media(match.group(1), "image", "twitter:image")

    # img src
    for match in re.finditer(r'<img[^>]+src=["\'](.*?)["\']', html, re.I):
        add_media(match.group(1), "image", "img")

    # video src and source src
    for match in re.finditer(r'<(?:video|source)[^>]+src=["\'](.*?)["\']', html, re.I):
        add_media(match.group(1), "video", "video")

    # srcset
    for match in re.finditer(r'srcset=["\'](.*?)["\']', html, re.I):
        for part in match.group(1).split(","):
            src = part.strip().split()[0]
            if src:
                add_media(src, "image", "srcset")

    # JSON-LD / data in scripts (Instagram, TikTok embed data)
    for match in re.finditer(r'"(https?://[^"]+\.(?:jpg|jpeg|png|webp|mp4|mov)[^"]*)"', html, re.I):
        add_media(match.group(1), "video" if match.group(1).lower().endswith((".mp4", ".mov")) else "image", "json")

    # High-res image patterns common in social media
    for match in re.finditer(r'"(https?://(?:scontent|video)[^"]+)"', html, re.I):
        u = match.group(1).replace("\\u0026", "&").replace("\\/", "/")
        mtype = "video" if "/video" in u.lower() else "image"
        add_media(u, mtype, "cdn")

    if not media:
        return jsonify({"error": "Nenhuma midia encontrada nesta URL"}), 404

    return jsonify({"url": url, "media": media, "count": len(media)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5555))
    print("\n" + "="*50)
    print("  FERRAMENTA DE METADADOS")
    print(f"  Abra no navegador: http://localhost:{port}")
    print("="*50 + "\n")
    app.run(host="0.0.0.0", port=port, debug=False)
