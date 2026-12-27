from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps

_PDX_MODEL_LOCK = threading.Lock()
_PDX_PREDICT_LOCK = threading.Lock()
_PDX_MODELS: Dict[str, Tuple[object, object]] = {}
_PADDLEX_PROBE_DONE = False
_PADDLEX_DISABLED = False
_PADDLEX_DISABLE_REASON = ""


class _PaddleXAffineWorker:
    """Serialize all PaddleX/Paddle Inference loading and prediction onto one persistent daemon thread."""

    def __init__(self) -> None:
        self._q: "queue.Queue[Tuple[Callable[..., object], Tuple[object, ...], Dict[str, object], threading.Event, Dict[str, object]]]" = queue.Queue()
        self._thread_id: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()

    def _worker_loop(self) -> None:
        self._thread_id = threading.get_ident()
        while True:
            fn, args, kwargs, done_evt, box = self._q.get()
            try:
                box["val"] = fn(*args, **kwargs)
            except BaseException as ex:
                box["err"] = ex
            finally:
                done_evt.set()

    def _ensure_started(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._worker_loop, daemon=True, name="PaddleXAffine")
            t.start()
            self._thread = t

    @property
    def thread_id(self) -> Optional[int]:
        return self._thread_id

    def run(self, fn: Callable[..., object], *args: object, **kwargs: object) -> object:
        if self._thread_id is not None and threading.get_ident() == self._thread_id:
            return fn(*args, **kwargs)
        self._ensure_started()
        done_evt = threading.Event()
        box: Dict[str, object] = {}
        self._q.put((fn, args, kwargs, done_evt, box))
        done_evt.wait()
        if "err" in box:
            raise box["err"]  # type: ignore[misc]
        return box.get("val")


_PDX_AFFINE_WORKER = _PaddleXAffineWorker()


def _run_on_paddlex_thread(fn: Callable[..., object], *args: object, **kwargs: object) -> object:
    return _PDX_AFFINE_WORKER.run(fn, *args, **kwargs)


def configure_isolated_paddlex(cache_root: Path) -> None:
    cache_root = Path(cache_root)
    cache_home = cache_root / "home"
    cache_paddlex = cache_root if (cache_root / "official_models").is_dir() else (cache_root / "paddlex")
    cache_xdg = cache_root / "xdg"
    for d in (cache_home, cache_paddlex, cache_xdg):
        d.mkdir(parents=True, exist_ok=True)
    os.environ["USERPROFILE"] = str(cache_home)
    os.environ["HOME"] = str(cache_home)
    os.environ["XDG_CACHE_HOME"] = str(cache_xdg)
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(cache_paddlex)
    os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    os.environ["FLAGS_use_mkldnn"] = "0"
    os.environ["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "False"


def load_exif_bgr(path: str) -> np.ndarray:
    pil = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)


def render_input_to_images(input_paths: List[Path], pages_dir: Path, pdf_dpi: int = 200) -> List[Path]:
    """Normalize input images or render PDF pages cleanly without altering originals.

    - Born-digital PDF pages are named `page_{idx:03d}_pdf_p{idx}.png` so the crisp digital fast path
      activates cleanly without UVDoc/CLAHE distortion.
    - Clean upright RGB JPEG inputs are copied directly without re-encoding into bloated multi-MB PNGs.
    """
    pages_dir.mkdir(parents=True, exist_ok=True)
    out: List[Path] = []
    idx = 0
    for src in input_paths:
        ext = src.suffix.lower()
        if ext == ".pdf":
            import pypdfium2 as pdfium

            doc = pdfium.PdfDocument(str(src))
            try:
                for pno in range(len(doc)):
                    idx += 1
                    page = doc[pno]
                    try:
                        dst = pages_dir / f"page_{idx:03d}_pdf_p{idx}.png"
                        page.render(scale=pdf_dpi / 72.0).to_pil().save(str(dst))
                        out.append(dst)
                    finally:
                        page.close()
            finally:
                doc.close()
        else:
            idx += 1
            if ext in (".jpg", ".jpeg"):
                dst_jpg = pages_dir / f"page_{idx:03d}.jpg"
                try:
                    with Image.open(src) as im:
                        exif = im.getexif()
                        ori_tag = int(exif.get(274, 1)) if exif else 1
                        mode = im.mode
                        if ori_tag == 1 and mode == "RGB":
                            shutil.copy2(str(src), str(dst_jpg))
                        else:
                            ImageOps.exif_transpose(im).convert("RGB").save(
                                str(dst_jpg),
                                format="JPEG",
                                quality=95,
                                subsampling=0,
                            )
                    out.append(dst_jpg)
                    continue
                except Exception:
                    pass
            dst = pages_dir / f"page_{idx:03d}.png"
            with Image.open(src) as im:
                pil = ImageOps.exif_transpose(im).convert("RGB")
                pil.save(str(dst), "PNG")
            out.append(dst)
    return out


