import adsk.core
import adsk.drawing
import traceback
from pathlib import Path
from datetime import datetime
from typing import NamedTuple, List, Set, Dict
from enum import Enum, StrEnum
from dataclasses import dataclass
import hashlib
import re
from collections import defaultdict
import itertools
import json
import os
from functools import partial
import zipfile
import base64
from contextlib import contextmanager
import struct
import math

# If you have a bunch of files already existing and really want the files' date-modified attr
# to be correct but don't want to rerun an export, you can change this to True for a single run, then
# probably change it back so you're not spamming the pointless attr change every time
update_existing_file_times = False

# Older versions of this script used '_' as seperator but Fusion 360 uses ' ' per default in manual exports.
VERSION_SEPARATOR = '_' # use either ' ' or '_'

log_file = None
log_fh = None

handlers = []
# map from presentation of `project/folder` shown in UI to (project id, folder id)
# and also from `project` to (project id, None) if subfolders not enabled
# this is kinda hacky but not sure how reliable keying on the list item itself is
project_folders_d = {} # {f'{project.name}/{folder.name}': (project.id, folder.id)}

last_settings_path = Path(__file__).parent / 'last_settings.json'

def log(*args):
    print(*args, file=log_fh)
    log_fh.flush()

def init_directory(name):
    directory = Path(name)
    directory.mkdir(exist_ok=True)
    return directory

def init_logging(directory):
    global log_file, log_fh
    log_file = directory / '{:%Y_%m_%d_%H_%M}.txt'.format(datetime.now())
    log_fh = open(log_file, 'a', encoding="utf-8")

def load_last_settings():
    if not last_settings_path.exists():
        return {}
    with open(last_settings_path) as fh:
        return json.load(fh)

def save_last_settings(d):
    with open(last_settings_path, 'w') as fh:
        json.dump(d, fh, indent=2)

@contextmanager
def atomic_write(dst: Path):
    # keep the real extension last: Fusion's exporters append their own extension
    # when the path doesn't already end in one (foo.step.tmp -> foo.step.tmp.stp)
    tmp = dst.with_name(f'{dst.stem}.tmp{dst.suffix}')
    try:
        yield tmp
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)

# Having f3d first dictates the order we process calls to export_file, and we want f3d first so that
# things aren't unhidden when we take the thumbnail
class Format(Enum):
    F3D = 'f3d'
    STEP = 'step'
    STL = 'stl'
    IGES = 'igs'
    SAT = 'sat'
    SMT = 'smt'
    TMF = '3mf'
    PDF = 'pdf'

FormatFromName = {x.value: x for x in Format}

DEFAULT_SELECTED_FORMATS = {Format.F3D.value, Format.STEP.value}

class UnhideAll(StrEnum):
    NO = 'no'     # export only what is visible, don't unhide anything
    YES = 'yes'   # unhide all bodies in the single export
    BOTH = 'both' # export twice: once as-is and once (with this suffix) with all bodies unhidden

UnhideAllFromName = {x.value: x for x in UnhideAll}

# appended to the version number of the additional export made in UnhideAll.BOTH mode,
# ie `model_v3_all_bodies.stp` alongside the as-is `model_v3.stp`
UNHIDDEN_EXPORT_SUFFIX = '_all_bodies'

# (mode, label shown in the UI dropdown)
UNHIDE_ALL_CHOICES = [
    (UnhideAll.NO, '[No] Do not unhide'),
    (UnhideAll.YES, '[Yes] Unhide all bodies in the export'),
    (UnhideAll.BOTH, '[Both] Also save a separate export with all bodies unhidden (if any are hidden)'),
]
UNHIDE_ALL_LABEL_TO_VALUE = {label: mode.value for mode, label in UNHIDE_ALL_CHOICES}

archive_extensions = ['.zip', '.rar', '.gz', '.tar.gz', '.tar.bz2', '.tar.xz']

class Ctx(NamedTuple):
    app: adsk.core.Application
    folder: Path
    formats: List[Format]
    projects_folders: Dict[str, List[str]] # {projectId: [folderId+]} empty list is taken to mean "no filter"
    use_active_folder: bool
    unhide_all: UnhideAll
    save_sketches: bool
    num_versions: int # -1 means all versions
    export_non_design_files: bool
    subfolder_per_model: bool = False  # defaulted so settings saved before this option still load
    save_mesh_bodies: bool = False  # defaulted so settings saved before this option still load
    save_preview: bool = False  # optional, backward compatible with saved settings

    def extend(self, other):
        return self._replace(folder=self.folder / other)

    def to_dict(self):
        d = self._asdict()
        d.pop('app')
        d['folder'] = str(d['folder'])
        d['formats'] = [x.value for x in d['formats']]
        d['projects_folders'] = {k: list(v) for k, v in d['projects_folders'].items()}
        d['unhide_all'] = d['unhide_all'].value
        return d

    def dumps(self):
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_dict(cls, d, app):
        d['app'] = app
        d['folder'] = Path(d['folder'])
        d['formats'] = [FormatFromName[x] for x in d['formats']]
        d['projects_folders'] = {k: set(v) for k, v in d['projects_folders'].items()}
        # settings saved before unhide_all became a 3-way choice stored a bool
        if isinstance(d['unhide_all'], bool):
            d['unhide_all'] = UnhideAll.YES if d['unhide_all'] else UnhideAll.NO
        else:
            d['unhide_all'] = UnhideAllFromName[d['unhide_all']]
        return cls(**d)

    def has_show_folders(self):
        return any(len(v) > 0 for v in self.projects_folders.values())

