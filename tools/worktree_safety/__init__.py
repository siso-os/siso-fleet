"""Is a worktree safe to delete, and delete it without losing half of it. Used by `swarm gc`."""
from .hidden_work import hidden_work
from .in_use import Unreadable, open_threads, threads_using
from .remove import RemoveError, remove_worktree

__all__ = ["hidden_work", "open_threads", "threads_using", "Unreadable", "remove_worktree", "RemoveError"]
