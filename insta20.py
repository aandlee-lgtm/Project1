"""Insta20: choose a folder, get its 20 most Instagram-worthy photos. No reviewing, no uploading.

    python insta20.py                 # asks for a folder (macOS), or
    python insta20.py ~/Pictures/Trip --count 20

A small companion to PhotoSelect that reuses its decoding, subject finding and burst grouping.
Originals are only read. The picks are saved as JPEGs, with a page showing why each was chosen, in
~/Pictures/Insta20/. Everything runs on this computer.

Score: on macOS 15 and later, 60 % Apple's on-device photo aesthetics score (Vision) and 40 % the
measured qualities below; elsewhere the measured qualities alone. Those are simple heuristics, not taste.
"""
import argparse
import html
import io
import os
import subprocess
import sys
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import numpy as np
from PIL import Image, ImageCms, ImageOps

import analysis
import raw_io
import subject

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF = {'.heic', '.heif'}
except ImportError:
    HEIF = set()

FORMATS = raw_io.FORMATS | HEIF
WEIGHTS = {'focus': .30, 'composition': .20, 'colour': .20, 'light': .20, 'exposure': .10}
LABELS = {'aesthetics': 'Looks great (Apple aesthetics score)', 'focus': 'Sharp subject',
          'composition': 'Well composed', 'colour': 'Vivid colour', 'light': 'Good light and contrast',
          'exposure': 'Clean exposure'}
AESTHETICS_WEIGHT = .6
SAME_SHOT = 88        # % likeness at which two photos count as the same picture
SAME_FRAMING = 96     # % correlation of the small greyscale versions, ignoring brightness
MIN_EDGE = 1000       # smaller images (thumbnails, icons, saved memes) are skipped
EXPORT_EDGE = 2160
PACKAGES = ('.photoslibrary', '.lrdata', '.lrcat-data', '.app')


def find_photos(folder, skip=None):
    """Every photo under folder. A RAW with a JPEG/HEIC of the same name beside it counts once."""
    found = {}
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not d.lower().endswith(PACKAGES)
                         and (skip is None or Path(root, d).resolve() != skip))
        for name in sorted(names):
            path = Path(root, name)
            if name.startswith('.') or path.suffix.lower() not in FORMATS:
                continue
            twins = found.setdefault((root, path.stem.lower()), [])
            twins.append(path)
    out = []
    for twins in found.values():
        ready = [p for p in twins if not raw_io.is_raw(p)]
        out += ready or twins
    return out


def load(path):
    """Upright image. For RAW, the camera's own JPEG when it is big enough: quicker, and the look you saw."""
    if raw_io.is_raw(path):
        preview = raw_io.embedded_preview(path)
        if preview is not None and max(preview.size) >= analysis.PREVIEW_EDGE:
            return preview
    return raw_io.decode_photo(path)[0]


def aesthetics(preview):
    """(score 0-100, is it a screenshot / receipt / document) from macOS Vision, or None if unavailable."""
    modules = subject._modules()
    if modules is None:
        return None
    Vision, Foundation, objc = modules
    request = getattr(Vision, 'VNCalculateImageAestheticsScoresRequest', None)
    if request is None:      # before macOS 15
        return None
    try:
        with objc.autorelease_pool():
            buf = io.BytesIO()
            preview.save(buf, 'JPEG', quality=90)
            raw = buf.getvalue()
            data = Foundation.NSData.dataWithBytes_length_(raw, len(raw))
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, {})
            results = subject._perform(handler, request.alloc().init())
            if not results:
                return None
            return 50 + 50 * float(results[0].overallScore()), bool(results[0].isUtility())
    except Exception:
        return None


def colourfulness(rgb):
    """Hasler and Süsstrunk (2003) colourfulness."""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    rg, yb = r - g, (r + g) / 2 - b
    return float(np.hypot(rg.std(), yb.std()) + .3 * np.hypot(rg.mean(), yb.mean()))


