"""Stand-in Daydream builds, for tests of what the suite does with a build it did not make."""
import hashlib
import zipfile

from benchmarks.daydream.build import ATIF_PACKAGE, WHEEL_KEYS


def stand_in_wheels(folder, version, summary='', core_package='daydream-review'):
    """Stand-in core and ``daydream-atif`` wheels in ``folder``, as the build identity keys name them."""
    identity = {}
    for package, (name, digest) in zip((core_package, ATIF_PACKAGE), WHEEL_KEYS, strict=True):
        stem = package.replace('-', '_')
        wheel = folder / f'{stem}-{version}-py3-none-any.whl'
        with zipfile.ZipFile(wheel, 'w') as archive:
            archive.writestr(f'{stem}-{version}.dist-info/METADATA', f'Name: {package}\nVersion: {version}\n{summary}')
        identity.update({name: wheel.name, digest: hashlib.sha256(wheel.read_bytes()).hexdigest()})
    return identity
