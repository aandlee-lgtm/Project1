import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from helpers import make_jpeg
import insta20

insta20.aesthetics = lambda preview: None   # the same scoring on every platform; see AestheticsTest


def picture(path, seed, size=(1200, 900)):
    """A distinct low-frequency colour scene per seed."""
    blocks = np.random.default_rng(seed).integers(0, 255, (5, 6, 3), dtype='uint8')
    Image.fromarray(blocks).resize(size, Image.Resampling.BICUBIC).save(path, quality=90)


class Insta20Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.out = Path(tmp.name, 'src'), Path(tmp.name, 'out')
        self.src.mkdir()

    def run_it(self, count=20):
        return insta20.run(self.src, count, self.out, progress=lambda _: None)

    def test_twenty_exported_and_originals_untouched(self):
        for i in range(26):
            picture(self.src / f'p{i}.jpg', i)
        (self.src / 'broken.jpg').write_bytes(b'not a photo')
        picture(self.src / 'tiny.jpg', 99, (300, 200))
        before = {p.name: p.read_bytes() for p in self.src.iterdir()}
        out, picks, skipped = self.run_it()
        self.assertEqual(len(picks), 20)
        self.assertEqual(len(list(out.glob('*.jpg'))), 20)
        self.assertTrue((out / 'index.html').exists())
        self.assertEqual({p.name for p, _ in skipped}, {'broken.jpg', 'tiny.jpg'})
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.src.iterdir()})

    def test_one_frame_per_burst_and_the_sharp_one(self):
        for i, blur in enumerate((6, 0, 6)):
            make_jpeg(self.src / f'burst{i}.jpg', 1, f'2026:01:01 10:00:0{i}', blur=blur, size=(1200, 800))
        for i in range(3):
            picture(self.src / f'p{i}.jpg', i)
        _, picks, _ = self.run_it(4)
        self.assertEqual([p['path'].name for p in picks if p['path'].name.startswith('burst')], ['burst1.jpg'])
        self.assertFalse(any(p['repeat'] for p in picks))

    def test_small_folder_returns_everything_and_marks_repeats(self):
        picture(self.src / 'a.jpg', 1)
        picture(self.src / 'b.jpg', 1)
        _, picks, _ = self.run_it()
        self.assertEqual([p['repeat'] for p in picks], [False, True])

    def test_brighter_version_of_the_same_picture_is_a_repeat(self):
        picture(self.src / 'a.jpg', 1)
        with Image.open(self.src / 'a.jpg') as im:
            im.point(lambda v: v * .5).save(self.src / 'dark.jpg')
        picture(self.src / 'b.jpg', 2)
        _, picks, _ = self.run_it()
        self.assertEqual([p['repeat'] for p in picks], [False, False, True])

    def test_raw_and_jpeg_pair_counts_once(self):
        for name in ('A.NEF', 'A.JPG', 'B.NEF'):
            (self.src / name).touch()
        self.assertEqual({p.name for p in insta20.find_photos(self.src)}, {'A.JPG', 'B.NEF'})

    def test_export_is_upright_and_has_no_metadata(self):
        make_jpeg(self.src / 'a.jpg', 1, '2026:01:01 10:00:00', size=(3000, 2000), orientation=6)
        out, _, _ = self.run_it()
        with Image.open(next(out.glob('*.jpg'))) as im:
            self.assertEqual(im.size, (1440, 2160))
            self.assertFalse(dict(im.getexif()))


class AestheticsTest(unittest.TestCase):
    def row(self, look, utility=False):
        raw = {'sharpness': .1, 'focus': .1, 'composition': 60, 'exposure': 99, 'colour_strength': .3, 'light': 60}
        return {'raw': raw, 'scores': {}, 'aesthetics': look, 'utility': utility, 'awkward': False}

    def test_apple_score_leads_and_documents_sink(self):
        good, dull, receipt = rows = [self.row(90), self.row(30), self.row(90, True)]
        self.assertTrue(insta20.score(rows))
        self.assertGreater(good['score'], dull['score'])
        self.assertGreater(good['score'], receipt['score'])

    def test_apple_score_ignored_unless_available_for_every_photo(self):
        rows = [self.row(90), self.row(None)]
        self.assertFalse(insta20.score(rows))
        self.assertEqual(rows[0]['score'], rows[1]['score'])


if __name__ == '__main__':
    unittest.main()
