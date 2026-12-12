"""Offline regression tests for preview export; no Autodesk installation needed."""
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.modules['adsk'] = Mock()
sys.modules['adsk.core'] = Mock()
sys.modules['adsk.drawing'] = Mock()
import Exporter as E


def png(size):
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes(size * (size + 1)))) + chunk(b'IEND', b''))


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.file = SimpleNamespace(name='Деталь', versionNumber=2, fileExtension='f3d', dateModified=1700000000)
        self.visibility = SimpleNamespace(**{key: True for key in E.PREVIEW_VISIBILITY})
        self.original_camera = SimpleNamespace(isSmoothTransition=True)
        self.new_camera = SimpleNamespace()
        self.viewport = Mock()
        # Mimic Fusion returning an independent camera snapshot on every read.
        from unittest.mock import PropertyMock
        type(self.viewport).camera = PropertyMock(side_effect=[self.original_camera, self.new_camera, None, None])
        self.ctx = E.Ctx(app=SimpleNamespace(activeViewport=self.viewport), folder=self.folder,
                         formats=[], projects_folders={}, use_active_folder=False,
                         unhide_all=E.UnhideAll.NO, save_sketches=False, num_versions=0,
                         export_non_design_files=False, subfolder_per_model=True, save_preview=True)
        self.doc = Mock()
        self.doc.file = self.file
        self.doc.design.objectVisibility = self.visibility
        self.create = E.adsk.core.SaveImageFileOptions.create
        self.create.side_effect = lambda name: SimpleNamespace(filename=name)
        self.viewport.saveAsImageFileWithOptions.side_effect = self.write_image
        self.addCleanup(self.create.reset_mock, side_effect=True)
        self.logger = patch.object(E, 'log', Mock())
        self.logger.start()
        self.addCleanup(self.logger.stop)

    def write_image(self, options):
        self.assertEqual((options.width, options.height), (1024, 1024))
        self.assertTrue(options.isBackgroundTransparent)
        self.assertTrue(self.new_camera.isFitView)
        self.assertFalse(any(vars(self.visibility).values()))
        Path(options.filename).write_bytes(png(1024))
        return True

    def test_preview_and_skip(self):
        ctx = self.ctx.extend('Деталь')
        path = ctx.folder / 'Деталь_v2.png'
        self.assertEqual(E.export_preview(ctx, self.doc).saved, 1)
        self.assertEqual(path.read_bytes(), png(1024))
        self.assertTrue(all(vars(self.visibility).values()))
        self.assertEqual(E.export_preview(ctx, self.doc).skipped, 1)
        self.doc.open.assert_called_once()
        self.assertEqual(self.viewport.saveAsImageFileWithOptions.call_count, 1)

    def test_invalid_png_cleanup(self):
        def invalid(options):
            Path(options.filename).write_bytes(png(256))
            return True
        self.viewport.saveAsImageFileWithOptions.side_effect = invalid
        with self.assertRaises(RuntimeError):
            E.export_preview(self.ctx, self.doc)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertTrue(all(vars(self.visibility).values()))

    def test_false_result_cleanup(self):
        self.viewport.saveAsImageFileWithOptions.side_effect = lambda options: False
        with self.assertRaises(RuntimeError):
            E.export_preview(self.ctx, self.doc)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertTrue(all(vars(self.visibility).values()))

    def test_preview_only_visit_and_existing_formats(self):
        ctx = self.ctx._replace(formats=[E.Format.F3D, E.Format.STEP])
        folder = self.folder / self.file.name
        folder.mkdir()
        for suffix in ('f3d', 'step'):
            (folder / f'Деталь_v2.{suffix}').write_bytes(b'existing')
        with patch.object(E, 'LazyDocument') as lazy:
            lazy.return_value.__enter__.return_value = self.doc
            result = E.visit_file(ctx, self.file)
        self.assertEqual(result, E.Counter(saved=1, skipped=2))
        self.assertTrue((folder / 'Деталь_v2.png').exists())
        self.assertEqual((folder / 'Деталь_v2.f3d').read_bytes(), b'existing')

    def test_preview_failure_does_not_stop_geometry(self):
        ctx = self.ctx._replace(formats=[E.Format.F3D, E.Format.STEP])
        with patch.object(E, 'LazyDocument'), patch.object(E, 'export_preview', side_effect=RuntimeError('test')), patch.object(E, 'export_file', return_value=E.Counter(saved=1)) as export:
            result = E.visit_file(ctx, self.file)
        self.assertEqual(result, E.Counter(saved=2, errored=1))
        self.assertEqual(export.call_count, 2)

    def test_disabled_and_non_design(self):
        with patch.object(E, 'LazyDocument'), patch.object(E, 'export_preview') as preview:
            E.visit_file(self.ctx._replace(save_preview=False), self.file)
            E.visit_file(self.ctx, SimpleNamespace(name='drawing', versionNumber=1, fileExtension='f2d'))
            preview.assert_not_called()

    def test_old_settings(self):
        old = self.ctx.to_dict()
        del old['save_preview']
        self.assertFalse(E.Ctx.from_dict(old, self.ctx.app).save_preview)


if __name__ == '__main__':
    unittest.main()
