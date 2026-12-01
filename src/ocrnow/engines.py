"""Motor kaydı: hangi motor hangi modda çalışır, VLM sunucusu nasıl açılıp kapanır, ham metin nasıl alınır.

Yollar `paths.X` ile çağrı anında okunur. Sunucu komutlarındaki $TOOLS ve $MODELS yer tutucuları
`paths.TOOLS` / `paths.MODELS` ile, $VLLM ortak vLLM bayraklarıyla değişir.
"""
import base64
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ocrnow import paths

TESS_LANG = os.environ.get("TESS_LANG", "tur")
MAX_TOKENS = 4096
TEMPERATURE = 0
STOP_GRACE = 10   # sn: sunucu SIGTERM'den sonra bu kadar beklenir, sonra öldürülür
VLLM_FLAGS = "--max-model-len 8192 --gpu-memory-utilization 0.85 --mm-processor-cache-gb 0 --no-enable-prefix-caching"  # 8 GB GPU için
VLLM_FLAGS_HIGH = "--max-model-len 16384 --gpu-memory-utilization 0.85 --mm-processor-cache-gb 0 --no-enable-prefix-caching"  # 16+ GB GPU (bf16 + yüksek çözünürlük) için

# dots.mocr'un yerleşim (bbox + kategori + metin) istemi; ekler/layout_try.py'deki PROMPT, kelimesi kelimesine
LAYOUT_PROMPT = """Please output the layout information from the PDF image, including each layout element's bbox, its category, and the corresponding text content within the bbox.

1. Bbox format: [x1, y1, x2, y2]

2. Layout Categories: The possible categories are ['Caption', 'Footnote', 'Formula', 'List-item', 'Page-footer', 'Page-header', 'Picture', 'Section-header', 'Table', 'Text', 'Title'].

3. Text Extraction & Formatting Rules:
    - Picture: For the 'Picture' category, the text field should be omitted.
    - Formula: Format its text as LaTeX.
    - Table: Format its text as HTML.
    - All Others (Text, Title, etc.): Format their text as Markdown.

4. Constraints:
    - The output text must be the original text from the image, with no translation.
    - All layout elements must be sorted according to human reading order.

5. Final Output: The entire output must be a single JSON object.
"""


class ServerError(RuntimeError):
    """Motor sunucusu açılamadı: hiçbir sayfa okunamaz, koşu durmalı (sayfa düzeyinde hata değil)."""


class GpuBusy(RuntimeError):
    """GPU kilidi başka bir ocr-now/ocr-lab sürecinde: iki VLM sunucusu aynı GPU'yu paylaşınca ikisi de çöker."""


class Truncated(str):
    """Model çıktısı max_tokens sınırında kesildi (finish_reason == "length"); metnin kendisi olarak kullanılır."""


class Recovered(str):
    """İlk okuma kesildi (çoğu kez tekrar döngüsü), LOOP_RETRY ile yeniden okunan sayfa tamamlandı."""


# Açgözlü kod çözmede bazı sayfalar döngüye girip max_tokens'ta kesiliyor (bf16 dots.mocr, tarama1 s.75:
# okunamayan bir kelimeden sonra "1111…"). Aynı sayfa hafif tekrar cezasıyla eksiksiz ve belirlenimci okunuyor.
# Yalnız kesilen sayfanın ikinci denemesinde kullanılır; kesilmeyen sayfalar (ve önbellekleri) değişmez.
LOOP_RETRY = {"repetition_penalty": 1.05}


@dataclass(frozen=True)
class Mode:
    prompt: str | None
    layout: bool  # True → model blok JSON'u döner


@dataclass(frozen=True)
class Engine:
    name: str
    kind: str  # "local" | "vlm"
    modes: dict[str, Mode]  # anahtar: "duz" | "duzen"
    port: int | None = None
    serve: str | None = None  # $TOOLS, $MODELS ve $VLLM yer tutucuları kullanılabilir
    recommended: bool = False
    vram_gb: float | None = None  # tahmini asgari GPU belleği (GB); None → işlemci (aşağıdaki nota bkz.)
    disk_gb: float | None = None  # motora özgü diskte yer (GB); ortak .venv-vllm (~8 GB) dahil değil
    parallel: int = 1  # aynı anda okunan sayfa sayısı (yalnız ölçülmüş motorlarda > 1)
    env: dict[str, str] = field(default_factory=dict)  # sunucu sürecine eklenen ortam değişkenleri
    resize: tuple[int, int, int] | None = None  # bbox geri ölçekleme: (factor, min_pixels, max_pixels) ya da None


