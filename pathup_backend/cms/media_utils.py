import hashlib
import os
import re
import uuid
from io import BytesIO
from PIL import Image, ImageOps, UnidentifiedImageError
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB cap for images
MAX_PDF_BYTES = 15 * 1024 * 1024    # 15 MB cap for PDFs
ALLOWED_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP'}

# Active PDF features rejected cleanly for brochure/evidence security
DANGEROUS_PDF_TOKENS = re.compile(
    rb'/(?:JavaScript|JS|Launch|RichMedia|OpenAction|AA|EmbeddedFiles)\b',
    re.IGNORECASE,
)

CROP_PRESET_RATIOS = {
    'hero_16_9': (16, 9),
    'thumb_4_3': (4, 3),
    'square_1_1': (1, 1),
}


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _apply_crop_or_preset(img: Image.Image, crop_box=None, aspect_preset: str = '') -> Image.Image:
    w, h = img.size
    if isinstance(crop_box, dict):
        try:
            x = max(0, int(crop_box.get('x', 0)))
            y = max(0, int(crop_box.get('y', 0)))
            cw = int(crop_box.get('width', w))
            ch = int(crop_box.get('height', h))
            if cw > 10 and ch > 10 and x + cw <= w and y + ch <= h:
                return img.crop((x, y, x + cw, y + ch))
        except (TypeError, ValueError):
            pass

    if aspect_preset in CROP_PRESET_RATIOS:
        rw, rh = CROP_PRESET_RATIOS[aspect_preset]
        target_ratio = rw / rh
        current_ratio = w / max(1, h)
        if current_ratio > target_ratio:
            new_w = int(h * target_ratio)
            left = (w - new_w) // 2
            return img.crop((left, 0, left + new_w, h))
        elif current_ratio < target_ratio:
            new_h = int(w / target_ratio)
            top = (h - new_h) // 2
            return img.crop((0, top, w, top + new_h))
    return img


def validate_and_optimize_cms_image(uploaded_file, max_size=(1600, 1000), quality=84):
    """
    Validate uploaded image by magic bytes/Pillow verification (rejecting SVGs,
    oversized uploads, and corrupt payloads), strip EXIF metadata, and encode as WebP.
    Returns (filename, ContentFile, width, height, mime_type).
    """
    res = validate_and_optimize_cms_image_v2(uploaded_file, max_size=max_size, quality=quality)
    return res['filename'], res['content_file'], res['width'], res['height'], res['mime_type']


def validate_and_optimize_cms_image_v2(
    uploaded_file,
    max_size=(1600, 1000),
    quality=84,
    crop_box=None,
    aspect_preset: str = '',
) -> dict:
    """Validate, EXIF-strip, crop, and encode WebP along with SHA-256 and thumbnail variant metadata."""
    if not uploaded_file:
        raise ValidationError("No image file was provided.")

    if getattr(uploaded_file, 'size', 0) > MAX_UPLOAD_BYTES:
        raise ValidationError("Image file exceeds the 5 MB upload limit.")

    try:
        uploaded_file.seek(0)
        verify_img = Image.open(uploaded_file)
        detected_format = verify_img.format
        verify_img.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise ValidationError("Unsupported or corrupted image file.") from exc

    if detected_format not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError(
            f"Unsupported image format '{detected_format}'. Only JPEG, PNG, and WEBP are permitted."
        )

    uploaded_file.seek(0)
    with Image.open(uploaded_file) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGBA')
        else:
            img = img.convert('RGB')

        img = _apply_crop_or_preset(img, crop_box=crop_box, aspect_preset=aspect_preset)
        large_img = img.copy()
        large_img.thumbnail(max_size, Image.LANCZOS)
        width, height = large_img.size

        buffer = BytesIO()
        large_img.save(buffer, format='WEBP', quality=quality, method=6)
        raw_bytes = buffer.getvalue()

    sha256 = compute_sha256_bytes(raw_bytes)
    base = os.path.splitext(os.path.basename(getattr(uploaded_file, 'name', 'asset')))[0]
    safe_base = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '-' for ch in base)[:50].strip('-') or 'asset'
    filename = f"{safe_base}-{uuid.uuid4().hex[:8]}.webp"

    return {
        'filename': filename,
        'content_file': ContentFile(raw_bytes),
        'width': width,
        'height': height,
        'file_size_bytes': len(raw_bytes),
        'mime_type': 'image/webp',
        'sha256_hash': sha256,
        'variants_meta': {
            'large': {'width': width, 'height': height},
            'aspect_preset': aspect_preset or 'original',
        },
    }


def validate_cms_pdf(uploaded_file) -> dict:
    """
    Validate PDF brochure/evidence uploads:
      - <= 15 MB
      - %PDF- magic header
      - Rejects embedded /JavaScript, /JS, /Launch, /RichMedia, /OpenAction, /AA, /EmbeddedFiles
    """
    if not uploaded_file:
        raise ValidationError("No PDF file was provided.")

    if getattr(uploaded_file, 'size', 0) > MAX_PDF_BYTES:
        raise ValidationError("PDF file exceeds the 15 MB upload limit.")

    uploaded_file.seek(0)
    raw_bytes = uploaded_file.read()
    if len(raw_bytes) > MAX_PDF_BYTES:
        raise ValidationError("PDF file exceeds the 15 MB upload limit.")

    if not raw_bytes[:1024].lstrip().startswith(b'%PDF-'):
        raise ValidationError("Invalid PDF file: missing %PDF- magic header.")

    danger = DANGEROUS_PDF_TOKENS.search(raw_bytes)
    if danger:
        raise ValidationError(
            f"PDF rejected for security: active trigger token '{danger.group(0).decode('ascii', 'ignore')}' is prohibited."
        )

    sha256 = compute_sha256_bytes(raw_bytes)
    base = os.path.splitext(os.path.basename(getattr(uploaded_file, 'name', 'document')))[0]
    safe_base = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '-' for ch in base)[:50].strip('-') or 'document'
    filename = f"{safe_base}-{uuid.uuid4().hex[:8]}.pdf"

    return {
        'filename': filename,
        'content_file': ContentFile(raw_bytes),
        'file_size_bytes': len(raw_bytes),
        'mime_type': 'application/pdf',
        'sha256_hash': sha256,
    }
