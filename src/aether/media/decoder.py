"""Disposable local media decoder. Receives only bytes and a bounded operation on stdin."""

import base64
import io
import json
import math
import sys
import wave


def jpeg(image, width):
    image.thumbnail((width, width))
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def palette(image):
    """Coarse names for large areas of saturated colour, independent of OCR."""
    import colorsys

    samples = image.convert("RGBA").resize((48, 48))
    counts = {}
    for r, g, b, alpha in samples.getdata():
        hue, saturation, value = colorsys.rgb_to_hsv(r, g, b)
        if alpha < 128 or saturation < 0.4 or value < 32:
            continue
        name = next(
            name
            for end, name in (
                (15, "red"),
                (45, "orange"),
                (70, "yellow"),
                (160, "green"),
                (200, "cyan"),
                (255, "blue"),
                (315, "purple"),
                (345, "pink"),
                (361, "red"),
            )
            if hue * 360 < end
        )
        counts[name] = counts.get(name, 0) + 1
    return [name for name, count in counts.items() if count >= 48 * 48 * 0.05]


def picture(data, options):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source)
        if options.get("palette"):
            return {"colors": palette(image)}
        w, h = image.size
        x, y = options.get("region", [0, 0])
        if x or y:
            image = image.crop(
                (
                    w // 2 if x > 0 else 0,
                    h // 2 if y > 0 else 0,
                    w // 2 if x < 0 else w,
                    h // 2 if y < 0 else h,
                )
            )
        gray = list(image.convert("L").resize((9, 8)).getdata())
        fingerprint = sum((gray[i] > gray[i + 1]) << i for i in range(72) if i % 9 != 8)
        return {
            "width": w,
            "height": h,
            "fingerprint": fingerprint,
            "colors": palette(image),
            "image": jpeg(image, 2048 if x or y else 320),
        }


def render(data, options):
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(data)
    page = doc[options["page"] - 1]
    scale = min(3, 2048 / max(page.get_size()))
    return {"image": jpeg(page.render(scale=scale).to_pil(), 2048)}


def recording(data, options):
    import av

    # Do not let a playlist or external track request filesystem/network access.
    fmt = {
        "video/mp4": "mov",
        "video/webm": "matroska",
        "audio/mp4": "mov",
        "audio/ogg": "ogg",
        "audio/flac": "flac",
        "audio/mpeg": "mp3",
        "audio/wav": "wav",
    }[options["mime"]]
    with av.open(
        io.BytesIO(data), format=fmt, options={"protocol_whitelist": "pipe", "enable_drefs": "0"}
    ) as source:
        duration = source.duration / av.time_base if source.duration else 0
        at = options.get("at")
        if at is None and options.get("ending") and duration:
            at = duration
        if at is not None and duration and at > duration + 0.1:
            return {"outside": True}
        start = max(0, at - 8) if at is not None else 0
        if start:
            source.seek(int(start * av.time_base))
        result = {"duration": duration}
        if options["action"] == "audio":
            if not source.streams.audio:
                return {"silent": True}
            stream = source.streams.audio[0]
            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as out:
                out.setparams((1, 2, 16000, 0, "NONE", ""))
                for frame in source.decode(stream):
                    time = frame.time or 0
                    if time < start:
                        continue
                    if at is not None and time > at + 8:
                        break
                    for sample in resampler.resample(frame):
                        out.writeframesraw(bytes(sample.planes[0])[: sample.samples * 2])
                    if buf.tell() > 16 * 1024 * 1024:
                        return {"incomplete": True}
            result.update(audio=base64.b64encode(buf.getvalue()).decode("ascii"), offset=start)
            return result
        if not source.streams.video:
            return result
        stream = source.streams.video[0]
        stream.thread_count = 1
        # Dense local window for explicit times; otherwise sample the whole
        # timeline and rank scene changes as well as regular anchor points.
        count = max(4, min(24, math.ceil(math.sqrt(duration or 60))))
        stride = max(0.5, duration / 300) if at is None else 0.25
        candidates = []
        previous = None
        next_time = start
        for frame in source.decode(stream):
            t = frame.time
            if t is None or t < next_time:
                continue
            if at is not None and t > at + 8:
                break
            next_time = t + stride
            image = frame.to_image()
            small = image.convert("L").resize((16, 16)).tobytes()
            delta = (
                sum(abs(a - b) for a, b in zip(previous, small, strict=True)) / 256
                if previous
                else 0
            )
            previous = small
            candidates.append((round(t, 3), delta, jpeg(image, 896)))
            if len(candidates) > 400:
                return {"incomplete": True}
        if not candidates:
            return result
        anchors = {0, len(candidates) - 1}
        if at is not None:
            anchors.add(min(range(len(candidates)), key=lambda i: abs(candidates[i][0] - at)))
        anchors.update(range(0, len(candidates), max(1, math.ceil(len(candidates) / (count / 2)))))
        changes = sorted(range(len(candidates)), key=lambda i: candidates[i][1], reverse=True)
        for i in changes:
            if len(anchors) >= count:
                break
            anchors.add(i)
        result["times"] = [candidates[i][0] for i in sorted(anchors)]
        if options["action"] == "frames":
            result["frames"] = [candidates[i][2] for i in sorted(anchors)]
        else:
            result["image"] = candidates[0][2]
        return result


def main():
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
        resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    options = json.loads(sys.stdin.buffer.readline())
    data = sys.stdin.buffer.read()
    if options["action"] == "document":
        from documents import extract_doc_parts

        result = {"parts": extract_doc_parts(options["ext"], options["mime"], data)}
    elif options["action"] == "page":
        result = render(data, options)
    elif options["action"] == "picture":
        result = picture(data, options)
    else:
        result = recording(data, options)
    out = json.dumps(result, ensure_ascii=False).encode()
    if len(out) <= 32 << 20:
        sys.stdout.buffer.write(out)


if __name__ == "__main__":
    main()
