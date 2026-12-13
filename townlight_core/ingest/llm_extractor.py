import base64
import logging
import os
from pathlib import Path

from townlight_core.llm.providers import OllamaProvider

logger = logging.getLogger(__name__)

_OCR_SYSTEM_PROMPT = "You are an OCR engine. Extract all text from the provided image. Return only the extracted text, no commentary or formatting instructions."
_providers: dict[str, OllamaProvider] = {}


def _default_ollama_base_url() -> str:
    return os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")


def _get_provider(base_url: str = "http://localhost:11434") -> OllamaProvider:
    if base_url not in _providers:
        _providers[base_url] = OllamaProvider(base_url=base_url, default_model="gemma4:e4b")
    return _providers[base_url]


async def extract_text_multimodal(image_path: Path, model: str | None = None) -> str:
    """Extract text from an image using a multimodal LLM via the central client."""
    resolved_model = model or "gemma4:e4b"
    image_b64 = base64.b64encode(image_path.read_bytes()).decode("utf-8")
    return await _get_provider(base_url=_default_ollama_base_url()).generate(
        system_prompt=_OCR_SYSTEM_PROMPT,
        user_content="Extract all text from this image.",
        model=resolved_model,
        images=[image_b64],
    )

def extract_text_tesseract(image_path: Path) -> str:
    try:
        import pytesseract
        from PIL import Image
        img = Image.open(image_path)
        return pytesseract.image_to_string(img)
    except ImportError:
        raise RuntimeError("pytesseract or Pillow not installed — cannot use Tesseract fallback")
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Tesseract OCR failed: {e}")

async def extract_text_from_image(image_path: Path, prefer_multimodal: bool = True, model: str | None = None) -> str:
    model = model or "gemma4:e4b"
    if prefer_multimodal:
        try:
            return await extract_text_multimodal(image_path, model)
        except Exception:  # noqa: BLE001, S110
            pass
    return extract_text_tesseract(image_path)

async def extract_text_from_scanned_pdf(pdf_path: Path, prefer_multimodal: bool = True, model: str | None = None) -> list[dict]:
    model = model or "gemma4:e4b"
    import io
    try:
        import pdfplumber
    except ImportError:
        raise RuntimeError("pdfplumber required for scanned PDF processing")
    pages = []
    with pdfplumber.open(pdf_path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            img = page.to_image(resolution=200)
            img_bytes = io.BytesIO()
            img.original.save(img_bytes, format="PNG")
            img_bytes.seek(0)
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp.write(img_bytes.read())
                tmp_path = Path(tmp.name)
            try:
                text = await extract_text_from_image(tmp_path, prefer_multimodal, model)
            finally:
                tmp_path.unlink(missing_ok=True)
            pages.append({"text": text, "page_number": i})
    return pages
