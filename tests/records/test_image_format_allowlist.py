"""Image originals are decoded only by the accepted Pillow formats (synthetic files)."""
import hashlib
import importlib.metadata
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import extraction_routes as routes
from campaign_tool.records import native_extract


class ImageFormatAllowlistTests(unittest.TestCase):
    def setUp(self):
        try:
            importlib.metadata.version('Pillow')
        except importlib.metadata.PackageNotFoundError:
            self.skipTest('real image decoding requires the pinned optional Pillow distribution')
        from PIL import Image
        self.Image = Image
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def encoded(self, fmt, *, frames=1):
        images = [self.Image.new('RGB', (3, 2), color=(i * 60, 10, 0)) for i in range(frames)]
        output = io.BytesIO()
        try:
            images[0].save(output, format=fmt, save_all=frames > 1, append_images=images[1:])
        finally:
            for image in images:
                image.close()
        return output.getvalue()

    def original(self, name, raw):
        source = self.root / name
        source.write_bytes(raw)
        source.chmod(0o400)
        return source

    def child(self, name, raw):
        source = self.original(name, raw)
        run = self.root / ('run-' + name)
        derived = run / 'derived'
        derived.mkdir(parents=True, mode=0o700)
        form = name.rsplit('.', 1)[1]
        routes._child(source, hashlib.sha256(raw).hexdigest(), form, derived, run)
        return [json.loads(line) for line in (derived / 'units.jsonl').read_bytes().splitlines()], derived

    def test_every_accepted_format_has_an_installed_opener(self):
        # An unregistered name (for example MPO, which only the JPEG opener returns)
        # makes Image.open raise KeyError for every file, not a refusal.
        self.Image.init()
        for fmt in routes.IMAGE_FORMATS:
            self.assertIn(fmt, self.Image.OPEN, fmt)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'full extraction process isolation requires supported Linux runtime')
    def test_bounded_extract_blocks_a_disguised_original_and_keeps_the_accepted_one(self):
        for fmt, status, issues, count in (('PPM', 'blocked', ['decoder_unavailable_or_failed'], 0),
                                           ('PNG', 'complete', [], 1)):
            with self.subTest(fmt=fmt):
                raw = self.encoded(fmt)
                source = self.original(f'bounded-{fmt.lower()}.png', raw)
                output = self.root / f'bounded-{fmt.lower()}'
                output.mkdir(mode=0o700)
                result = routes.extract(source, hashlib.sha256(raw).hexdigest(), output, form='png', timeout=20)
                self.assertEqual(result['status'], status)
                self.assertEqual([issue['code'] for issue in result['issues']], issues)
                self.assertEqual(len(result.get('units') or []), count)

    def test_foreign_format_behind_an_image_extension_is_refused_without_units(self):
        for fmt in ('PPM', 'PCX', 'TGA'):
            with self.subTest(fmt=fmt):
                raw = self.encoded(fmt)
                with self.assertRaises(self.Image.UnidentifiedImageError):
                    self.child(f'disguised-{fmt.lower()}.png', raw)
                self.assertFalse((self.root / f'run-disguised-{fmt.lower()}.png' / 'derived' / 'units.jsonl').exists())
                with self.assertRaises(self.Image.UnidentifiedImageError):
                    routes.image_pdf_wrapper(raw)

    def test_accepted_formats_still_decode_even_when_misnamed(self):
        units, _ = self.child('photo.png', self.encoded('JPEG'))
        self.assertEqual([u['data']['format'] for u in units], ['JPEG'])
        units, _ = self.child('camera.jpg', self.encoded('MPO', frames=2))
        self.assertEqual([u['data']['format'] for u in units], ['MPO', 'MPO'])
        self.assertEqual([u['locator']['frame'] for u in units], [1, 2])
        pdf, record = routes.image_pdf_wrapper(self.encoded('PNG'))
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertEqual(record['method'], 'pillow-pdf')

    def test_classification_never_consults_a_foreign_decoder(self):
        self.Image.init()
        factory, accept = self.Image.OPEN['PPM']
        spy = mock.Mock(side_effect=factory)
        for name, raw, consulted in (('disguised.png', self.encoded('PPM'), 0),
                                     ('plain.png', self.encoded('PNG'), 0)):
            with self.subTest(name=name):
                source = self.original(name, raw)
                pipeline = SimpleNamespace(ocr_tools={'fake': True}, _alert=mock.Mock(),
                                           _original=mock.Mock(return_value={'storage_path': str(source)}),
                                           _form=mock.Mock(return_value='png'))
                spy.reset_mock()
                with mock.patch.dict(self.Image.OPEN, {'PPM': (spy, accept)}):
                    # Both reach the bounded parser; only the accepted decoders may open them first.
                    self.assertEqual(native_extract.classify_form(pipeline, 'a' * 64, missing=[]), ('png', None))
                self.assertEqual(spy.call_count, consulted)
                pipeline._alert.assert_not_called()


if __name__ == '__main__':
    unittest.main()