class LazyDocument:
    def __init__(self, ctx: Ctx, file: adsk.core.DataFile):
        self._ctx = ctx
        self._document = None
        self.file = file
        self.unhidden = False

    def open(self):
        if self._document is not None:
            return
        log(f'Opening `{self.file.name}` v{self.file.versionNumber}')
        self._document = self._ctx.app.documents.open(self.file)
        self._document.activate()

    def unhide_all(self):
        if self.unhidden:
            return
        unhide_all_in_document(self._document)
        self.unhidden = True

    def close(self):
        if self._document is None:
            return
        log(f'Closing `{self.file.name}` v{self.file.versionNumber}')
        self._document.close(False)  # don't save changes

    @property
    def design(self):
        return design_from_document(self._document)

    @property
    def rootComponent(self):
        return self.design.rootComponent

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

@dataclass
class Counter:
    saved: int = 0
    skipped: int = 0
    errored: int = 0

    def __add__(self, other):
        return Counter(
            self.saved + other.saved,
            self.skipped + other.skipped,
            self.errored + other.errored,
        )
    def __iadd__(self, other):
        self.saved += other.saved
        self.skipped += other.skipped
        self.errored += other.errored
        return self

def design_from_document(document: adsk.core.Document):
    return adsk.fusion.FusionDocument.cast(document).design

def unhide_all_in_document(document: adsk.core.Document):
    unhide_all_in_component(design_from_document(document).rootComponent)

def show(item, attr='isLightBulbOn'):
    """
    Some items can't be changed (eg in externally referenced components), so log and keep going instead
    of letting one failure stop every non-f3d export of the document
    """
    try:
        # only write when hidden: each write is a change to the design that Fusion has to process, and most
        # things are already visible
        if not getattr(item, attr):
            setattr(item, attr, True)
    except Exception:
        log(f'Could not set {attr} on `{getattr(item, "name", item)}`\n{traceback.format_exc()}')

def unhide_all_in_component(component):
    show(component, 'isBodiesFolderLightBulbOn')
    show(component, 'isSketchFolderLightBulbOn')

    for brep in component.bRepBodies:
        show(brep)

    for body in component.meshBodies:
        show(body)

    # I find the name occurrences very confusing, but apparently that is what a sub-component is called
    for occurrence in component.occurrences:
        show(occurrence)
        unhide_all_in_component(occurrence.component)

def is_hidden(item, attr='isLightBulbOn') -> bool:
    try:
        return not getattr(item, attr)
    except Exception:
        # if the state can't be read (eg externally referenced components), assume hidden so
        # we still produce the unhidden variant rather than silently dropping hidden bodies
        log(f'Could not read {attr} on `{getattr(item, "name", item)}`, assuming hidden\n{traceback.format_exc()}')
        return True

def has_hidden_bodies(component) -> bool:
    bodies = list(component.bRepBodies) + list(component.meshBodies)
    if bodies and is_hidden(component, 'isBodiesFolderLightBulbOn'):
        return True
    if any(is_hidden(body) for body in bodies):
        return True

    for occurrence in component.occurrences:
        if is_hidden(occurrence) or has_hidden_bodies(occurrence.component):
            return True

    return False

def sanitize_filename(name: str) -> str:
    """
    Remove "bad" characters from a filename. Right now just punctuation that Windows doesn't like
    If any chars are removed, we append _{hash} so that we don't accidentally clobber other files
    since eg `Model 1/2` and `Model 1 2` would otherwise have the same name
    """
    # this list of characters is just from trying to rename a file in Explorer (on Windows)
    # I think the actual requirements are per fileystem and will be different on Mac
    # I'm not sure how other unicode chars are handled
    with_replacement = re.sub(r'[:\\/*?<>|"]', ' ', name)
    if name == with_replacement:
        return name
    log(f'filename `{name}` contained bad chars, replacing by `{with_replacement}`')
    hash = hashlib.sha256(name.encode()).hexdigest()[:8]
    return f'{with_replacement}_{hash}'

def set_mtime(path: Path, time: int):
    """utime wants to set atime and mtime, we just set it the same"""
    os.utime(path, (time, time))

