"""Read-only access to archived facts. No capture, index maintenance or retention."""
from pathlib import Path

from snapshot import comparison
from snapshot.store import DEFAULT_STORE

from . import manager, store, trials


class MemoryReader:
    def __init__(self, root=DEFAULT_STORE):
        self._root = Path(root)

    def list_snapshots(self, **filters):
        return store.list_snapshots(self._root, **filters)

    def trials(self, *, experiment, workloads, objective):
        return trials.read_trials(self._root, experiment=experiment,
                                  workloads=workloads, objective=objective)

    def get_snapshot(self, snapshot_id):
        return store.get_snapshot(self._root, snapshot_id)

    def get_frame(self, snapshot_id, parameter_ids, *, experiment, host_id, scope, instance_id, boot_id=None):
        """Fetch selected fields at one snapshot using the coverage rules of iter_frames."""
        return store.get_frame(self._root, snapshot_id, parameter_ids, experiment=experiment,
                               host_id=host_id, scope=scope, instance_id=instance_id, boot_id=boot_id)

    def versions(self, experiment, host_id, *, at=None):
        return manager.versions(self._root, experiment, host_id, at=at)

    def history(self, parameter_ids, **filters):
        return store.history(self._root, parameter_ids, **filters)

    def context_at(self, parameter_ids, *, experiment, host_id, scope, instance_id, at, anchor_id=None, boot_id=None):
        return manager.context_at(self._root, parameter_ids, experiment=experiment, host_id=host_id,
                                  scope=scope, instance_id=instance_id, at=at, anchor_id=anchor_id, boot_id=boot_id)

    def contexts_for_frames(self, frames):
        return manager.contexts_for_frames(self._root, frames)

    def changes(self, before, after, parameter_id):
        return manager.changes(self._root, before, after, parameter_id)

    def iter_frames(self, parameter_ids, *, experiment, host_id, scope, instance_id,
                    boot_id=None, since=None, until=None, batch_size=64):
        """Per-round evidence, with no last-value carry-forward. Bounds use completion time."""
        return store.iter_frames(self._root, parameter_ids, experiment=experiment, host_id=host_id,
                                 scope=scope, instance_id=instance_id, boot_id=boot_id,
                                 since=since, until=until, batch_size=batch_size)

    # In-memory equivalent of changes() for observations the caller already holds.
    compare_observations = staticmethod(comparison.observation_result)