def safe_sheet_crop(img_bgr: np.ndarray) -> Tuple[np.ndarray, str]:
    """Safely trim large dark desk/keyboard borders while never clipping bright white paper edges."""
    h, w = img_bgr.shape[:2]
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    bright_mask = ((hsv[:, :, 2] >= 115) & (hsv[:, :, 1] <= 95)).astype(np.uint8) * 255

    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (max(15, w // 45), max(15, h // 45)))
    closed = cv2.morphologyEx(bright_mask, cv2.MORPH_CLOSE, k_close)
    k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (max(9, w // 90), max(9, h // 90)))
    cleaned = cv2.morphologyEx(closed, cv2.MORPH_OPEN, k_open)

    contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return img_bgr, "no_contour"

    largest = max(contours, key=cv2.contourArea)
    area_ratio = cv2.contourArea(largest) / float(w * h)
    if area_ratio < 0.18 or area_ratio > 0.94:
        return img_bgr, f"skip_area_{area_ratio:.2f}"

    x, y, bw, bh = cv2.boundingRect(largest)
    pad_x = int(bw * 0.025)
    pad_y = int(bh * 0.025)
    x0 = max(0, x - pad_x)
    y0 = max(0, y - pad_y)
    x1 = min(w, x + bw + pad_x)
    y1 = min(h, y + bh + pad_y)

    rect = cv2.minAreaRect(largest)
    angle = rect[-1]
    if angle < -45:
        angle += 90
    elif angle > 45:
        angle -= 90

    cropped = img_bgr[y0:y1, x0:x1]
    if 0.6 <= abs(angle) <= 10.0:
        ch, cw = cropped.shape[:2]
        M = cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), angle, 1.0)
        cos = abs(M[0, 0])
        sin = abs(M[0, 1])
        nw = int((ch * sin) + (cw * cos))
        nh = int((ch * cos) + (cw * sin))
        M[0, 2] += (nw / 2.0) - cw / 2.0
        M[1, 2] += (nh / 2.0) - ch / 2.0
        cropped = cv2.warpAffine(
            cropped, M, (nw, nh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=(245, 245, 245)
        )
        return cropped, f"crop_deskew({area_ratio:.2f},ang={angle:.1f})"

    return cropped, f"crop_only({area_ratio:.2f})"


def normalize_lighting_gentle(img_bgr: np.ndarray) -> np.ndarray:
    """Gentle LAB luminance shadow leveling without destroying faint decimal dots or stamps."""
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)

    k = max(51, (min(img_bgr.shape[:2]) // 18) | 1)
    bg = cv2.GaussianBlur(l, (k, k), 0)
    l_f = l.astype(np.float32)
    bg_f = np.maximum(bg.astype(np.float32), 20.0)
    l_norm = np.clip((l_f / bg_f) * 215.0, 0, 255)
    l_blend = np.clip(0.65 * l_norm + 0.35 * l_f, 0, 255).astype(np.uint8)

    clahe = cv2.createCLAHE(clipLimit=1.4, tileGridSize=(8, 8))
    l_final = clahe.apply(l_blend)

    merged = cv2.merge([l_final, a, b])
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


def resize_max_side(img_bgr: np.ndarray, max_side: int) -> np.ndarray:
    h, w = img_bgr.shape[:2]
    m = max(h, w)
    if m <= max_side:
        return img_bgr
    scale = max_side / float(m)
    return cv2.resize(img_bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)


def _resolve_official_models_base(paddlex_cache_dir: Optional[Path]) -> Optional[Path]:
    """Return the PaddleX cache root containing pre-cached PP-LCNet_x1_0_doc_ori and UVDoc weights."""
    candidates: List[Path] = []
    if paddlex_cache_dir is not None:
        base = Path(paddlex_cache_dir)
        candidates.extend([base, base / "paddlex", base.parent])
    env_home = os.environ.get("PADDLE_PDX_CACHE_HOME")
    if env_home:
        ep = Path(env_home)
        candidates.extend([ep, ep.parent])
    seen = set()
    for root in candidates:
        key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        off = root / "official_models"
        if (off / "PP-LCNet_x1_0_doc_ori" / "inference.pdiparams").is_file() and (
            off / "UVDoc" / "inference.pdiparams"
        ).is_file():
            return root
    return None


def _install_offline_model_hub_stubs(paddlex_cache_dir: Optional[Path]) -> bool:
    """Stub unused online model-hub modules when local PaddleX weights exist so AV cannot hang on their .pyc files."""
    if _resolve_official_models_base(paddlex_cache_dir) is None:
        return False

    def _offline_download(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("offline stub: local PaddleX official_models already cached")

    if "huggingface_hub" not in sys.modules:
        hf = types.ModuleType("huggingface_hub")
        hf.logging = types.SimpleNamespace(set_verbosity_error=lambda: None)
        hf.snapshot_download = _offline_download
        sys.modules["huggingface_hub"] = hf

    if "modelscope" not in sys.modules:
        ms = types.ModuleType("modelscope")
        ms.snapshot_download = _offline_download
        sys.modules["modelscope"] = ms

    if "aistudio_sdk" not in sys.modules:
        ai = types.ModuleType("aistudio_sdk")
        ai_sd = types.ModuleType("aistudio_sdk.snapshot_download")
        ai_sd.snapshot_download = _offline_download
        ai.snapshot_download = ai_sd
        sys.modules["aistudio_sdk"] = ai
        sys.modules["aistudio_sdk.snapshot_download"] = ai_sd

    return True


def _probe_paddlex_safe(paddlex_cache_dir: Optional[Path], timeout_s: Optional[float] = None) -> bool:
    """Run an isolated one-time subprocess preflight for PaddleX so kernel/AV hangs fail fast and auto-bypass."""
    global _PADDLEX_PROBE_DONE, _PADDLEX_DISABLED, _PADDLEX_DISABLE_REASON
    if os.environ.get("AAH_IVC_SKIP_PADDLEX") == "1":
        return False
    with _PDX_MODEL_LOCK:
        if _PADDLEX_PROBE_DONE:
            return not _PADDLEX_DISABLED
        if "paddlex" in sys.modules or os.environ.get("AAH_IVC_SKIP_PADDLEX_PROBE") == "1":
            _PADDLEX_PROBE_DONE = True
            _PADDLEX_DISABLED = False
            return True

        eff_cache = _resolve_official_models_base(paddlex_cache_dir) or paddlex_cache_dir
        try:
            probe_timeout = float(
                timeout_s if timeout_s is not None else (os.environ.get("AAH_IVC_PADDLEX_PROBE_TIMEOUT_S") or 25.0)
            )
        except Exception:
            probe_timeout = 25.0
        probe_timeout = max(2.0, probe_timeout)

        probe_py = sys.executable
        if os.name == "nt":
            con_py = Path(sys.executable).with_name("python.exe")
            if con_py.is_file():
                probe_py = str(con_py)

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        env["FLAGS_use_mkldnn"] = "0"
        env["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "False"
        env["AAH_IVC_SKIP_PADDLEX_PROBE"] = "1"
        env["AAH_IVC_ENGINE_DIR"] = str(Path(__file__).resolve().parent)
        env["AAH_IVC_PROBE_CACHE_DIR"] = str(eff_cache) if eff_cache is not None else ""

        probe_code = (
            "import os, sys; from pathlib import Path; "
            "sys.path.insert(0, os.environ['AAH_IVC_ENGINE_DIR']); "
            "import preprocess; "
            "c = os.environ.get('AAH_IVC_PROBE_CACHE_DIR') or ''; "
            "preprocess._get_paddlex_models(Path(c) if c else None)"
        )

        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0

        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                [probe_py, "-B", "-c", probe_code],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=cflags,
                startupinfo=si,
            )
            rc = proc.wait(timeout=probe_timeout)
            if rc == 0:
                _PADDLEX_PROBE_DONE = True
                _PADDLEX_DISABLED = False
                _PADDLEX_DISABLE_REASON = ""
                return True
            _PADDLEX_PROBE_DONE = True
            _PADDLEX_DISABLED = True
            _PADDLEX_DISABLE_REASON = f"probe_exit_{rc}"
            return False
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            _PADDLEX_PROBE_DONE = True
            _PADDLEX_DISABLED = True
            _PADDLEX_DISABLE_REASON = f"probe_timeout_{probe_timeout:.0f}s"
            return False
        except Exception as ex:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            _PADDLEX_PROBE_DONE = True
            _PADDLEX_DISABLED = True
            _PADDLEX_DISABLE_REASON = f"probe_err_{type(ex).__name__}"
            return False


def _build_paddle_pp_option(cpu_threads: int = 4) -> Optional[object]:
    try:
        from paddlex.inference.utils.pp_option import PaddlePredictorOption

        return PaddlePredictorOption(run_mode="paddle", cpu_threads=cpu_threads)
    except Exception:
        return None


def _create_paddlex_model(create_fn: Callable[..., object], model_name: str, pp_opt: Optional[object]) -> object:
    if pp_opt is not None:
        try:
            return create_fn(model_name, pp_option=pp_opt)
        except TypeError:
            pass
    return create_fn(model_name)


def _get_paddlex_models_on_thread(paddlex_cache_dir: Optional[Path]) -> Tuple[object, object]:
    """Load PP-LCNet_x1_0_doc_ori and UVDoc once on the immortal PaddleXAffine thread."""
    if os.environ.get("AAH_IVC_SKIP_PADDLEX") == "1":
        raise RuntimeError("PaddleX disabled via AAH_IVC_SKIP_PADDLEX")
    os.environ["FLAGS_use_mkldnn"] = "0"
    os.environ["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "False"
    eff_cache = _resolve_official_models_base(paddlex_cache_dir) or paddlex_cache_dir
    cache_key = str(eff_cache or os.environ.get("PADDLE_PDX_CACHE_HOME") or "default")
    with _PDX_MODEL_LOCK:
        if cache_key in _PDX_MODELS:
            return _PDX_MODELS[cache_key]
        if eff_cache is not None:
            eff_cache.mkdir(parents=True, exist_ok=True)
            os.environ["PADDLE_PDX_CACHE_HOME"] = str(eff_cache)
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        _install_offline_model_hub_stubs(eff_cache)
        from paddlex import create_model

        pp_opt = _build_paddle_pp_option(cpu_threads=4)
        ori_model = _create_paddlex_model(create_model, "PP-LCNet_x1_0_doc_ori", pp_opt)
        unwarp_model = _create_paddlex_model(create_model, "UVDoc", pp_opt)
        _PDX_MODELS[cache_key] = (ori_model, unwarp_model)
        return ori_model, unwarp_model


def _get_paddlex_models(paddlex_cache_dir: Optional[Path]) -> Tuple[object, object]:
    """Load PP-LCNet_x1_0_doc_ori and UVDoc once per process on the single PaddleXAffine thread."""
    if os.environ.get("AAH_IVC_SKIP_PADDLEX") == "1":
        raise RuntimeError("PaddleX disabled via AAH_IVC_SKIP_PADDLEX")
    return _run_on_paddlex_thread(_get_paddlex_models_on_thread, paddlex_cache_dir)  # type: ignore[return-value]


def prewarm_paddlex_models(paddlex_cache_dir: Optional[Path]) -> bool:
    """Safely prewarm PaddleX orientation & UVDoc models on the persistent PaddleXAffine thread."""
    if os.environ.get("AAH_IVC_SKIP_PADDLEX") == "1":
        return False
    paddlex_cache_dir = Path(paddlex_cache_dir) if paddlex_cache_dir is not None else None
    if not _probe_paddlex_safe(paddlex_cache_dir):
        return False
    _get_paddlex_models(paddlex_cache_dir)
    return True


def _predict_paddlex(model: object, image_path: Path) -> List[object]:
    """Execute PaddleX model prediction strictly on the persistent PaddleXAffine thread."""

    def _run() -> List[object]:
        with _PDX_PREDICT_LOCK:
            return list(model.predict(str(image_path)))  # type: ignore[attr-defined]

    return _run_on_paddlex_thread(_run)  # type: ignore[return-value]


_ORI_CONFIDENCE_THRESHOLD = 0.65


def _is_crisp_digital_or_flat_scan(img_bgr: np.ndarray, page_path: Optional[Path] = None) -> bool:
    """Detect born-digital PDF renders or flat white-background flatbed scans where neural UVDoc
    resampling and Gaussian-division/CLAHE lighting normalization degrade 6-8pt text sharpness."""
    try:
        if page_path is not None and "_pdf_p" in page_path.stem.lower():
            return True
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        # Sample border pixels + overall paper percentile
        p50 = float(np.percentile(gray, 50))
        p85 = float(np.percentile(gray, 85))
        border_vals = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
        border_med = float(np.median(border_vals))
        # Flat digital render / clean flatbed scan: very bright uniform white page & bright border
        if p50 >= 242.0 and p85 >= 250.0 and border_med >= 235.0:
            hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
            sat_p90 = float(np.percentile(hsv[:, :, 1], 90))
            if sat_p90 <= 25.0:
                return True
    except Exception:
        pass
    return False


def _save_exif_normalized_temp(img_bgr: np.ndarray, page_path: Path, dst_dir: Path) -> Path:
    """Ensure PaddleX reads the exact EXIF-transposed pixels so JPEG EXIF orientation is never doubled."""
    try:
        with Image.open(page_path) as im:
            exif = im.getexif()
            ori_tag = int(exif.get(274, 1)) if exif else 1
        if ori_tag == 1:
            return page_path
    except Exception:
        return page_path
    dst_dir.mkdir(parents=True, exist_ok=True)
    tmp_exif = dst_dir / f"{page_path.stem}_exif0.png"
    cv2.imwrite(str(tmp_exif), img_bgr)
    return tmp_exif


def orient_image_upright(img_path: Path, dst_path: Path, paddlex_cache_dir: Optional[Path] = None) -> Path:
    """Detect page orientation with singleton PP-LCNet_x1_0_doc_ori and rotate upright when needed."""
    img_path = Path(img_path)
    dst_path = Path(dst_path)
    paddlex_cache_dir = Path(paddlex_cache_dir) if paddlex_cache_dir is not None else None
    if not _probe_paddlex_safe(paddlex_cache_dir):
        return img_path
    try:
        img_bgr = load_exif_bgr(str(img_path))
        ori_model, _ = _get_paddlex_models(paddlex_cache_dir)
        rot_map = {
            "0": None,
            "90": cv2.ROTATE_90_COUNTERCLOCKWISE,
            "180": cv2.ROTATE_180,
            "270": cv2.ROTATE_90_CLOCKWISE,
        }
        ori_input = _save_exif_normalized_temp(img_bgr, img_path, dst_path.parent)
        ori_res = _predict_paddlex(ori_model, ori_input)
        ori_label = "0"
        ori_score = 0.0
        if ori_res:
            r0 = ori_res[0]
            labels = r0.get("label_names") or []
            scores = r0.get("scores") or []
            if labels:
                ori_label = str(labels[0])
                ori_score = float(scores[0]) if scores else 0.0
        rot_code = rot_map.get(ori_label) if ori_score >= _ORI_CONFIDENCE_THRESHOLD else None
        if rot_code is None:
            return img_path
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(dst_path), cv2.rotate(img_bgr, rot_code))
        return dst_path
    except Exception:
        return img_path


def crop_vertical_band(
    p2_img_path: Path,
    dst_path: Path,
    top_ratio: float = 0.0,
    bottom_ratio: float = 1.0,
) -> Path:
    """Create an oriented vertical band crop between top_ratio and bottom_ratio for targeted OCR recovery."""
    p2_img_path = Path(p2_img_path)
    dst_path = Path(dst_path)
    img = cv2.imread(str(p2_img_path))
    if img is None:
        return p2_img_path
    h, w = img.shape[:2]
    y0 = max(0, min(h - 120, int(h * max(0.0, top_ratio))))
    y1 = max(y0 + 120, min(h, int(h * min(1.0, bottom_ratio))))
    crop = img[y0:y1, 0:w]
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst_path), crop)
    return dst_path


def crop_footer_strip(p2_img_path: Path, dst_path: Path, top_ratio: float = 0.50) -> Path:
    """Create a zoomed footer crop for fast Stage-2 targeted footer/total recovery."""
    return crop_vertical_band(p2_img_path, dst_path, top_ratio=top_ratio, bottom_ratio=1.0)


def crop_header_strip(p2_img_path: Path, dst_path: Path, bottom_ratio: float = 0.38) -> Path:
    """Create a top header crop for fast targeted seller/buyer/invoice/date recovery."""
    return crop_vertical_band(p2_img_path, dst_path, top_ratio=0.0, bottom_ratio=bottom_ratio)


def crop_table_region(
    p2_img_path: Path,
    dst_path: Path,
    min_top: float = 0.14,
    max_bottom: float = 0.88,
) -> Path:
    """Detect item-table bounds via horizontal rule lines and crop only the table band as lossless PNG."""
    p2_img_path = Path(p2_img_path)
    dst_path = Path(dst_path)
    img = cv2.imread(str(p2_img_path))
    if img is None:
        return p2_img_path
    h, w = img.shape[:2]
    if h < 400:
        return p2_img_path

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 15)
    horiz_k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, w // 5), 1))
    horiz = cv2.morphologyEx(bw, cv2.MORPH_OPEN, horiz_k)
    row_cov = np.count_nonzero(horiz, axis=1)
    line_ys = np.where(row_cov >= int(0.40 * w))[0]

    if len(line_ys) >= 2 and (int(line_ys[-1]) - int(line_ys[0])) >= int(0.18 * h):
        y0 = max(0, int(line_ys[0]) - int(0.05 * h))
        y1 = min(h, int(line_ys[-1]) + int(0.05 * h))
    else:
        y0 = int(h * min_top)
        y1 = int(h * max_bottom)

    if (y1 - y0) >= int(0.92 * h) or (y1 - y0) < 160:
        return p2_img_path

    crop = img[y0:y1, 0:w]
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst_path), crop)
    return dst_path