def output_path_exists(path: Path, file: adsk.core.DataFile) -> bool:
    """
    Check if the file path already exists with version extension.
    Also checks for archived versions of the files to export and if update_existing_file_times
    is set, updates the mtime of existing files (not the archives).
    """
    if path.exists():
        if update_existing_file_times:
            set_mtime(path, file.dateModified)
            log(f'{path} already exists, but mtime was corrected')
        else:
            log(f'{path} already exists, skipping')
        return True

    for archive_extension in archive_extensions:
        archive_path = path.with_name(path.name + archive_extension)
        if archive_path.exists():
            log(f'{path} already exists as archive, skipping')
            return True

    return False

# component: adsk.core.Component but that doesn't exist for some reason?
# sketch   : adsk.core.Sketch likewise
def export_sketch(ctx: Ctx, doc: LazyDocument, component, sketch):
    output_path = ctx.folder / f'{sanitize_filename(sketch.name)}{VERSION_SEPARATOR}v{doc.file.versionNumber}.dxf'
    if output_path_exists(output_path, doc.file):
        return Counter(skipped=1)

    log(f'Exporting sketch {sketch.name} in {component.name} to {output_path}')
    output_path.parent.mkdir(exist_ok=True, parents=True)
    with atomic_write(output_path) as tmp_path:
        sketch.saveAsDXF(str(tmp_path))
    set_mtime(output_path, doc.file.dateModified)
    return Counter(saved=1)

def visit_sketches(ctx: Ctx, doc: LazyDocument, component):
    counter = Counter()
    for sketch in component.sketches:
        try:
            counter += export_sketch(ctx, doc, component, sketch)
        except Exception:
            log(traceback.format_exc())
            counter.errored += 1

    for occurrence in component.occurrences:
        counter += visit_sketches(ctx.extend(sanitize_filename(occurrence.name)), doc, occurrence.component)

    return counter


