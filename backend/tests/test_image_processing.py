import importlib.util
import io
from pathlib import Path
import pytest


def processor():
    assert importlib.util.find_spec('file_platform.image_processing') is not None, 'isolated image processor not implemented'
    from file_platform.image_processing import process_image
    return process_image


def test_thumbnail_preserves_aspect_strips_metadata_and_flattens_alpha(tmp_path):
    process = processor()
    from PIL import Image
    source, target = tmp_path/'source', tmp_path/'result.jpg'
    img = Image.new('RGBA', (1024, 256), (0, 0, 0, 0))
    img.save(source, format='PNG')
    process(source, target, 'THUMBNAIL', 2 * 1024 * 1024)
    with Image.open(target) as result:
        assert result.format == 'JPEG' and result.size == (512, 128)
        assert result.mode == 'RGB' and result.getpixel((0,0)) == (255,255,255)
        assert not result.getexif()


@pytest.mark.parametrize('format', ['PNG', 'JPEG', 'WEBP'])
def test_compression_decodes_supported_images_without_enlarging(tmp_path, format):
    process = processor()
    from PIL import Image
    source, target = tmp_path/'source', tmp_path/'result.jpg'
    Image.new('RGB', (80, 40), 'blue').save(source, format=format)
    process(source, target, 'COMPRESS', 10 * 1024 * 1024)
    with Image.open(target) as result: assert result.size == (80,40)


def test_corrupt_input_and_unapproved_formats_rejected(tmp_path):
    process = processor()
    from file_platform.image_processing import ImageProcessingError
    from PIL import Image
    source, target = tmp_path/'source', tmp_path/'result.jpg'
    for data in (b'not an image', b'<svg></svg>'):
        source.write_bytes(data)
        with pytest.raises(ImageProcessingError):process(source, target, 'THUMBNAIL', 100000)
    Image.new('RGB',(10,10)).save(source,format='BMP')
    with pytest.raises(ImageProcessingError):process(source,target,'THUMBNAIL',100000)


def test_animated_image_and_oversize_output_rejected(tmp_path):
    process = processor()
    from file_platform.image_processing import ImageProcessingError
    from PIL import Image
    source, target = tmp_path/'source', tmp_path/'result.jpg'
    img = Image.new('RGB',(10,10),'red')
    img.save(source,format='PNG',save_all=True,append_images=[Image.new('RGB',(10,10),'blue')])
    with pytest.raises(ImageProcessingError):process(source,target,'THUMBNAIL',100000)
    img.save(source,format='PNG')
    with pytest.raises(ImageProcessingError) as caught:process(source,target,'THUMBNAIL',10)
    assert caught.value.code == 'output_too_large'


def test_subprocess_failure_and_timeout_are_bounded(tmp_path):
    process = processor()
    from file_platform.image_processing import ImageProcessingError
    source, target = tmp_path/'source', tmp_path/'result.jpg'
    source.write_bytes(b'bad')
    with pytest.raises(ImageProcessingError):process(source,target,'COMPRESS',100000,timeout=0.001)