def _preprocess_single_page(
    idx: int,
    total: int,
    page_path: Path,
    p2_dir: Path,
    max_side: int,
    ori_model: object,
    unwarp_model: object,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, object]:
    rot_map = {
        "0": None,
        "90": cv2.ROTATE_90_COUNTERCLOCKWISE,
        "180": cv2.ROTATE_180,
        "270": cv2.ROTATE_90_CLOCKWISE,
    }
    if progress_cb:
        progress_cb(f"Preprocessing page {idx}/{total} (orientation, crop, UVDoc dewarp)...")
    img_p0 = load_exif_bgr(str(page_path))

    ori_input = _save_exif_normalized_temp(img_p0, page_path, p2_dir)
    ori_res = _predict_paddlex(ori_model, ori_input)
    ori_label = "0"
    ori_score = 0.0
    if ori_res:
        r0 = ori_res[0]
        labels = r0.get("label_names") or []
        scores = r0.get("scores") or []
        if labels:
            ori_label = str(labels[0])
            ori_score = float(scores[0]) if scores else 0.0

    # Gate rotation on minimum orientation confidence so low-confidence guesses never flip upright bills
    applied_ori = ori_label if ori_score >= _ORI_CONFIDENCE_THRESHOLD else "0"
    img_rot = img_p0
    if applied_ori in rot_map and rot_map[applied_ori] is not None:
        img_rot = cv2.rotate(img_p0, rot_map[applied_ori])

    is_crisp_digital = _is_crisp_digital_or_flat_scan(img_rot, page_path=page_path)
    if is_crisp_digital:
        # Preserve razor-sharp strokes & 6-8pt numerals on born-digital PDFs and crisp flat scans
        crop_info = "crisp_digital_bypass"
        img_p2 = resize_max_side(img_rot, max_side)
    else:
        img_p1, crop_info = safe_sheet_crop(img_rot)
        img_p1_capped = resize_max_side(img_p1, 2048)
        p1_path = p2_dir / f"{page_path.stem}_p1.png"
        cv2.imwrite(str(p1_path), img_p1_capped)

        unwarp_res = _predict_paddlex(unwarp_model, p1_path)
        if unwarp_res and "doctr_img" in unwarp_res[0] and isinstance(unwarp_res[0]["doctr_img"], np.ndarray):
            img_uv_bgr = cv2.cvtColor(unwarp_res[0]["doctr_img"], cv2.COLOR_RGB2BGR)
        else:
            img_uv_bgr = img_p1_capped

        img_clean = normalize_lighting_gentle(img_uv_bgr)
        img_p2 = resize_max_side(img_clean, max_side)

    p2_path = p2_dir / f"{page_path.stem}_p2.png"
    cv2.imwrite(str(p2_path), img_p2)

    return {
        "raw_page": str(page_path),
        "p2_path": str(p2_path),
        "ori_label": applied_ori,
        "ori_score": round(ori_score, 4),
        "ori_detected": True,
        "crop_info": crop_info,
        "p2_shape": list(img_p2.shape[:2]),
        "prep_mode": "digital_crisp" if is_crisp_digital else "paddlex_p2",
    }