def _write_mesh_body_as_stl(mesh_body, path: Path):
    """Write a MeshBody to a binary STL file.

    createSTLExportOptions does not accept a MeshBody as the export entity
    (it silently produces no file), so we write the STL directly from the
    mesh geometry.  mesh_body.mesh returns a PolygonMesh whose properties
    are nodeCoordinates (list of Point3D) and triangleNodeIndices (flat
    list of vertex indices, 3 per triangle).
    """
    mesh = mesh_body.mesh  # adsk.fusion.PolygonMesh

    # Grab each property once: Fusion rebuilds the Python list on every access
    coords = mesh.nodeCoordinates          # iterable of Point3D (internal units = cm)
    tri_idx = mesh.triangleNodeIndices     # flat list, 3 ints per triangle

    # Fusion's internal unit is cm; STL has no unit metadata and the de-facto
    # convention (FreeCAD, PrusaSlicer, etc.) is mm, so scale by 10.
    CM_TO_MM = 10.0
    verts = [(c.x * CM_TO_MM, c.y * CM_TO_MM, c.z * CM_TO_MM) for c in coords]
    tri_count = len(tri_idx) // 3

    with open(path, 'wb') as f:
        f.write(b'\x00' * 80)                          # 80-byte header
        f.write(struct.pack('<I', tri_count))           # triangle count (uint32 LE)
        for i in range(tri_count):
            i1 = tri_idx[i * 3]
            i2 = tri_idx[i * 3 + 1]
            i3 = tri_idx[i * 3 + 2]
            p1, p2, p3 = verts[i1], verts[i2], verts[i3]
            # Face normal via cross product of two edges
            ux, uy, uz = p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]
            vx, vy, vz = p3[0] - p1[0], p3[1] - p1[1], p3[2] - p1[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            nlen = math.hypot(nx, ny, nz)
            if nlen > 1e-12:
                nx, ny, nz = nx / nlen, ny / nlen, nz / nlen
            f.write(struct.pack('<3f', nx, ny, nz))    # normal
            f.write(struct.pack('<3f', *p1))            # vertex 1
            f.write(struct.pack('<3f', *p2))            # vertex 2
            f.write(struct.pack('<3f', *p3))            # vertex 3
            f.write(struct.pack('<H', 0))               # attribute byte count


def export_mesh_body(ctx: Ctx, doc: LazyDocument, component, mesh_body):
    output_path = ctx.folder / f'{sanitize_filename(mesh_body.name)}{VERSION_SEPARATOR}v{doc.file.versionNumber}.stl'
    if output_path_exists(output_path, doc.file):
        return Counter(skipped=1)

    log(f'Exporting mesh body {mesh_body.name} in {component.name} to {output_path}')
    output_path.parent.mkdir(exist_ok=True, parents=True)
    with atomic_write(output_path) as tmp_path:
        _write_mesh_body_as_stl(mesh_body, tmp_path)
    set_mtime(output_path, doc.file.dateModified)
    return Counter(saved=1)


def visit_mesh_bodies(ctx: Ctx, doc: LazyDocument, component):
    counter = Counter()
    for mesh_body in component.meshBodies:
        try:
            counter += export_mesh_body(ctx, doc, component, mesh_body)
        except Exception:
            log(traceback.format_exc())
            counter.errored += 1

    for occurrence in component.occurrences:
        counter += visit_mesh_bodies(ctx.extend(sanitize_filename(occurrence.name)), doc, occurrence.component)

    return counter

def tree_gen(file: adsk.core.DataFile) -> Path:
    folders = []
    df = file
    while True:
        if not df.parentFolder:
            break
        folders.append(sanitize_filename(df.parentFolder.name))
        df = df.parentFolder

    folders.reverse()
    return Path(*folders)

def export_filename(ctx: Ctx, file: adsk.core.DataFile, format: Format=None, suffix=''):
    extension = file.fileExtension if format is None else format.value
    sanitized = sanitize_filename(file.name)
    name = f'{sanitized}{VERSION_SEPARATOR}v{file.versionNumber}{suffix}.{extension}'
    return ctx.folder / name

def export_file(ctx: Ctx, format: Format, doc: LazyDocument, suffix='') -> Counter:
    output_path = export_filename(ctx, doc.file, format, suffix)
    if output_path_exists(output_path, doc.file):
        return Counter(skipped=1)

    doc.open()

    design = doc.design
    em = design.exportManager

    output_path.parent.mkdir(exist_ok=True, parents=True)
    with atomic_write(output_path) as tmp_path:
        output_path_s = str(tmp_path)

        if format == Format.F3D:
            options = em.createFusionArchiveExportOptions(output_path_s)
        elif format == Format.STL:
            options = em.createSTLExportOptions(design.rootComponent, output_path_s)
        elif format == Format.TMF:
            options = em.createC3MFExportOptions(design.rootComponent, output_path_s)
        elif format == Format.STEP:
            options = em.createSTEPExportOptions(output_path_s)
        elif format == Format.IGES:
            options = em.createIGESExportOptions(output_path_s)
        elif format == Format.SAT:
            options = em.createSATExportOptions(output_path_s)
        elif format == Format.SMT:
            options = em.createSMTExportOptions(output_path_s)

        else:
            raise Exception(f'Got unknown export format {format}')

        # f3d already saves everything that is hidden and for the thumbnail to look nice, we don't want to unhide everything
        # Note that because unhiding is a mutation, the order of calls to export_file matters, but f3d will be first
        if ctx.unhide_all == UnhideAll.YES and format != Format.F3D:
            doc.unhide_all()

        em.execute(options)

    # add a preview thumbnail
    if format == Format.F3D:
        thumb_b64 = design.rootComponent.createThumbnail(256, 256, 'PNG').getAsBase64String()
        with zipfile.ZipFile(output_path, 'a') as zf:
            with zf.open('FusionAssetName[Active]/Previews/small.png', 'w') as fh:
                fh.write(base64.b64decode(thumb_b64))

    set_mtime(output_path, doc.file.dateModified)
    log(f'Saved {output_path}')

    return Counter(saved=1)

# Use the model/version name so historical previews never overwrite each other.
PREVIEW_SIZE = 1024
PREVIEW_VISIBILITY = (
    'isJointOriginAxesVisible', 'isJointOriginsVisible', 'isJointsVisible',
    'isOriginAxesVisible', 'isOriginPlanesVisible', 'isOriginPointsVisible',
    'isSketchesVisible', 'isUserWorkAxesVisible', 'isUserWorkPlanesVisible',
    'isUserWorkPointsVisible',
)


def export_preview(ctx: Ctx, doc: LazyDocument) -> Counter:
    output_path = export_filename(ctx, doc.file).with_suffix('.png')
    if output_path_exists(output_path, doc.file):
        return Counter(skipped=1)

    doc.open()
    output_path.parent.mkdir(exist_ok=True, parents=True)
    viewport = ctx.app.activeViewport
    original_camera = viewport.camera
    visibility = None
    visibility_state = {}
    try:
        # Display-only switches: do not change the bodies or their lightbulbs.
        try:
            visibility = doc.design.objectVisibility
            for attr in PREVIEW_VISIBILITY:
                try:
                    old = getattr(visibility, attr)
                    if old:
                        visibility_state[attr] = old
                        setattr(visibility, attr, False)
                except Exception:
                    log(f'Preview: could not hide {attr}')
        except Exception:
            log('Preview: object visibility controls unavailable')

        camera = viewport.camera
        camera.viewOrientation = adsk.core.ViewOrientations.IsoTopRightViewOrientation
        camera.cameraType = adsk.core.CameraTypes.OrthographicCameraType
        camera.isSmoothTransition = False
        camera.isFitView = True
        viewport.camera = camera
        viewport.refresh()

        with atomic_write(output_path) as tmp_path:
            options = adsk.core.SaveImageFileOptions.create(str(tmp_path))
            options.width = PREVIEW_SIZE
            options.height = PREVIEW_SIZE
            options.isBackgroundTransparent = True
            options.isAntiAliased = True
            if not viewport.saveAsImageFileWithOptions(options):
                raise RuntimeError('Fusion returned false while saving preview')
            # Refuse an empty or malformed output before publishing it.
            with tmp_path.open('rb') as image:
                header = image.read(24)
            if (len(header) != 24 or header[:8] != b'\x89PNG\r\n\x1a\n'
                    or header[12:16] != b'IHDR'
                    or struct.unpack('>II', header[16:24]) != (PREVIEW_SIZE, PREVIEW_SIZE)):
                raise RuntimeError('Fusion did not produce the requested 1024 x 1024 PNG')
    finally:
        for attr, old in visibility_state.items():
            try:
                setattr(visibility, attr, old)
            except Exception:
                log(f'Preview: could not restore {attr}\n{traceback.format_exc()}')
        try:
            original_camera.isSmoothTransition = False
            viewport.camera = original_camera
            viewport.refresh()
        except Exception:
            log(f'Preview: could not restore camera\n{traceback.format_exc()}')

    set_mtime(output_path, doc.file.dateModified)
    log(f'Saved preview {output_path}')
    return Counter(saved=1)


def export_drawing(ctx: Ctx, format: Format, doc: LazyDocument) -> Counter:
    output_path = export_filename(ctx, doc.file, format)
    if output_path_exists(output_path, doc.file):
        return Counter(skipped=1)

    doc.open()

    drawing = adsk.drawing.Drawing.cast(ctx.app.activeProduct)
    em: adsk.drawing.DrawingExportManager = drawing.exportManager

    output_path.parent.mkdir(exist_ok=True, parents=True)
    with atomic_write(output_path) as tmp_path:
        output_path_s = str(tmp_path)

        options = em.createPDFExportOptions(output_path_s)

        em.execute(options)
    log(f'PDF created {output_path}')
    set_mtime(output_path, doc.file.dateModified)
    log(f'Saved {output_path}')

    return Counter(saved=1)


def visit_file(ctx: Ctx, file: adsk.core.DataFile) -> Counter:
    log(f'Visiting file {file.name} v{file.versionNumber}.{file.fileExtension}')

    counter = Counter()

    # all versions and formats of a model (and its sketches) go together in <folder>/<model name>/
    if ctx.subfolder_per_model:
        ctx = ctx.extend(sanitize_filename(file.name))

    if file.fileExtension != 'f3d' and file.fileExtension != 'f2d':
        if not ctx.export_non_design_files:
            log(f'Skipping non-design file {file.name} with extension {file.fileExtension}')
            counter.skipped += 1
            return counter

        log(f'file {file.name} has extension {file.fileExtension} attempting direct download')

        try:
            output_path = export_filename(ctx, file)
            if output_path_exists(output_path, file):
                counter.skipped += 1
                return counter

            output_path.parent.mkdir(exist_ok=True, parents=True)

            with atomic_write(output_path) as tmp_path:
                file.download(str(tmp_path), None)  # Synchronous download

            set_mtime(output_path, file.dateModified)
            log(f'Saved {output_path}')
            counter.saved += 1

        except Exception:
            counter.errored += 1
            log(traceback.format_exc())

        return counter

    with LazyDocument(ctx, file) as doc:

        # Capture before any unhide operations, independently of other exports.
        if ctx.save_preview and file.fileExtension == 'f3d':
            try:
                counter += export_preview(ctx, doc)
            except Exception:
                counter.errored += 1
                log(f'Preview failed for {file.name} v{file.versionNumber}\n{traceback.format_exc()}')

        if ctx.save_sketches and file.fileExtension != 'f2d':
            doc.open()
            counter += visit_sketches(ctx.extend(sanitize_filename(doc.rootComponent.name)), doc, doc.rootComponent)

        if ctx.save_mesh_bodies and file.fileExtension != 'f2d':
            doc.open()
            counter += visit_mesh_bodies(ctx.extend(sanitize_filename(doc.rootComponent.name)), doc, doc.rootComponent)

        if file.fileExtension == 'f2d' and Format.PDF in ctx.formats:
            try:
                counter += export_drawing(ctx, Format.PDF, doc)
            except Exception:
                counter.errored += 1
                log(traceback.format_exc())

        elif file.fileExtension == 'f3d':
            formats = [f for f in ctx.formats if f != Format.PDF]
            non_f3d_formats = [f for f in formats if f != Format.F3D]

            def do_export(format, suffix=''):
                nonlocal counter
                try:
                    counter += export_file(ctx, format, doc, suffix)
                except Exception:
                    counter.errored += 1
                    log(traceback.format_exc())

            if ctx.unhide_all == UnhideAll.BOTH and non_f3d_formats:
                # unhiding is a one-way mutation of the open document, so all as-is exports
                # (and f3d, which includes hidden bodies and whose thumbnail is taken while
                # still hidden) must happen before the unhide, then the unhidden variants after
                for format in formats:
                    if format == Format.F3D:
                        do_export(format)
                for format in non_f3d_formats:
                    do_export(format)
                doc.open()
                # only pay for the unhidden variants when there is actually something hidden
                if has_hidden_bodies(doc.rootComponent):
                    doc.unhide_all()
                    for format in non_f3d_formats:
                        do_export(format, UNHIDDEN_EXPORT_SUFFIX)
                else:
                    log(f'{file.name} v{file.versionNumber} has no hidden bodies, skipping the unhidden export')
            else:
                for format in formats:
                    do_export(format)

    return counter

def file_versions(file: adsk.core.DataFile, num_versions):
    # file.versions (should) start with the current/latest version
    # we discovered that file.versions is actually sorted by the string of the versionNumber
    # so for something with 11 versions, we get [9, 8, 7, 6, 5, 4, 3, 2, 11, 10, 1]
    # but versionNumber does appear to always be an int so far, not sure where that error creeps in
    # so we just have to resort by int
    # it's possible this is not ideal for very large version counts if the swig layer is actually lazy
    # and so we force the iterator, but not sure, and idk how to avoid it and still get the versions in the
    # right order.
    if num_versions == 0:
        # only the latest version is wanted and that is `file` itself, so skip fetching the version list,
        # which is a request to the cloud for every file even when everything is already exported
        yield file
        return

    versions = sorted(file.versions, key=lambda x: x.versionNumber, reverse=True)

    if versions[0].versionNumber != file.versionNumber:
        raise Exception(f'Expected versions[0] to be current file version, but got {versions[0].versionNumber}')

    if num_versions == -1:
        versions = versions[1:]
    else:
        versions = versions[1:num_versions+1]

    yield file
    prev = file.versionNumber
    for v in versions:
        if prev - v.versionNumber != 1:
            raise Exception(f'Versions not contiguous! prev={prev} cur={v.versionNumber}')
        yield v
        prev = v.versionNumber

def visit_folder(ctx: Ctx, folder, recurse=True) -> Counter:
    log(f'Visiting folder {folder.name}')

    new_ctx = ctx.extend(sanitize_filename(folder.name))

    counter = Counter()

    for file in folder.dataFiles:
        try:
            for file_version in file_versions(file, ctx.num_versions):
                counter += visit_file(new_ctx, file_version)
        except Exception:
            log(f'Got exception visiting file\n{traceback.format_exc()}')
            counter.errored += 1

    if recurse:
        for sub_folder in folder.dataFolders:
            counter += visit_folder(new_ctx, sub_folder)

    return counter

def main(ctx: Ctx) -> Counter:
    init_directory(ctx.folder)
    init_logging(ctx.folder)

    log(ctx.dumps())

    counter = Counter()

    if ctx.use_active_folder:
        root_folder = ctx.app.data.activeFolder
        new_ctx = ctx.extend(tree_gen(root_folder))
        counter += visit_folder(new_ctx, ctx.app.data.activeFolder)
    else:
        for project_id, folder_ids in ctx.projects_folders.items():
            project = ctx.app.data.dataProjects.itemById(project_id)

            if folder_ids == []:  # empty filter visit everything
                counter += visit_folder(ctx, project.rootFolder)

            # if the root folder is the only thing selected, we take that to mean no recurse
            elif folder_ids == [project.rootFolder.id]:
                counter += visit_folder(ctx, project.rootFolder, recurse=False)

            else:
                folders = project.rootFolder.dataFolders
                # hmm this doesn't work, the itemsById doesn't return the folder
                # for folder_id in folder_ids:
                #     counter += visit_folder(ctx, folders.itemById(folder_id))
                for folder in filter(lambda x: x.id in folder_ids, folders):
                    counter += visit_folder(ctx, folder)

    return counter

def message_box_traceback():
    adsk.core.Application.get().userInterface.messageBox(traceback.format_exc())

class I(StrEnum):
    """UI input ids"""
    directory = 'directory'
    file_types = 'file_types'
    use_active_folder = 'use_active_folder'
    show_folders = 'show_folders'
    projects = 'projects'
    unhide_all = 'unhide_all'
    version_count = 'version_count'
    all_versions = 'all_versions'
    save_sketches = 'save_sketches'
    save_mesh_bodies = 'save_mesh_bodies'
    save_preview = 'save_preview'
    version_separator_is_space = 'version_separator_is_space'
    export_non_design_files = 'export_non_design_files'
    subfolder_per_model = 'subfolder_per_model'

def populate_data_projects_list(dropdown, show_folders=False, selected=None):
    app = adsk.core.Application.get()
    dropdown.listItems.clear()

    if selected is None:
        selected = []

    if show_folders:
        for project in app.data.dataProjects:
            for folder in itertools.chain([project.rootFolder], project.rootFolder.dataFolders):
                name = f'{project.name}/{folder.name}'
                project_folders_d[name] = (project.id, folder.id)
                dropdown.listItems.add(name, name in selected)
    else:
        for project in app.data.dataProjects:
            project_folders_d[project.name] = (project.id, None)
            dropdown.listItems.add(project.name, project.name in selected)

class ExporterCommandInputChangedHandler(adsk.core.InputChangedEventHandler):
    def notify(self, args):
         try:
            inputs = args.inputs
            if args.input.id == I.all_versions:
                inputs.itemById(I.version_count).isEnabled = not args.input.value
            elif args.input.id == I.use_active_folder:
                inputs.itemById(I.projects).isEnabled = not args.input.value
                inputs.itemById(I.show_folders).isEnabled = not args.input.value
            elif args.input.id == I.show_folders:
                populate_data_projects_list(inputs.itemById(I.projects), args.input.value)

         except:
            message_box_traceback()

class ExporterCommandCreatedEventHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd = args.command

            # http://help.autodesk.com/view/fusion360/ENU/?guid=GUID-C1BF7FBF-6D35-4490-984B-11EB26232EAD
            cmd.isExecutedWhenPreEmpted = False

            onExecute = ExporterCommandExecuteHandler()
            onDestroy = ExporterCommandDestroyHandler()
            onInputChanged = ExporterCommandInputChangedHandler()
            cmd.execute.add(onExecute)
            cmd.destroy.add(onDestroy)
            cmd.inputChanged.add(onInputChanged)
            handlers.extend([onExecute, onDestroy, onInputChanged])

            inputs = cmd.commandInputs
            last_settings = load_last_settings()

            export_folder = last_settings.get(I.directory, str(Path.home() / 'Desktop/Fusion360Export'))
            inputs.addStringValueInput(I.directory, 'Directory', export_folder)

            drop = inputs.addDropDownCommandInput(I.file_types, 'Export Types', adsk.core.DropDownStyles.CheckBoxDropDownStyle)
            selected_formats = last_settings.get(I.file_types, DEFAULT_SELECTED_FORMATS)
            for format in Format:
                drop.listItems.add(format.value, format.value in selected_formats)

            use_active_folder = last_settings.get(I.use_active_folder, False)
            inputs.addBoolValueInput(I.use_active_folder, 'Download Open Folder', True, '', use_active_folder)

            #T addBoolValueInput(id, name, checkbox?, icon, default)
            show_folders = last_settings.get(I.show_folders, False)
            inputs.addBoolValueInput(I.show_folders, 'Show Project Folders', True, '', show_folders)
            inputs.itemById(I.show_folders).isEnabled = not use_active_folder

            drop = inputs.addDropDownCommandInput(I.projects, 'Export Projects', adsk.core.DropDownStyles.CheckBoxDropDownStyle)
            projects = last_settings.get(I.projects)
            populate_data_projects_list(drop, show_folders=show_folders, selected=projects)
            inputs.itemById(I.projects).isEnabled = not use_active_folder

            unhide_all = last_settings.get(I.unhide_all, UnhideAll.YES.value)
            # settings saved before this was a dropdown stored a bool
            if isinstance(unhide_all, bool):
                unhide_all = UnhideAll.YES.value if unhide_all else UnhideAll.NO.value
            drop = inputs.addDropDownCommandInput(I.unhide_all, 'Unhide All Bodies', adsk.core.DropDownStyles.TextListDropDownStyle)
            for mode, label in UNHIDE_ALL_CHOICES:
                drop.listItems.add(label, mode.value == unhide_all)

            versions_group = inputs.addGroupCommandInput('group_versions', 'Versions')
            #T addIntegerSpinnerCommand(id, name, min, max, spinStep, initialValue)
            version_count = last_settings.get(I.version_count, 0)
            versions_group.children.addIntegerSpinnerCommandInput(I.version_count, 'Number of Previous Versions', 0, 2**16-1, 1, version_count)

            all_versions = last_settings.get(I.all_versions, False)
            versions_group.children.addBoolValueInput(I.all_versions, 'Save ALL Versions', True, '', all_versions)
            inputs.itemById(I.version_count).isEnabled = not all_versions

            save_sketches = last_settings.get(I.save_sketches, False)
            inputs.addBoolValueInput(I.save_sketches, 'Save Sketches as DXF', True, '', save_sketches)

            save_mesh_bodies = last_settings.get(I.save_mesh_bodies, False)
            inputs.addBoolValueInput(I.save_mesh_bodies, 'Save Mesh Bodies as STL', True, '', save_mesh_bodies)

            save_preview = last_settings.get(I.save_preview, False)
            inputs.addBoolValueInput(I.save_preview, 'Save Preview as PNG (1024 x 1024)', True, '', save_preview)

            version_separator_is_space = last_settings.get(I.version_separator_is_space, VERSION_SEPARATOR == ' ')
            inputs.addBoolValueInput(I.version_separator_is_space, 'Version Separator is Space', True, '', version_separator_is_space)

            export_non_design_files = last_settings.get(I.export_non_design_files, False)
            inputs.addBoolValueInput(I.export_non_design_files, 'Export Non-Design Files', True, '', export_non_design_files)

            subfolder_per_model = last_settings.get(I.subfolder_per_model, False)
            inputs.addBoolValueInput(I.subfolder_per_model, 'Subfolder Per Model', True, '', subfolder_per_model)
        except:
            message_box_traceback()

class ExporterCommandDestroyHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            adsk.terminate()
        except:
            message_box_traceback()

# Dont use yield and don't copy list items, swig wants to delete things
def selected(inputs):
    return [it.name for it in inputs if it.isSelected]

def make_projects_folders(inputs):
    ret = defaultdict(set)
    for it in inputs.itemById(I.projects).listItems:
        if it.isSelected:
            project_id, folder_id = project_folders_d[it.name]
            if folder_id is None:  # whole project was selected
                ret[project_id] = []
            else:
                ret[project_id].add(folder_id)
    return ret

def run_main(ctx):
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        counter = main(ctx)
        summary = '\n'.join((
            f'Saved {counter.saved} files',
            f'Skipped {counter.skipped} files',
            f'Encountered {counter.errored} errors',
            f'Log file is at {log_file}'
        ))
        log(summary)
        ui.messageBox(summary)

    except:
        tb = traceback.format_exc()
        adsk.core.Application.get().userInterface.messageBox(f'Log file is at {log_file}\n{tb}')
        if log_fh is not None:
            log(f'Got top level exception\n{tb}')
    finally:
        if log_fh is not None:
            log_fh.close()

def input_value(inputs, name):
    return inputs.itemById(name).value

def input_selected(inputs, name):
    return selected(inputs.itemById(name).listItems)

class ExporterCommandExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            inputs = args.command.commandInputs
            iv = partial(input_value, inputs)
            isel = partial(input_selected, inputs)

            # DropDownCommandInput has no .value, read the selected list item like the other dropdowns
            selected_unhide_all = isel(I.unhide_all)
            unhide_all_value = UNHIDE_ALL_LABEL_TO_VALUE[selected_unhide_all[0]] if selected_unhide_all else UnhideAll.YES.value

            save_last_settings({
                I.directory: iv(I.directory),
                I.file_types: isel(I.file_types),
                I.use_active_folder : iv(I.use_active_folder),
                I.show_folders: iv(I.show_folders),
                I.projects: isel(I.projects),
                I.unhide_all: unhide_all_value,
                I.save_sketches: iv(I.save_sketches),
                I.save_mesh_bodies: iv(I.save_mesh_bodies),
                I.save_preview: iv(I.save_preview),
                I.version_count: iv(I.version_count),
                I.all_versions: iv(I.all_versions),
                I.version_separator_is_space: iv(I.version_separator_is_space),
                I.export_non_design_files: iv(I.export_non_design_files),
                I.subfolder_per_model: iv(I.subfolder_per_model),
            })

            # kinda hacky
            if iv(I.version_separator_is_space):
                global VERSION_SEPARATOR
                VERSION_SEPARATOR = ' '

            ctx = Ctx(
                app = adsk.core.Application.get(),
                folder = Path(iv(I.directory)),
                formats = [FormatFromName[x] for x in isel(I.file_types)],
                use_active_folder = iv(I.use_active_folder),
                projects_folders = make_projects_folders(inputs),
                unhide_all = UnhideAllFromName[unhide_all_value],
                save_sketches = iv(I.save_sketches),
                save_mesh_bodies = iv(I.save_mesh_bodies),
                save_preview = iv(I.save_preview),
                num_versions = -1 if iv(I.all_versions) else iv(I.version_count),
                export_non_design_files = iv(I.export_non_design_files),
                subfolder_per_model = iv(I.subfolder_per_model),
            )
            run_main(ctx)
        except:
            message_box_traceback()

def run(context):
    ui = None
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        cmd_defs = ui.commandDefinitions

        CMD_DEF_ID = 'aconz2_Exporter'
        cmd_def = cmd_defs.itemById(CMD_DEF_ID)
        # This isn't how all the other demo scripts manage the lifecycle, but if we don't delete the old
        # command then we get double inputs when we run a second time
        if cmd_def:
            cmd_def.deleteMe()

        cmd_def = cmd_defs.addButtonDefinition(
            CMD_DEF_ID,
            'Export all the things',
            'Tooltip',
        )

        cmd_created = ExporterCommandCreatedEventHandler()
        cmd_def.commandCreated.add(cmd_created)
        handlers.append(cmd_created)

        cmd_def.execute()

        adsk.autoTerminate(False)
    except:
        if ui:
            ui.messageBox('Failed:\n{}'.format(traceback.format_exc()))