DOTS_MAX_PIXELS = 4_000_000  # 11 MP varsayılanı 8 GB GPU'yu aşıyor; serve bayrağı ve bbox ölçeklemesi aynı sabiti kullanır
DOTS_MAX_PIXELS_HIGH = 9_000_000  # 16+ GB GPU (OCR_BF16=1) için: 300 DPI A4 (~8.7 MP) küçültülmeden okunur


def high_vram_enabled() -> bool:
    """OCR_BF16=1 ise fp8 sıkıştırması kapatılır (orijinal bf16 ağırlıklar + geniş bağlam/çözünürlük)."""
    return os.environ.get("OCR_BF16", "").strip().lower() in {"1", "true", "yes", "evet"}


def effective_resize(eng: Engine) -> tuple[int, int, int] | None:
    """Motorun aktif görüntü yeniden boyutlandırma sınırları (serve komutu ile bbox ölçeklemesi aynı değeri kullanır)."""
    if eng.resize is None or eng.name != "dots.mocr":
        return eng.resize
    raw = os.environ.get("OCR_DOTS_MAX_PIXELS", "").strip()
    if raw:
        try:
            max_px = int(raw)
            if max_px >= eng.resize[1]:
                return (eng.resize[0], eng.resize[1], max_px)
        except ValueError:
            pass
    if high_vram_enabled():
        return (eng.resize[0], eng.resize[1], DOTS_MAX_PIXELS_HIGH)
    return eng.resize


def serve_command(eng: Engine) -> str | None:
    """Etkin sunucu komutu ($VLLM çözülmüş, OCR_BF16/OCR_DOTS_MAX_PIXELS uygulanmış; önbellek kimliği de bunu kullanır)."""
    if not eng.serve:
        return None
    high = high_vram_enabled()
    cmd = eng.serve.replace("$VLLM", VLLM_FLAGS_HIGH if high else VLLM_FLAGS)
    if high:
        cmd = cmd.replace(" --quantization fp8", "")
    if eng.name == "dots.mocr":
        resize = effective_resize(eng)
        if resize is not None and resize[2] != DOTS_MAX_PIXELS:
            cmd = cmd.replace(f'"max_pixels": {DOTS_MAX_PIXELS}', f'"max_pixels": {resize[2]}')
    return cmd


def _duz(prompt: str | None) -> dict[str, Mode]:
    return {"duz": Mode(prompt, False)}