def _preprocess_single_page_opencv_fallback(
    idx: int,
    total: int,
    page_path: Path,
    p2_dir: Path,
    max_side: int,
    reason: str = "fallback",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, object]:
    """Pure OpenCV/PIL P2 preprocessing fallback when PaddleX is disabled or timed out."""
    if progress_cb:
        progress_cb(f"Preprocessing page {idx}/{total} (OpenCV P2 fast fallback: {reason})...")
    img_p0 = load_exif_bgr(str(page_path))
    if _is_crisp_digital_or_flat_scan(img_p0, page_path=page_path):
        crop_info = "crisp_digital_bypass"
        img_p2 = resize_max_side(img_p0, max_side)
    else:
        img_p1, crop_info = safe_sheet_crop(img_p0)
        img_clean = normalize_lighting_gentle(img_p1)
        img_p2 = resize_max_side(img_clean, max_side)
    p2_path = p2_dir / f"{page_path.stem}_p2.png"
    cv2.imwrite(str(p2_path), img_p2)
    return {
        "raw_page": str(page_path),
        "p2_path": str(p2_path),
        "ori_label": "0",
        "ori_score": 0.0,
        "ori_detected": False,
        "crop_info": f"{crop_info}|opencv_fallback({reason})",
        "p2_shape": list(img_p2.shape[:2]),
        "prep_mode": "opencv_fallback",
    }


