"""DAG 执行引擎：分层并行 + 单步重试/超时 + 执行器熔断。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine

from .contracts import ContractViolation, validate_payload
from .executors import BoundExecutor, ExecContext, ExecutorError, RetryableExecutorError
from .models import AppConfig, CircuitBreakerSpec, ScenarioSpec, StepSpec
from .render import RenderError, TemplateRenderer


class StepError(Exception):
    """某个步骤最终失败，附带步骤名便于定位。"""


class CircuitOpen(ExecutorError):
    """熔断器打开，本次调用快速失败。"""


class CircuitBreaker:
    def __init__(self, spec: CircuitBreakerSpec):
        self.threshold = spec.failure_threshold
        self.reset_after = spec.reset_after
        self.failures = 0
        self.opened_at: float | None = None
        self.half_open = False

    async def call(self, func: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
        now = time.monotonic()
        if self.opened_at is not None:
            if now - self.opened_at < self.reset_after:
                raise CircuitOpen(f"熔断中（{self.failures} 次连续失败），{self.reset_after:.0f}s 后半开")
            self.opened_at = None
            self.half_open = True

        try:
            result = await func()
        except asyncio.CancelledError:
            self._on_failure()
            raise
        except Exception:
            self._on_failure()
            raise
        self.failures = 0
        self.half_open = False
        return result

    def _on_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()
            self.half_open = False


@dataclass
class StepResult:
    name: str
    capability: str
    output: Any
    attempts: int
    duration_ms: float
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class RunSummary:
    scenario: str
    environment: str
    results: dict[str, StepResult]
    levels: list[list[str]]

    def output(self, step_name: str) -> Any:
        return self.results[step_name].output

    @property
    def final_output(self) -> Any:
        last_level = self.levels[-1]
        return {name: self.output(name) for name in last_level}


class DagEngine:
    def __init__(
        self,
        config: AppConfig,
        bindings: dict[str, BoundExecutor],
        renderer: TemplateRenderer | None = None,
        metric_sink: Callable[[StepObservation], None] | None = None,
    ):
        self.config = config
        self.bindings = bindings
        self.renderer = renderer or TemplateRenderer()
        # 5.3 监控埋点：可选，默认 None 不影响既有调用方。
        self.metric_sink = metric_sink
        self.breakers: dict[str, CircuitBreaker] = {
            exe.name: CircuitBreaker(exe.circuit_breaker) for exe in config.executors
        }

    def _emit(self, scenario: str, step: StepSpec, outcome: str, duration_ms: float, attempts: int) -> None:
        """向监控写一条观测。埋点失败绝不影响主流程。"""
        if self.metric_sink is None:
            return
        try:
            from .runtime_evolution import StepObservation

            self.metric_sink(
                StepObservation(
                    scenario=scenario,
                    step=step.name,
                    outcome=outcome,  # type: ignore[arg-type]
                    duration_ms=duration_ms,
                    attempts=attempts,
                )
            )
        except Exception:  # 监控不可用时静默降级
            pass

    async def run(self, scenario: str | ScenarioSpec, inputs: dict[str, Any] | None = None) -> RunSummary:
        sc = self.config.scenario(scenario) if isinstance(scenario, str) else scenario
        inputs = dict(inputs or {})
        try:
            validate_payload(inputs, sc.input_schema, f"场景 {sc.name} 输入")
        except ContractViolation as exc:
            raise StepError(str(exc)) from exc

        step_outputs: dict[str, dict[str, Any]] = {}
        results: dict[str, StepResult] = {}
        for level in sc.levels:
            snapshot = dict(step_outputs)
            level_results = await asyncio.gather(
                *(self._run_step(sc, sc.steps_by_name[name], inputs, snapshot) for name in level)
            )
            for result in level_results:
                results[result.name] = result
                step_outputs[result.name] = {"output": result.output, "status": "ok"}

        return RunSummary(sc.name, self.config.environment, results, list(sc.levels))

    async def _run_step(
        self,
        scenario: ScenarioSpec,
        step: StepSpec,
        inputs: dict[str, Any],
        step_outputs: dict[str, dict[str, Any]],
    ) -> StepResult:
        capability = self.config.capability(step.capability)
        bound = self.bindings[step.capability]
        started = time.monotonic()

        try:
            args = self.renderer.render_step_args(
                args=step.args,
                inputs=inputs,
                steps=step_outputs,
                input_schema=capability.input_schema,
                contract_label=f"{step.name} 输入",
            )
        except RenderError as exc:
            raise StepError(f"步骤 {step.name} 参数准备失败: {exc}") from exc

        ctx = ExecContext(capability=capability, args=args, inputs=inputs, upstream=step_outputs)
        retries = step.retries if step.retries is not None else bound.spec.retries
        timeout = step.timeout if step.timeout is not None else bound.spec.timeout
        breaker = self.breakers[bound.spec.name]
        last_error: Exception | None = None
        last_outcome: str = "error"  # 5.3: 记录最终失败类型，供监控区分 timeout/error

        for attempt in range(1, retries + 2):
            try:
                output = await asyncio.wait_for(breaker.call(lambda: bound.instance.run(ctx)), timeout=timeout)
                try:
                    validate_payload(output, capability.output_schema, f"{step.name} 输出")
                except ContractViolation as exc:
                    raise StepError(str(exc)) from exc
                self._emit(
                    scenario.name, step, "ok",
                    round((time.monotonic() - started) * 1000, 1), attempt,
                )
                return StepResult(
                    name=step.name,
                    capability=step.capability,
                    output=output,
                    attempts=attempt,
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                )
            except StepError:
                self._emit(
                    scenario.name, step, "error",
                    round((time.monotonic() - started) * 1000, 1), attempt,
                )
                raise
            except (RetryableExecutorError, asyncio.TimeoutError, CircuitOpen) as exc:
                last_error = exc
                last_outcome = "timeout" if isinstance(exc, asyncio.TimeoutError) else "error"
                if attempt > retries:
                    break
                await asyncio.sleep(0.1 * (2 ** (attempt - 1)))
            except ExecutorError as exc:
                last_error = exc
                last_outcome = "error"
                break

        self._emit(
            scenario.name, step, last_outcome,
            round((time.monotonic() - started) * 1000, 1), retries + 1,
        )
        raise StepError(f"步骤 {step.name} 执行失败（尝试 {retries + 1} 次）: {last_error}") from last_error