# vram_gb: sunucu açıkken nvidia-smi ile ÖLÇÜLEMEZ, çünkü vLLM `--gpu-memory-utilization 0.85` ile belleğin
# neredeyse hepsini baştan ayırır (kullanılan bellek ihtiyacı değil, ayrılan paydır). Bu yüzden tahmini asgari
# kullanılır: yüklenen ağırlık boyutu + 1.5 GB (etkinleştirme/KV önbelleği/CUDA bağlamı payı).
# Ağırlık boyutu: bf16'da parametre sayısı × 2 bayt, GGUF'ta dosya boyutu (parametre sayıları HF önbelleğindeki
# safetensors başlıklarından; GB = 2^30 bayt). fp8 modellerde vLLM sunucu logunun bildirdiği yüklenen bellek
# (parametre × 1 bayt tahmini logdaki ölçümden ~0.6 GB düşük kalıyordu):
#   paddleocr-vl GGUF 0.94+0.88 GB → 1.7+1.5=3.2 | glm-ocr 1.33 G param bf16 → 2.5+1.5=4.0
#   lightonocr 1.01 G bf16 → 1.9+1.5=3.4 | deepseek-ocr2 fp8 log 3.91 GiB → 3.9+1.5=5.4
#   dots.mocr fp8 log 3.44 GiB → 3.4+1.5=4.9
# disk_gb: HF önbelleği anlık görüntüsünün `du -sL` boyutu (GGUF için llama.cpp 1.0 GB dahil; kraken için
# .venv-kraken 3.7 GB dahil); 0.1 GB'a yuvarlandı. tesseract sistem paketidir, bu tabloda yer tutmaz.
# VLM'ler OpenAI uyumlu sunucu üzerinden çağrılır. Sunucuyu kendin açtıysan (docker, ollama vs.)
# sadece portu eşle; kayıt ona bağlanır, kapatmaz.
ENGINES: dict[str, Engine] = {e.name: e for e in [
    Engine("tesseract", "local", _duz(None), recommended=True),
    Engine("kraken", "local", _duz(None), disk_gb=3.7),
    Engine("paddleocr-vl", "vlm", _duz("OCR:"), port=8001, vram_gb=3.2, disk_gb=2.7,
           serve="$TOOLS/llama.cpp/llama-server -m $MODELS/PaddleOCR-VL-1.6.gguf --mmproj $MODELS/PaddleOCR-VL-1.6-mmproj.gguf --temp 0 -ngl 99 -c 8192 --port 8001"),
    Engine("glm-ocr", "vlm", _duz("Text Recognition:"), port=8002, recommended=True, vram_gb=4.0, disk_gb=2.5,
           serve="vllm serve zai-org/GLM-OCR --port 8002 $VLLM"),
    Engine("lightonocr", "vlm", _duz(None), port=8003, recommended=True, vram_gb=3.4, disk_gb=1.9,  # LightOnOCR metin istemez, sadece görsel
           serve="""vllm serve lightonai/LightOnOCR-2-1B --port 8003 --limit-mm-per-prompt '{"image": 1}' $VLLM"""),
    Engine("deepseek-ocr2", "vlm", _duz("Free OCR."), port=8004, vram_gb=5.4, disk_gb=6.3,  # bf16 hâli 8 GB'a sığmıyor → fp8
           serve="vllm serve deepseek-ai/DeepSeek-OCR-2 --port 8004 --quantization fp8 --enforce-eager $VLLM"),
    Engine("dots.mocr", "vlm",
           {"duz": Mode("Extract the text content from this image.", False), "duzen": Mode(LAYOUT_PROMPT, True)},
           port=8005, recommended=True, vram_gb=4.9, disk_gb=5.7,  # 6 GB → fp8
           # 8 sayfa aynı anda (KV önbelleği ~8 isteğe yetiyor): tarama1'de sayfa başı 17,7 sn → 6,1 sn. Toplu işte
           # metnin değişmemesi için vLLM'in toplu-iş-bağımsız kipi açık (1'li ve 8'li okuma birebir aynı; kapalıyken
           # Çince karakter ve düz tırnak çıktı)
           parallel=8, env={"VLLM_BATCH_INVARIANT": "1"}, resize=(28, 3136, DOTS_MAX_PIXELS),
           serve=f"""vllm serve dots-studio/dots.mocr --port 8005 --trust-remote-code --chat-template-content-format string --quantization fp8 --enforce-eager --mm-processor-kwargs '{{"max_pixels": {DOTS_MAX_PIXELS}}}' $VLLM"""),
    Engine("api", "api", _duz("Extract all text from this image accurately without commentary."), parallel=4),
]}
DEFAULT_ENGINE = "dots.mocr"
DEFAULT_MODE = "duzen"


def api_config() -> dict:
    """Harici OpenAI-uyumlu API ayarları: önce ortam değişkenleri, sonra ayarlar/api.json."""
    file_cfg: dict = {}
    cfg_path = paths.SETTINGS / "api.json"
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_cfg = loaded
        except (OSError, ValueError):
            pass
    base = (os.environ.get("OCR_API_BASE") or os.environ.get("OPENAI_BASE_URL")
            or file_cfg.get("base_url") or "").strip().rstrip("/")
    model = (os.environ.get("OCR_API_MODEL") or file_cfg.get("model") or "").strip()
    key = (os.environ.get("OCR_API_KEY") or os.environ.get("OPENAI_API_KEY")
           or file_cfg.get("api_key") or "").strip()
    return {"base_url": base, "model": model, "api_key": key}