def preprocess_pages_p2(
    raw_pages: List[Path],
    work_dir: Path,
    paddlex_cache_dir: Optional[Path] = None,
    max_side: int = 1800,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, object]]:
    """Run P2 preprocessing (singleton PP-LCNet_x1_0_doc_ori + safe crop + UVDoc dewarp + gentle LAB) per page."""
    global _PADDLEX_PROBE_DONE, _PADDLEX_DISABLED, _PADDLEX_DISABLE_REASON
    p2_dir = work_dir / "preprocessed"
    p2_dir.mkdir(parents=True, exist_ok=True)
    total = len(raw_pages)

    def _run_opencv_fallback_all(reason: str) -> List[Dict[str, object]]:
        if total <= 1:
            return [
                _preprocess_single_page_opencv_fallback(idx, total, pp, p2_dir, max_side, reason, progress_cb)
                for idx, pp in enumerate(raw_pages, 1)
            ]
        with ThreadPoolExecutor(max_workers=min(4, total), thread_name_prefix="PagePrepFallback") as pool:
            futs = [
                pool.submit(_preprocess_single_page_opencv_fallback, idx, total, pp, p2_dir, max_side, reason, progress_cb)
                for idx, pp in enumerate(raw_pages, 1)
            ]
            return [f.result() for f in futs]

    if not _probe_paddlex_safe(paddlex_cache_dir):
        reason = _PADDLEX_DISABLE_REASON or ("skip_flag" if os.environ.get("AAH_IVC_SKIP_PADDLEX") == "1" else "probe_failed")
        return _run_opencv_fallback_all(reason)

    if progress_cb:
        progress_cb("Loading document orientation & UVDoc dewarping models...")
    try:
        ori_model, unwarp_model = _get_paddlex_models(paddlex_cache_dir)
    except Exception as ex:
        with _PDX_MODEL_LOCK:
            _PADDLEX_PROBE_DONE = True
            _PADDLEX_DISABLED = True
            _PADDLEX_DISABLE_REASON = f"load_{type(ex).__name__}"
        return _run_opencv_fallback_all(_PADDLEX_DISABLE_REASON)

    def _run_paddlex_page_or_fallback(idx: int, pp: Path) -> Dict[str, object]:
        try:
            return _preprocess_single_page(idx, total, pp, p2_dir, max_side, ori_model, unwarp_model, progress_cb)
        except Exception as ex:
            return _preprocess_single_page_opencv_fallback(idx, total, pp, p2_dir, max_side, f"predict_{type(ex).__name__}", progress_cb)

    if total <= 1:
        return [_run_paddlex_page_or_fallback(idx, pp) for idx, pp in enumerate(raw_pages, 1)]

    with ThreadPoolExecutor(max_workers=min(4, total), thread_name_prefix="PagePrepChild") as pool:
        futs = [pool.submit(_run_paddlex_page_or_fallback, idx, pp) for idx, pp in enumerate(raw_pages, 1)]
        return [f.result() for f in futs]
