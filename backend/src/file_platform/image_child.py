"""Private image decoder entrypoint. No application imports or network operations."""
import os
import sys
import warnings


def main():
    source, target, kind, maximum = sys.argv[1:]
    maximum = int(maximum)
    if os.name == 'posix':
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (45, 50))
        resource.setrlimit(resource.RLIMIT_AS, (768*1024*1024, 768*1024*1024))
        resource.setrlimit(resource.RLIMIT_FSIZE, (12*1024*1024, 12*1024*1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 20_000_000
    warnings.simplefilter('error', Image.DecompressionBombWarning)
    with Image.open(source, formats=['JPEG','PNG','WEBP']) as original:
        if original.width*original.height > 20_000_000 or getattr(original, 'n_frames', 1) != 1:
            return 2
        original.load()
        image = ImageOps.exif_transpose(original)
        image.thumbnail((512,512) if kind == 'THUMBNAIL' else (1920,1920), Image.Resampling.LANCZOS)
        rgba = image.convert('RGBA')
        # New pixels rather than copying info: no EXIF, ICC, comments, or GPS.
        result = Image.new('RGB', image.size, 'white')
        result.paste(rgba, mask=rgba.getchannel('A'))
        result.save(target, format='JPEG', quality=80 if kind == 'COMPRESS' else 85, optimize=True)
    return 0 if 0 < os.path.getsize(target) <= maximum else 3


if __name__ == '__main__':
    try: status = main()
    except Exception: status = 2
    raise SystemExit(status)
