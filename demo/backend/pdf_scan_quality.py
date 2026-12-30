"""Same-size contrast correction and bounded tiny-print recognition."""
from contextlib import closing
from math import ceil, floor

from PIL import Image, ImageChops, ImageFilter, ImageOps

from backend.pdf_tool_common import checkpoint


def _tail(histogram, count):
    """Brightness at the specified number of pixels from the upper tail."""
    for level in range(255, -1, -1):
        count -= histogram[level]
        if count <= 0:
            return level
    return 0


def _faint_ink(sample):
    # Preserve clear, strongly coloured and dark-background pages. Sample
    # nearest neighbours so small, high-contrast glyphs are not blurred away.
    if sample.mode == "RGB":
        if any(hi - lo > 115 for lo, hi in sample.getextrema()):
            return False
        r, g, b = sample.split()
        with closing(r), closing(g), closing(b):
            for other in (r, b):
                with closing(ImageChops.difference(g, other)) as difference:
                    if difference.getextrema()[1] > 18:
                        return False
    with closing(sample.convert("L")) as gray:
        low, high = gray.getextrema()
        if high < 100 or not 4 <= high - low <= 115:
            return False
        # A gradient alone is not ink. Look for a tail of narrow dark strokes
        # stronger than the opposing bright tail of ordinary scanner noise.
        with closing(gray.filter(ImageFilter.BoxBlur(3))) as local, \
                closing(ImageChops.subtract(local, gray, offset=128)) as edges:
            hist = edges.histogram()
        # A few lines on a mostly empty page can occupy well below 1%.
        # Restrict enhancement to weak edges. Stronger strokes already
        # contain enough contrast, especially for densely spaced small type.
        count = max(16, gray.width * gray.height // 3000)
        dark = _tail(hist, count) - 128
        bright = _tail(hist[::-1], count) - 127
        return 4 <= dark <= 14 and 5 * dark >= 6 * bright


def _correct(image):
    # Estimate the paper on a coarse grid. Interpolation follows soft shadows
    # without rotating, resizing or thresholding the characters themselves.
    grid = tuple(max(1, n // 32) for n in image.size)
    with closing(image.convert("L")) as gray, \
            closing(gray.resize(grid, Image.Resampling.BOX)) as small, \
            closing(small.filter(ImageFilter.GaussianBlur(1))) as smooth, \
            closing(smooth.resize(gray.size, Image.Resampling.BILINEAR)) as paper:
        ink = ImageChops.subtract(paper, gray)
    with closing(ink):
        hist = ink.histogram()
        area = image.width * image.height
        signal = _tail(hist, max(1, area // 500))
        floor = min(_tail(hist, max(1, area // 20)), round(signal * .14))
        gain = min(15, 220 / max(1, signal - floor))
        return ink.point([max(0, 255 - round(gain * max(0, i - floor))) for i in range(256)])


def recognize_scan(engine, image):
    """Run once under the caller's OCR lock. Never modify or retain the source."""
    if (not isinstance(image, Image.Image) or image.mode not in ("RGB", "L")
            or min(image.size) < 16 or max(image.size) > 3000):
        return engine(image)
    scale = min(1, 720 / max(image.size))
    size = tuple(max(1, round(v * scale)) for v in image.size)
    with closing(image.resize(size, Image.Resampling.NEAREST)) as sample:
        faded = _faint_ink(sample)
    if not faded:
        return engine(image)
    with closing(_correct(image)) as corrected:
        checkpoint()
        return engine(corrected)


def _han(char):
    return "\u4e00" <= char <= "\u9fff" and not char.isnumeric()


def _preferred_line(word, options, trusted):
    # Only accept a whole recognizer output. Protect numbers (including
    # Chinese numerals), punctuation, Latin letters and all spacing.
    old = word.value
    for score, text in sorted(options, reverse=True):
        if not .90 <= score <= 1 or len(old) != len(text):
            continue
        changed = [i for i in range(len(old)) if old[i] != text[i]]
        if len(changed) != 1 or not all(_han(s[changed[0]]) for s in (old, text)):
            continue
        if any(other != text and other_score > score + .01 for other_score, other in options):
            continue
        if score >= .96 and score >= word.confidence + .03:
            return text, score
        # A near tie needs independent evidence: a neighbouring Han pair
        # in a high-confidence line on this page, absent for the old form.
        def repeated(line):
            i = changed[0]
            for start in (i-1, i):
                pair = line[start:start+2]
                if len(pair) == 2 and all(map(_han, pair)) and any(pair in s for s in trusted):
                    return True
            return False

        if score >= word.confidence - .02 and repeated(text) and not repeated(old):
            return text, score


def refine_small_text(engine, image, words):
    """Retry up to six short, uncertain lines under the caller's OCR lock."""
    if (image.mode not in ("L", "RGB") or not callable(getattr(engine, "recognize_txt", None))
            or not callable(getattr(engine, "load_img", None))):
        return
    targets = []
    for word in words:
        x, y, right, bottom = word.box
        height = bottom - y
        if (word.confidence is not None and .5 <= word.confidence < .95
                and 6 <= height < 16 and height <= right-x <= min(256, height*18)
                and 0 <= x < right <= image.width and 0 <= y < bottom <= image.height
                and 2 <= len(word.value) <= 32 and sum(map(_han, word.value)) >= 2):
            targets.append(word)
            if len(targets) == 6:
                break
    if not targets:
        return
    checkpoint()
    try:
        crops = []
        for word in targets:
            x, y, right, bottom = word.box
            # Vary the surrounding paper, not the full page or its geometry.
            for pad, cutoff in ((1, 0), (3, (1, 3))):
                box = (max(0, floor(x)-pad), max(0, floor(y)-pad),
                       min(image.width, ceil(right)+pad+1), min(image.height, ceil(bottom)+pad+1))
                with closing(image.crop(box)) as crop, closing(ImageOps.autocontrast(crop, cutoff)) as view:
                    crops.append(engine.load_img(view))
        result = engine.recognize_txt(crops)
        checkpoint()
        if len(result.txts) != len(crops) or len(result.scores) != len(crops):
            return
        options = [(float(score), text) for score, text in zip(result.scores, result.txts)]
        if any(not 0 <= score <= 1 or not isinstance(text, str) for score, text in options):
            return
        trusted = [w.value for w in words if w.confidence is not None and w.confidence >= .98]
        choices = [_preferred_line(w, options[i*2:i*2+2], trusted) for i, w in enumerate(targets)]
    except InterruptedError:
        raise
    except Exception:
        # Optional recognizer interface differs across RapidOCR versions.
        return
    for word, choice in zip(targets, choices):
        if choice:
            word.value, score = choice
            # A second opinion must never clear the first pass's review flag.
            word.confidence = min(word.confidence, score)