def measure(path):
    """Everything needed to rank one photo, or None when it is too small."""
    full = load(path)
    if max(full.size) < MIN_EDGE:
        return None
    preview = analysis.preview_of(full).convert('RGB')
    raw = analysis.frame_metrics(preview)
    raw['focus'] = analysis.focus_detail(full, subject.find_subject(preview))
    small = np.asarray(preview.resize((256, 256)), dtype=np.float32) / 255
    raw['colour_strength'] = colourfulness(small)
    luma = small @ np.array([.299, .587, .114], dtype=np.float32)
    # full marks for a wide tonal range around a mid brightness; flat, very dark or washed out scores low
    raw['light'] = 100 * min(1, float(luma.std()) / .22) * max(0, 1 - max(0, abs(float(luma.mean()) - .48) - .12) / .36)
    timestamp, camera = raw_io.exif_info(path)
    look = aesthetics(preview)
    ratio = full.width / full.height
    return {'path': Path(path), 'name': str(path), 'timestamp': timestamp, 'raw': raw, 'scores': {},
            'aesthetics': look and look[0],
            'utility': look[1] if look else 'screenshot' in Path(path).name.lower() or
            (Path(path).suffix.lower() == '.png' and not camera),
            'awkward': not 9 / 16 - .01 <= ratio <= 2}


def score(rows):
    """Set row['score'] (0-100) and row['reasons']. Focus and colour are relative to this folder."""
    analysis.normalise(rows)
    lo, hi = np.percentile([r['raw']['colour_strength'] for r in rows], [10, 90])
    # Only when it worked for every photo: the two kinds of score are not comparable with each other.
    use_look = all(r['aesthetics'] is not None for r in rows)
    for r in rows:
        s = r['scores']
        s['colour'] = float(np.clip(50 if hi - lo < 1e-6 else 15 + 80 * (r['raw']['colour_strength'] - lo) / (hi - lo), 0, 100))
        s['light'] = r['raw']['light']
        total = sum(w * s[k] for k, w in WEIGHTS.items())
        parts = {k: s[k] for k in WEIGHTS}
        if use_look:
            total = AESTHETICS_WEIGHT * r['aesthetics'] + (1 - AESTHETICS_WEIGHT) * total
            parts['aesthetics'] = r['aesthetics']
        if s['focus'] < 20:
            total -= 10      # among the softest in the folder
        if r['utility']:
            total -= 40      # screenshots, receipts, documents
        if r['awkward']:
            total -= 15      # panoramas and slivers do not fit the feed
        r['score'] = max(0.0, total)
        best = sorted((k for k in parts if parts[k] >= 60 and k != 'exposure'), key=lambda k: -parts[k])[:3]
        r['reasons'] = [LABELS[k] for k in best] or ['Best of what was left in this folder']
    return use_look


def framing(a, b):
    """0-100 %: how alike the framing is even if one is brighter or darker (exposure brackets, HDR on / off)."""
    x, y = (np.array(r['look']) - np.mean(r['look']) for r in (a, b))
    size = float(np.linalg.norm(x) * np.linalg.norm(y))
    return max(0.0, 100 * float(x @ y) / size) if size > 1e-6 else 0.0


def choose(rows, count):
    """The best photos, with one frame per burst and as much variety as possible.

    A photo much like one already picked loses points; the same shot again is only used when there are
    not enough different photos to reach `count`."""
    analysis.group_bursts(rows)
    left, picks = list(rows), []
    for r in left:
        r['closest'], r['repeat'] = 0.0, False
    while left and len(picks) < count:
        best = max(left, key=lambda r: (not r['repeat'], r['score'] - max(0, r['closest'] - 60) * .5))
        left.remove(best)
        picks.append(best)
        for r in left:
            alike, framed = analysis.likeness(best['raw'], r['raw']), framing(best['raw'], r['raw'])
            r['closest'] = max(r['closest'], alike, framed)
            r['repeat'] = (r['repeat'] or r['group'] == best['group'] or alike >= SAME_SHOT
                           or framed >= SAME_FRAMING)
    return picks


def export(path, target):
    """Save an sRGB JPEG for posting. Metadata, including the location, is left out."""
    if raw_io.is_raw(path):
        im = load(path)
    else:
        with Image.open(path) as source:
            profile = source.info.get('icc_profile')
            im = ImageOps.exif_transpose(source)
            if profile and im.mode == 'RGB':
                try:
                    im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                                                   ImageCms.createProfile('sRGB'))
                except (ImageCms.PyCMSError, OSError):
                    pass
            elif im.mode != 'RGB':
                im = raw_io.decode_photo(path)[0]
    im.thumbnail((EXPORT_EDGE, EXPORT_EDGE), Image.Resampling.LANCZOS)
    clean = Image.new('RGB', im.size)
    clean.paste(im)
    clean.save(target, 'JPEG', quality=93, subsampling=0)


