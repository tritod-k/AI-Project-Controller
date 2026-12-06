"""Independent semantic review behind the existing synchronous Reviewer contract."""

import asyncio
import inspect
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from threading import Thread

from aipc.domain.models import ReviewResult
from aipc.review.context import checked_context, context_fingerprint
from aipc.review.errors import ReviewContextError
from aipc.review.llm.errors import (
    LLMAuditError,
    LLMConfigurationError,
    LLMProposalError,
    LLMReviewError,
)
from aipc.review.llm.models import LLMReviewerConfig, LLMReviewRawResult
from aipc.review.llm.normalize import infrastructure_result, metadata, normalize
from aipc.review.llm.request import build_request
from aipc.review.llm.store import ReviewStore
from aipc.review.llm.transport import LLMReviewerTransport
from aipc.review.reviewer import DeterministicReviewer, blockers

_CODES = {
    "auth",
    "rate_limit",
    "timeout",
    "cleanup_unconfirmed",
    "service",
    "connection",
    "sdk_missing",
    "response_identity",
    "refused",
    "truncated",
    "failed",
    "malformed_proposal",
    "ambiguous_intent",
    "audit_locked",
    "audit_lock_changed",
    "audit_corrupt",
    "audit_order",
    "raw_exists_inspect_required",
    "stale_context",
}

# The synchronous owner requests spawn cancellation and can retain its loop
# while a late process handle is still outstanding.
review_owns_process_cleanup = ContextVar("review_owns_process_cleanup", default=False)


