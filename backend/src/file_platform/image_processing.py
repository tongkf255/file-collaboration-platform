"""Decode only in a bounded child process, with no inherited credential environment."""
import os
from pathlib import Path
import subprocess
import sys


class ImageProcessingError(Exception):
    def __init__(self, code='invalid_image'):
        self.code = code
        super().__init__(code)


def process_image(source, target, kind, max_bytes, *, timeout=60):
    if kind not in ('THUMBNAIL', 'COMPRESS') or not 0 < max_bytes <= 10 * 1024 * 1024:
        raise ImageProcessingError()
    source, target = Path(source).resolve(), Path(target).resolve()
    if source.stat().st_size > 20 * 1024 * 1024:
        raise ImageProcessingError()
    environment = {key:os.environ[key] for key in ('SYSTEMROOT','WINDIR','PATH','LANG') if key in os.environ}
    try:
        result = subprocess.run([sys.executable, '-I', str(Path(__file__).with_name('image_child.py')),
            str(source), str(target), kind, str(max_bytes)], env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except subprocess.TimeoutExpired:
        target.unlink(missing_ok=True)
        raise ImageProcessingError('processing_failed') from None
    if result.returncode:
        target.unlink(missing_ok=True)
        raise ImageProcessingError('output_too_large' if result.returncode == 3 else 'invalid_image')
    if not target.is_file() or not 0 < target.stat().st_size <= max_bytes:
        target.unlink(missing_ok=True)
        raise ImageProcessingError('output_too_large')
