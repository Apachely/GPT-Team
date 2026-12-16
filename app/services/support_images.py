"""Bounded raster decoding and owner-scoped, transactional support attachments."""
import base64
import binascii
import hashlib
import io
import json
import warnings

import anyio
from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.models import WarrantyTicketAttachment, WarrantyTicketMessage

MAX_BYTES = 3 * 1024 * 1024
MAX_IMAGES = 3
MAX_BODY = MAX_BYTES * MAX_IMAGES * 4 // 3 + 65536
IMAGE_LIMITER = anyio.CapacityLimiter(2)


class ImageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=MAX_BYTES * 4 // 3 + 4)


async def read_payload(request, model):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "图片总大小超出限制")
        data.extend(chunk)
    try:
        return model.model_validate(json.loads(data))
    except (ValueError, TypeError):
        # Validation errors must not echo image bytes back to the browser/logs.
        raise HTTPException(422, "请求参数无效，每条消息最多附带 3 张图片") from None


def normalize_image(value):
    try:
        raw = base64.b64decode(value.content, validate=True)
        if not raw or len(raw) > MAX_BYTES:
            raise HTTPException(413, "每张图片不能超过 3 MB")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in {"PNG", "JPEG", "WEBP"} or getattr(image, "n_frames", 1) != 1:
                    raise HTTPException(422, "只支持静态 PNG、JPG、WebP 图片")
                if max(image.size) > 8192 or image.width * image.height > 12_000_000:
                    raise HTTPException(422, "图片尺寸过大，请缩小后重试")
                image.load()
                oriented = ImageOps.exif_transpose(image)
                mode = "RGBA" if "A" in oriented.getbands() or "transparency" in image.info else "RGB"
                # Copy pixels into a new image so EXIF, text and other metadata
                # cannot survive. Never persist the caller's original file.
                clean = Image.new(mode, oriented.size)
                clean.paste(oriented.convert(mode))
                output = io.BytesIO()
                clean.save(output, format="PNG" if mode == "RGBA" else "JPEG", quality=90)
                content = output.getvalue()
                if len(content) > MAX_BYTES:
                    raise HTTPException(413, "图片处理后超过 3 MB，请缩小后重试")
                return {"content": content, "content_type": "image/png" if mode == "RGBA" else "image/jpeg",
                        "sha256": hashlib.sha256(content).hexdigest(), "size": len(content),
                        "width": clean.width, "height": clean.height}
    except (ValueError, binascii.Error, UnidentifiedImageError, OSError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise HTTPException(422, "图片损坏或格式不受支持") from None


async def prepare_images(images):
    if len(images) > MAX_IMAGES:
        raise HTTPException(422, "每条消息最多附带 3 张图片")
    return [await anyio.to_thread.run_sync(normalize_image, image, limiter=IMAGE_LIMITER) for image in images]


async def attach_images(db, message, images):
    if not images:
        return
    count, size = (await db.execute(select(
        func.count(WarrantyTicketAttachment.id), func.coalesce(func.sum(WarrantyTicketAttachment.size), 0)
    ).join(WarrantyTicketMessage).where(WarrantyTicketMessage.ticket_id == message.ticket_id))).one()
    if count + len(images) > 30 or size + sum(image["size"] for image in images) > 30 * 1024 * 1024:
        raise HTTPException(422, "此工单的图片附件已达上限")
    await db.flush()
    db.add_all([WarrantyTicketAttachment(message_id=message.id, **image) for image in images])


async def image_hashes(db, message_id):
    return list((await db.scalars(select(WarrantyTicketAttachment.sha256)
        .where(WarrantyTicketAttachment.message_id == message_id).order_by(WarrantyTicketAttachment.id))).all())


async def image_metadata(db, message_ids):
    rows = (await db.execute(select(
        WarrantyTicketAttachment.id, WarrantyTicketAttachment.message_id,
        WarrantyTicketAttachment.width, WarrantyTicketAttachment.height
    ).where(WarrantyTicketAttachment.message_id.in_(message_ids)).order_by(WarrantyTicketAttachment.id))).all()
    result = {}
    for row in rows:
        result.setdefault(row.message_id, []).append({"id": row.id, "width": row.width, "height": row.height})
    return result