class IndependentLLMReviewer:
    def __init__(self, config, transport, *, audit_root, invocation_counts=None):
        self.config = LLMReviewerConfig.model_validate(config)
        if not isinstance(transport, LLMReviewerTransport) or not inspect.iscoroutinefunction(
            transport.review
        ):
            raise LLMConfigurationError("a dedicated async reviewer transport is required")
        self.transport = transport
        self.store = ReviewStore(audit_root)
        self.invocation_counts = invocation_counts

    def _count(self, event: str) -> None:
        if self.invocation_counts is not None:
            self.invocation_counts[event] = self.invocation_counts.get(event, 0) + 1

    def review(self, context) -> ReviewResult:
        # Return the persisted disposition without making an unresolved process
        # cleanup part of the synchronous event-loop shutdown deadline.
        result: Future[ReviewResult] = Future()

        async def run_owned_review() -> None:
            try:
                result.set_result(await self.review_async(context))
            except BaseException as exc:
                result.set_exception(exc)
            pending = asyncio.all_tasks() - {asyncio.current_task()}
            if pending:
                await asyncio.wait(pending)

        Thread(
            target=copy_context().run,
            args=(lambda: asyncio.run(run_owned_review()),),
            name="aipc-independent-review",
            daemon=True,
        ).start()
        return result.result()

    async def review_async(self, context) -> ReviewResult:
        self._count("logical_review_requests")
        caller_context = context
        context, _ = checked_context(context)
        request = build_request(context, self.config)
        self.store.validate_root(context)
        try:
            with self.store.lease(request, context):
                record = self.store.plan(request)
                if record.stage == "COMPLETED":
                    self._current(caller_context, request)
                    return ReviewResult.model_validate(record.review)
                if record.stage == "CALL_INTENT":
                    raise LLMAuditError("ambiguous_intent")
                if blockers(context):
                    result = DeterministicReviewer().review(context)
                    result = ReviewResult.model_validate(
                        result.model_copy(
                            update=dict(
                                review_id="llm-" + request.request_id, metadata=metadata(request)
                            )
                        )
                    )
                    self.store.complete(request, result)
                    return result
                while True:
                    record = self.store.load(request)
                    attempts_left = record.calls < self.config.schema_retries + 1
                    if record.stage == "PLANNED" or (record.stage == "INVALID" and attempts_left):
                        self._current(caller_context, request)
                        calls = record.calls + 1
                        self.store.intent(request, calls)
                        self._count("durable_call_intents")
                        if getattr(context, "recovery_approval_id", None) is not None:
                            from aipc.controller.review_recovery import claim_authenticated_review

                            claim_authenticated_review(context, request.request_id)
                        self._count("transport_preparations")
                        launch_observed = [False]
                        has_hook = hasattr(self.transport, "_launch_observer")
                        if has_hook:

                            def _mark_launched(
                                flag: list[bool] = launch_observed, attempt: int = calls
                            ) -> None:
                                if not flag[0]:
                                    pending = self.store.load(request)
                                    if (
                                        pending is None
                                        or pending.stage != "CALL_INTENT"
                                        or pending.calls != attempt
                                    ):
                                        raise LLMAuditError("audit_order")
                                    self.store.save(
                                        request,
                                        pending.model_copy(update={"launch_confirmed": True}),
                                    )
                                    flag[0] = True
                                    self._count("confirmed_process_launches")
                                    self._count("transport_invocations")

                            self.transport._launch_observer = _mark_launched
                        cleanup_scope = review_owns_process_cleanup.set(True)
                        try:
                            raw = await asyncio.wait_for(
                                self.transport.review(request), timeout=self.config.timeout_seconds
                            )
                            if not has_hook and not launch_observed[0]:
                                self._count("transport_invocations")
                        except (LLMReviewError, TimeoutError) as exc:
                            code = (
                                exc.code
                                if isinstance(exc, LLMReviewError) and exc.code in _CODES
                                else "timeout"
                                if isinstance(exc, TimeoutError)
                                else "service"
                            )
                            pre_launch = not launch_observed[0] and (
                                code == "sdk_missing"
                                or (has_hook and isinstance(exc.__cause__, FileNotFoundError))
                            )
                            if pre_launch:
                                self._count("pre_launch_failures")
                            result = infrastructure_result(context, request, code)
                            extra_meta: dict[str, object] = dict(
                                invocation_attempt=calls,
                                launch_confirmed=bool(launch_observed[0]),
                                pre_launch_failure=pre_launch,
                                provider_response_received=False,
                                provider_response_completed=False,
                            )
                            if not (pre_launch or launch_observed[0]):
                                extra_meta["spawn_ambiguous"] = True
                            result = result.model_copy(
                                update=dict(metadata=result.metadata | extra_meta)
                            )
                            self.store.complete(request, result)
                            return result
                        finally:
                            review_owns_process_cleanup.reset(cleanup_scope)
                            if has_hook:
                                self.transport._launch_observer = None
                        self._count("received_provider_responses")
                        raw = LLMReviewRawResult.model_validate(raw)
                        if raw.status == "completed":
                            self._count("completed_provider_responses")
                        launch_confirmed = launch_observed[0] if has_hook else None
                        raw = self.store.received(
                            request, raw, calls, launch_confirmed=launch_confirmed
                        )
                    else:
                        raw = self.store.raw(request, record)
                        calls = record.calls
                        launch_confirmed = record.launch_confirmed
                    try:
                        current = self._current(caller_context, request)
                        result = normalize(current, request, raw)
                        self._current(caller_context, request)
                    except LLMProposalError:
                        self.store.invalid(request)
                        if self.store.load(request).calls < self.config.schema_retries + 1:
                            continue
                        result = infrastructure_result(
                            context, request, "malformed_proposal", raw=raw
                        )
                    except LLMReviewError as exc:
                        code = exc.code if exc.code in _CODES else "service"
                        result = infrastructure_result(context, request, code)
                    result = result.model_copy(
                        update=dict(
                            metadata=result.metadata
                            | dict(
                                invocation_attempt=calls,
                                launch_confirmed=launch_confirmed,
                                pre_launch_failure=False,
                                provider_response_received=True,
                                provider_response_completed=raw.status == "completed",
                            )
                        )
                    )
                    self.store.complete(request, result)
                    return result
        except LLMConfigurationError:
            raise
        except Exception as exc:
            code = (
                exc.code
                if isinstance(exc, LLMReviewError) and exc.code in _CODES
                else "timeout"
                if isinstance(exc, TimeoutError)
                else "stale_context"
                if isinstance(exc, ReviewContextError)
                else "service"
            )
            # Do not overwrite ambiguous/corrupt audit records, or retry provider errors.
            return infrastructure_result(context, request, code)

    @staticmethod
    def _current(caller_context, request):
        try:
            current, _ = checked_context(caller_context)
            if context_fingerprint(current) != request.manifest.context_digest:
                raise ReviewContextError("caller context changed during review")
            return current
        except ReviewContextError as exc:
            raise LLMReviewError("stale_context") from exc
