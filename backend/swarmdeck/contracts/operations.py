"""Имена вызываемых интерфейсов H-API v1. Единственный список операций для контрактов и прав."""

from __future__ import annotations

from enum import StrEnum


class Operation(StrEnum):
    task_create = "task.create"
    task_read = "task.read"
    task_steer = "task.steer"
    task_pause = "task.pause"
    task_resume = "task.resume"
    task_replay = "task.replay"
    task_cancel = "task.cancel"
    events_subscribe = "events.subscribe"
    node_profile = "node.profile"
    worker_check = "worker.check"
    worker_clean = "worker.clean"


MUTATIONS = frozenset(
    {
        Operation.task_create,
        Operation.task_steer,
        Operation.task_pause,
        Operation.task_resume,
        Operation.task_replay,
        Operation.task_cancel,
        Operation.worker_check,
        Operation.worker_clean,
    }
)

__all__ = ["MUTATIONS", "Operation"]