def write_page(out, folder, picks, note):
    cards = ''.join(
        f'<figure><a href="{quote(r["file"])}"><img src="{quote(r["file"])}" alt=""></a><figcaption>'
        f'<b>{n}. {html.escape(r["path"].name)}</b> <span>{r["score"]:.0f}</span><br>'
        f'{html.escape(" · ".join(r["reasons"]))}{"<br><i>Similar to another pick</i>" if r["repeat"] else ""}'
        f'</figcaption></figure>' for n, r in enumerate(picks, 1))
    (out / 'index.html').write_text(f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Insta20: {html.escape(folder.name)}</title>
<style>body{{font:15px/1.45 -apple-system,system-ui,sans-serif;margin:2rem;background:#14181a;color:#e8eeec}}
p,figcaption{{color:#a9b5b2}}main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:1.5rem}}
figure{{margin:0}}img{{width:100%;aspect-ratio:4/5;object-fit:contain;background:#0c0f10}}b{{color:#e8eeec;overflow-wrap:anywhere}}
span{{float:right}}</style><h1>Top {len(picks)} from {html.escape(folder.name)}</h1><p>{html.escape(note)}</p>
<main>{cards}</main></html>''', encoding='utf-8')


def ask_folder():
    if sys.platform != 'darwin':
        return input('Folder with photos: ').strip().strip('"\'')
    script = 'POSIX path of (choose folder with prompt "Choose the folder with your photos")'
    return subprocess.run(['osascript', '-e', script], capture_output=True, text=True).stdout.strip()


def run(folder, count=20, out_root=None, progress=print):
    """Pick and export; returns (output folder, picks, skipped [(path, reason)])."""
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        raise SystemExit(f'Not a folder: {folder}')
    out_root = Path(out_root or Path.home() / 'Pictures' / 'Insta20').expanduser().resolve()
    photos = find_photos(folder, skip=out_root)
    if not photos:
        raise SystemExit('No photos found in that folder.')
    progress(f'Looking at {len(photos)} photos…')
    skipped, done, lock = [], [0], threading.Lock()

    def one(path):
        row = None
        try:
            row = measure(path)
            if row is None:
                reason = f'smaller than {MIN_EDGE} px'
        except Exception as error:      # one bad file must not stop the rest
            reason = str(error) or type(error).__name__
        with lock:
            if row is None:
                skipped.append((path, reason))
            done[0] += 1
            if done[0] % 25 == 0 or done[0] == len(photos):
                progress(f'  {done[0]} / {len(photos)}')
        return row

    with ThreadPoolExecutor(max(1, min(4, (os.cpu_count() or 2) - 1))) as pool:
        rows = [r for r in pool.map(one, photos) if r]
    if not rows:
        raise SystemExit(f'None of the photos could be used. First problem: {skipped[0][0].name}: {skipped[0][1]}')
    use_look = score(rows)
    picks = choose(rows, count)
    out = out_root / f'{folder.name or "photos"} {datetime.now():%Y-%m-%d %H.%M.%S}'
    out.mkdir(parents=True)
    for n, r in enumerate(picks, 1):
        r['file'] = f'{n:02d} {r["path"].stem}.jpg'
        export(r['path'], out / r['file'])
    note = (f'Chosen from {len(photos)} photos' + (f' ({len(skipped)} skipped)' if skipped else '') + '. Scored with ' +
            ("Apple's on-device aesthetics score plus " if use_look else '') + 'focus, composition, colour and light.')
    write_page(out, folder, picks, note)
    progress(note)
    for path, reason in skipped[:10]:
        progress(f'  skipped {path.name}: {reason}')
    return out, picks, skipped


def main():
    parser = argparse.ArgumentParser(description='Pick the most Instagram-worthy photos in a folder.')
    parser.add_argument('folder', nargs='?')
    parser.add_argument('--count', type=int, default=20)
    parser.add_argument('--out', help='where to save the picks (default: ~/Pictures/Insta20)')
    parser.add_argument('--no-open', action='store_true', help='do not open the results page')
    args = parser.parse_args()
    if args.count < 1:
        parser.error('--count must be at least 1')
    folder = args.folder or ask_folder()
    if not folder:
        raise SystemExit('No folder chosen.')
    out, picks, _ = run(folder, args.count, args.out)
    print(f'{len(picks)} picks saved in {out}')
    if not args.no_open:
        webbrowser.open((out / 'index.html').as_uri())


if __name__ == '__main__':
    main()
