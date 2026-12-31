"""The draft worker: makes the drafts that support agents asked for (Phase 5), and asks
managers for refunds in their name if that is switched on (Phase 6).

Run as `python -m app.cli draft-worker`, apart from the other workers, because one
draft can take minutes. Several may run at once.
"""

import logging
import tempfile
import threading
from datetime import timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.agents.fake_answers import FAKE_ANSWERS
from app.core.config import AgentActions, Settings
from app.db import build_session_factory
from app.repositories import drafts as draft_repository
from app.services import draft_decisions
from app.services.approval_policy import ApprovalRules
from app.services.chat_models import ChatModel, build_chat_model
from app.services.draft_limits import DraftLimits
from app.tools.runner import ToolRunner
from app.worker import Job, JobLoop, stop_on_signals
from app.workflows.drafting import DraftWorkflow
from app.workflows.refunding import RefundAttempt

logger = logging.getLogger(__name__)

HEARTBEAT = Path(tempfile.gettempdir()) / "serviqra-draft-worker-heartbeat"


def refund_rules(settings: Settings) -> ApprovalRules | None:
    """None while the AI may not ask for refunds."""
    is_on = settings.agent_actions is AgentActions.ON
    return ApprovalRules.of(settings) if is_on else None


class DraftWorker(JobLoop):
    name = "draft worker"
    id_name = "run_id"

    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        chat: ChatModel | None,
        *,
        poll_seconds: float,
        stop: threading.Event,
        tools: ToolRunner | None = None,
        heartbeat: Path = HEARTBEAT,
    ) -> None:
        sessions = build_session_factory(engine)
        super().__init__(sessions, poll_seconds=poll_seconds, stop=stop, heartbeat=heartbeat)
        self._workflow = DraftWorkflow(
            engine,
            sessions,
            tools or ToolRunner.of(settings, sessions, for_customers=True),
            chat,
            DraftLimits.of(settings),
            checkpoint_key=settings.checkpoint_key,
            on_progress=self._beat,
            refunds=partial(
                RefundAttempt,
                rules=refund_rules(settings),
                memory_period=timedelta(days=settings.memory_keep_days),
            ),
        )
        self._jobs = (
            Job("draft", draft_repository.due, self._draft),
            # One that is paused holds nothing, and goes on once its request has ended.
            Job("resume", draft_repository.decided_meanwhile, self._draft),
            Job("clean_up", draft_repository.finished_with_checkpoints, self._clean_up),
            Job("expire", draft_decisions.to_expire, draft_decisions.expire),
            Job("forget", draft_decisions.to_forget, draft_decisions.forget),
        )

    def _draft(self, _session: Session, run_id: UUID) -> None:
        self._workflow.run(run_id)

    def _clean_up(self, session: Session, run_id: UUID) -> None:
        draft_repository.delete_checkpoints(session, run_id)
        session.commit()


def run(settings: Settings, engine: Engine) -> None:
    stop = stop_on_signals()
    HEARTBEAT.unlink(missing_ok=True)  # from before a restart
    chat = build_chat_model(settings, FAKE_ANSWERS)
    if chat is None:
        logger.info("drafts are off: every request that is still waiting ends as failed")
    DraftWorker(engine, settings, chat, poll_seconds=settings.worker_poll_seconds, stop=stop).run()
    engine.dispose()