def save_api_config(base_url: str, model: str, api_key: str | None = None) -> Path:
    """Harici API ayarlarını ayarlar/api.json'a yazar (0o600 izinle). api_key None ise mevcut anahtar korunur."""
    cfg_path = paths.SETTINGS / "api.json"
    existing_key = ""
    if api_key is None and cfg_path.is_file():
        try:
            existing_key = str(json.loads(cfg_path.read_text(encoding="utf-8")).get("api_key") or "")
        except (OSError, ValueError):
            pass
    data = {
        "base_url": base_url.strip().rstrip("/"),
        "model": model.strip(),
        "api_key": existing_key if api_key is None else api_key.strip(),
    }
    with paths.atomic_output(cfg_path) as tmp:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def _tesseract_env() -> dict[str, str]:
    """Tesseract alt süreç ortamı: paralel okumada OpenMP iş parçacıkları CPU'yu boğmasın."""
    env = paths.subprocess_env()
    env.setdefault("OMP_THREAD_LIMIT", "1")
    return env


def _tess_lang(lang: str | None) -> str:
    """`otomatik` metin ipucu olmadan istenirse kurulu bütün diller (Türkçe başta)."""
    from ocrnow import langdetect
    return langdetect.all_installed() if lang == langdetect.AUTO else (lang or TESS_LANG)


def _tesseract_text(img: Path, lang: str | None = None) -> str:
    return subprocess.run(["tesseract", str(img), "stdout", "-l", _tess_lang(lang)],
                          capture_output=True, text=True, check=True, env=_tesseract_env()).stdout


def tesseract_tsv(img: Path, lang: str | None = None) -> str:
    """Kelime kutularıyla birlikte tesseract TSV çıktısı (satır yapısı buradan gelir)."""
    return subprocess.run(["tesseract", str(img), "stdout", "-l", _tess_lang(lang), "tsv"],
                          capture_output=True, text=True, check=True, env=_tesseract_env()).stdout


def kraken_models() -> list[Path]:
    """models/ klasöründeki tüm Kraken .mlmodel ağırlık dosyaları (Arapça/Osmanlıca HTR dahil)."""
    if not paths.MODELS.is_dir():
        return []
    return sorted(p for p in paths.MODELS.iterdir() if p.is_file() and p.suffix.lower() == ".mlmodel")


def _kraken_model(name: str | None = None) -> Path:
    chosen = (name or "").strip() or os.environ.get("KRAKEN_MODEL") or ""
    if not chosen:
        return paths.MODELS / "catmus-print-large.mlmodel"
    p = Path(chosen)
    if p.is_absolute():
        return p
    in_models = paths.MODELS / chosen
    return in_models if in_models.exists() else paths.ROOT / chosen  # önce models/, yoksa köke göre


def _kraken_text(img: Path, model_name: str | None = None) -> str:
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "o.txt"
        subprocess.run(["kraken", "-i", str(img), str(out), "segment", "-bl", "ocr", "-m", str(_kraken_model(model_name))],
                       capture_output=True, text=True, check=True, env=paths.subprocess_env())
        return out.read_text()


def _local_text(name: str, img: Path, *, lang: str | None = None, kraken_model: str | None = None) -> str:
    if name == "tesseract":
        return _tesseract_text(img, lang=lang) if lang else _tesseract_text(img)
    return _kraken_text(img, model_name=kraken_model) if kraken_model else _kraken_text(img)


def _which(cmd: str) -> str | None:
    """Komutu önce vllm/kraken ortamlarında, sonra PATH'te arar (alt süreçlerin PATH'iyle aynı sıra)."""
    for venv in (paths.VENV_VLLM, paths.VENV_KRAKEN):
        found = shutil.which(str(venv / "bin" / cmd))
        if found:
            return found
    return shutil.which(cmd)


def _serve_cmd(eng: Engine) -> list[str]:
    # önce bölünür, yollar sonra parça parça konur: kök klasör adında boşluk olsa da komut bozulmaz
    cmd = serve_command(eng)
    assert cmd is not None
    return [t.replace("$TOOLS", str(paths.TOOLS)).replace("$MODELS", str(paths.MODELS))
            for t in shlex.split(cmd)]


def _base(eng: Engine) -> str:
    return f"http://127.0.0.1:{eng.port}/v1"


