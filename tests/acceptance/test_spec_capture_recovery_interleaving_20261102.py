"""FSID recovery must retire the temporary device-number ownership proof."""
import os
from pathlib import Path

from test_spec_capture_volume_boundaries_20261102 import (
    BODY, local, fsid_boundary, populate, owners, retire, capture_body,
)


def test_recovered_live_owner_survives_later_device_renumbering(local, monkeypatch):
    mode = fsid_boundary(local, monkeypatch, "zero")
    producer = populate(local)
    assert owners(local) is None
    mode[0] = "normal"
    local.coordinator.tick()
    assert local.coordinator.error is None and owners(local)["version"] == 2
    assert producer.retention_cleanup_enabled is True

    actual_stat = os.stat

    def observe(path, *args, **kwargs):
        value = actual_stat(path, *args, **kwargs)
        if isinstance(path, int) or not Path(os.path.abspath(path)).is_relative_to(local.host.root):
            return value
        fields = list(value)
        fields[2] += 4096
        regular = {"st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid",
                   "st_size", "st_atime", "st_mtime", "st_ctime"}
        extra = {key: getattr(value, key) for key in dir(value)
                 if key.startswith("st_") and key not in regular}
        return os.stat_result(fields, extra)

    monkeypatch.setattr(os, "stat", observe)
    local.coordinator.tick()
    assert local.coordinator.error is None, "recovered owner still depends on old device number"
    assert local.coordinator.retained_cleanup_error is None
    assert local.coordinator.producers[local.grant.grant_id] is producer
    retire(local)
    local.coordinator.tick()
    assert local.coordinator.retained_cleanup_error is None
    assert BODY not in capture_body(local)
