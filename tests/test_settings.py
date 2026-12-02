import os
import stat

from edastack.settings import Settings


def test_settings_hardens_permissive_data_dir_created_with_umask(tmp_path):
    previous = os.umask(0o002)
    try:
        data_dir = tmp_path / "runtime"
        data_dir.mkdir(mode=0o777)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o775

    Settings(root=tmp_path, data_dir=data_dir, api_token="fixture")

    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