def missing(name: str) -> str | None:
    """Motor çalışamayacaksa nedenini döndürür, hazırsa None."""
    if name == "tesseract":
        return None if _which("tesseract") else "tesseract kurulu değil"
    if name == "kraken":
        if not _which("kraken"):
            return "kraken kurulu değil"
        return None if _kraken_model().exists() else f"model yok: {_kraken_model()}"
    eng = ENGINES[name]
    if eng.kind == "api":
        cfg = api_config()
        if cfg["base_url"] and cfg["model"]:
            return None
        return "API ayarlanmadı (ayarlar/api.json veya OCR_API_BASE / OCR_API_MODEL)"
    if served_model(_base(eng)):
        return None
    cmd = _serve_cmd(eng)
    if not _which(cmd[0]):
        return f"{cmd[0]} kurulu değil"
    lost = [a for a in cmd if a.endswith(".gguf") and not Path(a).exists()]
    return f"dosya yok: {', '.join(lost)}" if lost else None


def served_model(base: str) -> str | None:
    try:
        with urllib.request.urlopen(base + "/models", timeout=3) as r:
            return json.load(r)["data"][0]["id"]
    except Exception:
        return None


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ServerError("model açılışı iptal edildi")


def _start_server(eng: Engine, *, cancel: threading.Event | None = None, revision: str | None = None,
                  expect_managed: bool = False, external_model: str | None = None):
    """(base, model, proc) döndürür; sunucu zaten açıksa proc None olur ve kapatılmaz.

    Beklerken hata ya da Ctrl-C gelirse açılan süreç kapatılıp istisna yeniden fırlatılır
    (sunucu ayrı oturumda çalıştığı için Ctrl-C ona ulaşmaz).
    """
    base = _base(eng)
    _check_cancel(cancel)
    model = served_model(base)
    _check_cancel(cancel)
    if external_model is not None and model != external_model:
        raise ServerError("Harici OCR sunucusu veya modeli değişti; yeniden deneyin")
    if model:
        if expect_managed:
            raise ServerError("OCR ayarları alınırken başka bir model sunucusu açıldı; yeniden deneyin")
        return base, model, None
    proc = None
    try:
        paths.LOGS.mkdir(parents=True, exist_ok=True)
        with open(paths.LOGS / f"{eng.name}.server.log", "w") as log:
            print(f"[{eng.name}] sunucu başlatılıyor (log: {log.name})")
            _check_cancel(cancel)
            cmd = _serve_cmd(eng)
            if revision is not None:
                cmd += ["--revision", revision]
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, env={**paths.subprocess_env(), **eng.env})
        deadline = time.monotonic() + 1200
        while True:
            _check_cancel(cancel)
            model = served_model(base)
            _check_cancel(cancel)
            if model:
                return base, model, proc
            if proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"sunucu ayağa kalkmadı, bkz. {log.name}")
            if cancel is None:
                time.sleep(3)
            else:
                cancel.wait(3)
    except BaseException:
        _stop_server(proc)
        raise


