"""Broker DAG Scheduler, Lease Watchdog, Topology-as-Access Enforcer, and Circuit Breaker.

The behaviour lives in `ma_broker.scheduling`, one mixin per concern; this module composes them and keeps
the public import path (`from ma_broker.scheduler import BrokerScheduler, ...`).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

from ma_broker.notifier import WebhookNotifier
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.events import JsonlEventLedger

from ma_broker.scheduling.events import EventsMixin
from ma_broker.scheduling.brains import BrainsMixin
from ma_broker.scheduling.brain_turns import BrainTurnsMixin
from ma_broker.scheduling.turn_stop import TurnStopMixin
from ma_broker.scheduling.message_files import MessageFilesMixin
from ma_broker.scheduling.brain_stall import BrainStallMixin, brain_stall_sec_from_env
from ma_broker.scheduling.projects import ProjectsMixin
from ma_broker.scheduling.pull_requests import PullRequestsMixin
from ma_broker.scheduling.source_items import SourceItemsMixin
from ma_broker.scheduling.deliveries import DeliveriesMixin
from ma_broker.scheduling.upstream import UpstreamMixin
from ma_broker.scheduling.baseline_sync import BaselineSyncMixin
from ma_broker.scheduling.runs import RunsMixin
from ma_broker.scheduling.dispatch import DispatchMixin
from ma_broker.scheduling.quota_routing import QuotaRoutingMixin
from ma_broker.scheduling.balance import BalanceMixin
from ma_broker.scheduling.review import ReviewMixin
from ma_broker.scheduling.recovery import RecoveryMixin
from ma_broker.scheduling.nodes import NodesMixin
from ma_broker.scheduling.node_imports import NodeImportsMixin
from ma_broker.scheduling.lifecycle import LifecycleMixin
from ma_broker.scheduling.project_deletion import ProjectDeletionMixin
from ma_broker.scheduling.merge_checks import MergeChecksMixin
from ma_broker.scheduling.run_checks import RunChecksMixin
from ma_broker.scheduling.branch_cleanup import BranchCleanupMixin
from ma_broker.scheduling.explore import ExplorationMixin
from ma_broker.scheduling.conversations import ConversationsMixin
from ma_broker.scheduling.inbox import InboxMixin
from ma_broker.scheduling.operator_notify import OperatorNotifyMixin
from ma_broker.scheduling.timer_rules import TimerRulesMixin
from ma_broker.scheduling.winding_down import WindingDownMixin
from ma_broker.scheduling.env_calls import EnvCallsMixin
from ma_broker.scheduling.env_locks import EnvLocksMixin
from ma_broker.scheduling.memory import MemoryMixin
from ma_broker.scheduling.phones import PhonesMixin
from ma_broker.scheduling.search import SearchMixin
from ma_broker.scheduling.skills import SkillsMixin
from ma_broker.scheduling.tailnet import TailnetMixin
from ma_broker.scheduling.task_notes import TaskNotesMixin
from ma_broker.scheduling.task_permission import TaskPermissionMixin
from ma_broker.scheduling.task_undo import TaskUndoMixin
from ma_broker.scheduling.common import (  # noqa: F401  (re-exported)
    PolicyViolationError,
    ACTIONABLE_EVENT_TYPES,
    StateConflictError,
    _report_digest,
    _verification_gate_failures,
)


class BrokerScheduler(
    EventsMixin, BrainsMixin, BrainTurnsMixin, TurnStopMixin, MessageFilesMixin, BrainStallMixin, ProjectsMixin, RunsMixin, DispatchMixin, ReviewMixin, RecoveryMixin, NodesMixin, NodeImportsMixin,
    LifecycleMixin, MergeChecksMixin, RunChecksMixin, PullRequestsMixin, BranchCleanupMixin, ExplorationMixin, ConversationsMixin, InboxMixin, QuotaRoutingMixin,
    ProjectDeletionMixin, UpstreamMixin, BaselineSyncMixin, TimerRulesMixin, EnvLocksMixin, EnvCallsMixin,
    OperatorNotifyMixin, MemoryMixin, TaskNotesMixin, SourceItemsMixin, DeliveriesMixin,
    TaskPermissionMixin, WindingDownMixin, BalanceMixin, TailnetMixin, PhonesMixin, TaskUndoMixin, SearchMixin, SkillsMixin,
):
    """Core state machine coordinating Runs, DAG Tasks, Worker Leases, Git Merges, and Circuit Breakers."""

    def __init__(
        self,
        storage: BrokerStorage,
        config: BrokerConfig,
        ledger: JsonlEventLedger | None = None,
        notifier: WebhookNotifier | None = None,
    ) -> None:
        self.storage = storage
        self.config = config
        self.brain_stall_sec = brain_stall_sec_from_env()  # B65: MA_BRAIN_STALL_SEC overrides the 600 s default
        self.ledger = ledger or JsonlEventLedger(config.logs_dir)
        self.notifier = notifier or WebhookNotifier()
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._pages: set[asyncio.Queue[dict[str, Any]]] = set()  # of the above, those that a Studio page listens on
        self.brain_awaiting: Counter[str] = Counter()
        self._worker_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._reports_read: dict[str, dict[str, Any]] = {}  # attempt to what the run overview shows of its report
        self._pending_merge_signals: list[tuple[str, str]] = []
        self._busy_deliveries: dict[str, str] = {}  # delivery to project: a step of it runs in this process
        self._delivery_work: dict[tuple[str, str], tuple[Any, dict[str, Any]]] = {}
        self._start_node_states()
        self._start_env_calls()