@contextmanager
def gpu_lock() -> Iterator[None]:
    """paths.LOGS/gpu.lock üzerinde özel kilit; alınamazsa GpuBusy. Süreç ölünce kilit kendiliğinden bırakılır."""
    paths.LOGS.mkdir(parents=True, exist_ok=True)
    path = paths.LOGS / "gpu.lock"
    with open(path, "a+", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            holder = f.read().strip()
            raise GpuBusy(f"GPU başka bir ocr-now/ocr-lab koşusunda kullanılıyor"
                          f"{f' (süreç {holder})' if holder else ''}; o bitince yeniden deneyin (kilit: {path})") from None
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        yield                       # dosya kapanınca kilit bırakılır


def _stop_server(proc) -> None:
    """SIGTERM, STOP_GRACE saniye içinde kapanmazsa SIGKILL. vLLM motoru (GPU belleği) SIGTERM'de hemen kapanır;
    iptalde paralel istekler bağlantıyı açık tuttuğu için HTTP sunucusu onları sonsuza dek bekler (ikinci sinyali de
    yok sayar), bu yüzden uzun beklenmez. Normal kapanış bir saniyeden kısa sürer."""
    if proc and proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(STOP_GRACE)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def _vlm(img: Path, base: str, model: str, prompt: str | None, *, api_key: str | None = None,
         extra: dict | None = None) -> str:
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(img.read_bytes()).decode()}}]
    if prompt:
        content.append({"type": "text", "text": prompt})
    body = {"model": model, "messages": [{"role": "user", "content": content}], "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS, **(extra or {})}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base + "/chat/completions", json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=900) as r:
        choice = json.load(r)["choices"][0]
    content = choice["message"]["content"]
    if content is None:
        content = ""
    if not isinstance(content, str):
        raise ValueError("model yanıtı metin değil")
    return Truncated(content) if choice.get("finish_reason") == "length" else content


def _vlm_retrying(img: Path, base: str, model: str, prompt: str | None) -> str:
    """Yerel vLLM okuması; kesilirse bir kez LOOP_RETRY ile yeniden okur. İkinci deneme de kesilirse ilk
    (kanonik) çıktı döner."""
    first = _vlm(img, base, model, prompt)
    if not isinstance(first, Truncated):
        return first
    second = _vlm(img, base, model, prompt, extra=LOOP_RETRY)
    return first if isinstance(second, Truncated) else Recovered(second)


def _mode(eng: Engine, mode: str) -> Mode:
    if mode not in eng.modes:
        raise ValueError(f"{eng.name} motorunda '{mode}' modu yok (olanlar: {', '.join(eng.modes)})")
    return eng.modes[mode]


@contextmanager
def server(name: str, *, cancel: threading.Event | None = None, revision: str | None = None,
           expect_managed: bool = False, external_model: str | None = None,
           prompt_override: str | None = None, lang: str | None = None,
           kraken_model: str | None = None) -> Iterator[Callable[[Path, str], str]]:
    """Motoru hazırlar ve run(img, mode) -> ham metin verir. VLM sunucusu çıkışta her durumda kapatılır.

    VLM için GPU kilidi (gpu_lock) sunucu açılmadan alınır, kapanınca bırakılır; alınamazsa GpuBusy.
    API motoru yerel GPU kilidi almaz.
    """
    _check_cancel(cancel)
    eng = ENGINES[name]
    if eng.kind == "local":
        yield lambda img, mode: (_mode(eng, mode), _local_text(name, img, lang=lang, kraken_model=kraken_model))[1]
        return
    if eng.kind == "api":
        cfg = api_config()
        if not cfg["base_url"] or not cfg["model"]:
            raise ServerError("API ayarlanmadı (ayarlar/api.json veya OCR_API_BASE / OCR_API_MODEL)")
        yield lambda img, mode: _vlm(img, cfg["base_url"], cfg["model"],
                                     prompt_override or _mode(eng, mode).prompt, api_key=cfg["api_key"] or None)
        return
    with gpu_lock():                # sunucu ömrü boyunca: ikinci koşu GPU'yu paylaşmaz
        base, model, proc = _start_server(eng, cancel=cancel, revision=revision, expect_managed=expect_managed,
                                          external_model=external_model)
        try:
            yield lambda img, mode: _vlm_retrying(img, base, model, _mode(eng, mode).prompt)
        finally:
            _stop_server(proc)


@contextmanager
def lazy_server(name: str, **server_options) -> Iterator[Callable[[Path, str], str]]:
    """server() gibi, ama motor ilk run çağrısında açılır: bütün sayfalar önbellekteyse GPU hiç kullanılmaz.

    Açılış hata verirse ServerError fırlatılır; sonraki çağrılarda da aynısı (her sayfada yeniden beklenmez).
    run birden fazla iş parçacığından aynı anda çağrılabilir: sunucu bir kez açılır, ötekiler açılışı bekler.
    """
    stack = ExitStack()
    cancel = threading.Event()
    lock = threading.Lock()
    read: Callable[[Path, str], str] | None = None
    error: ServerError | None = None

    def run(img: Path, mode: str) -> str:
        nonlocal read, error
        with lock:
            _check_cancel(cancel)
            if error is not None:
                raise error
            if read is None:
                try:
                    read = stack.enter_context(server(name, cancel=cancel, **server_options))
                except Exception as e:
                    error = ServerError(f"'{name}' modeli başlatılamadı: {e}")
                    raise error from e
        _check_cancel(cancel)
        return read(img, mode)

    try:
        yield run
    finally:
        cancel.set()
        # Önce açılışı uyandır. Açılış tamamlanmadan ExitStack kapanırsa sonradan eklenen temizlik atlanır.
        with lock:
            stack.close()
