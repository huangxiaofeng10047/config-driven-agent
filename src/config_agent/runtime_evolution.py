"""5.3 运行时配置演化：监控 → 指标 → 规则评估 → 提案 → 原子落盘。

设计原则（与 4.4/4.5/5.1 一脉相承）：
- YAML 契约是唯一真相：演化规则本身也是配置（EvolutionRuleSpec），启动期严格校验。
- 默认只预览不落盘：evaluate 只产出提案；apply 才改文件，且改完必须过契约校验。
- 原子性：写临时文件 + os.replace；新配置非法则回滚，绝不留半新半旧的 YAML。
- 可审计：每次观测、提案、应用都带时间戳与原因，不写死阈值。

数据流：
    ScenarioStep 执行 → MetricStore.record(观测)
                            ↓
    EvolutionEngine.evaluate(config, store) → [EvolutionProposal]
                            ↓ (apply=true)
    apply_proposal(提案) → 改 scenario YAML → ConfigManager 重新校验 → 热加载
"""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml

from .loader import ConfigError
from .models import AppConfig, EvolutionRuleSpec


# ---------------------------------------------------------------- 观测与指标

Outcome = Literal["ok", "timeout", "error"]


@dataclass
class StepObservation:
    """一次 ScenarioStep 执行结果。生产环境由监控埋点写入，这里也可由 API 注入。"""

    scenario: str
    step: str
    outcome: Outcome
    duration_ms: float
    attempts: int = 1
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["at_iso"] = datetime.fromtimestamp(self.at, timezone.utc).isoformat()
        return d


class MetricStore:
    """按 (scenario, step) 保存近期观测的滑动窗口，派生失败率/连续超时/p95。

    纯内存、进程内共享即可（web holder 单例）。窗口上限防止长跑内存膨胀。
    """

    def __init__(self, window: int = 100):
        if window < 1:
            raise ValueError("window 必须 >= 1")
        self.window = window
        self._obs: dict[tuple[str, str], deque[StepObservation]] = defaultdict(
            lambda: deque(maxlen=window)
        )

    def record(self, obs: StepObservation) -> None:
        self._obs[(obs.scenario, obs.step)].append(obs)

    def observations(self, scenario: str, step: str) -> list[StepObservation]:
        return list(self._obs.get((scenario, step), ()))

    def stats(self, scenario: str, step: str) -> dict[str, Any]:
        obs = self.observations(scenario, step)
        if not obs:
            return {
                "scenario": scenario, "step": step, "total": 0, "ok": 0,
                "timeout": 0, "error": 0, "failure_rate": 0.0,
                "consecutive_timeouts": 0, "p95_duration_ms": 0.0,
                "avg_duration_ms": 0.0,
            }
        n = len(obs)
        ok = sum(o.outcome == "ok" for o in obs)
        timeouts = sum(o.outcome == "timeout" for o in obs)
        errors = sum(o.outcome == "error" for o in obs)
        # 连续超时：从最近一条往前数，直到遇到非 timeout
        streak = 0
        for o in reversed(obs):
            if o.outcome == "timeout":
                streak += 1
            else:
                break
        durations = sorted(o.duration_ms for o in obs)
        p95 = durations[min(n - 1, int(0.95 * n))]
        return {
            "scenario": scenario,
            "step": step,
            "total": n,
            "ok": ok,
            "timeout": timeouts,
            "error": errors,
            "failure_rate": round((timeouts + errors) / n, 4),
            "consecutive_timeouts": streak,
            "p95_duration_ms": round(p95, 1),
            "avg_duration_ms": round(sum(durations) / n, 1),
        }

    def snapshot(self) -> list[dict[str, Any]]:
        return [self.stats(s, st) for s, st in sorted(self._obs)]

    def clear(self, scenario: str | None = None, step: str | None = None) -> int:
        """清空观测；可只清某场景/步骤。返回删除条数。"""
        keys = list(self._obs)
        removed = 0
        for s, st in keys:
            if scenario and s != scenario:
                continue
            if step and st != step:
                continue
            removed += len(self._obs.pop((s, st)))
        return removed


# ---------------------------------------------------------------- 提案与应用

@dataclass
class EvolutionProposal:
    rule: str
    scenario: str
    step: str
    current: dict[str, Any]
    changes: dict[str, Any]  # {"timeout": {"from": 15, "to": 30}, ...}
    alert: str | None
    reason: str
    evidence: dict[str, Any]
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["at_iso"] = datetime.fromtimestamp(self.at, timezone.utc).isoformat()
        return d


class EvolutionEngine:
    """评估规则 → 产出提案。纯函数式，不碰文件；落盘交给 apply_proposal。"""

    def __init__(self, rules: list[EvolutionRuleSpec]):
        self.rules = rules
        self._last_applied: dict[str, float] = {}

    def evaluate(
        self,
        store: MetricStore,
        config: AppConfig | None = None,
        *,
        scenario: str | None = None,
        step: str | None = None,
        now: float | None = None,
    ) -> list[EvolutionProposal]:
        now = time.time() if now is None else now
        proposals: list[EvolutionProposal] = []
        for rule in self.rules:
            if not rule.enabled:
                continue
            if scenario and rule.target_scenario != scenario:
                continue
            if step and rule.target_step != step:
                continue
            # cooldown: 冷静期内不再提案，避免 timeout 无限放大
            last = self._last_applied.get(rule.name)
            if last is not None and now - last < rule.cooldown_seconds:
                continue
            stats = store.stats(rule.target_scenario, rule.target_step)
            if stats["total"] == 0:
                continue
            # 注入当前生效值（step 覆盖优先，否则取 executor 默认），让提案的 from 真实。
            if config is not None:
                stats.update(self._current_values(config, rule))
            hit, reasons = self._match(rule, stats)
            if not hit:
                continue
            proposals.append(self._proposal(rule, stats, reasons))
        return proposals

    @staticmethod
    def _current_values(config: AppConfig, rule: EvolutionRuleSpec) -> dict[str, Any]:
        try:
            sc = config.scenario(rule.target_scenario)
            st = sc.steps_by_name[rule.target_step]
        except (KeyError, AttributeError):
            return {}
        cap = st.capability
        # 找绑定该 capability 的 executor 默认值
        base_timeout: float | None = None
        base_retries: int | None = None
        for exe in config.executors:
            if cap in exe.capabilities:
                base_timeout, base_retries = exe.timeout, exe.retries
                break
        return {
            "current_timeout": st.timeout if st.timeout is not None else base_timeout,
            "current_retries": st.retries if st.retries is not None else base_retries,
        }

    @staticmethod
    def _match(rule: EvolutionRuleSpec, stats: dict[str, Any]) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        t = rule.trigger
        if t.consecutive_timeouts is not None and stats["consecutive_timeouts"] >= t.consecutive_timeouts:
            reasons.append(
                f"连续超时 {stats['consecutive_timeouts']} 次 ≥ 阈值 {t.consecutive_timeouts}"
            )
        if t.failure_rate_above is not None and stats["failure_rate"] > t.failure_rate_above:
            reasons.append(
                f"失败率 {stats['failure_rate']:.0%} > 阈值 {t.failure_rate_above:.0%}"
            )
        if t.p95_duration_above_ms is not None and stats["p95_duration_ms"] > t.p95_duration_above_ms:
            reasons.append(
                f"p95 耗时 {stats['p95_duration_ms']:.0f}ms > 阈值 {t.p95_duration_above_ms:.0f}ms"
            )
        return bool(reasons), reasons

    @staticmethod
    def _proposal(rule: EvolutionRuleSpec, stats: dict[str, Any], reasons: list[str]) -> EvolutionProposal:
        current = {
            "timeout": stats.get("current_timeout"),
            "retries": stats.get("current_retries"),
        }
        changes: dict[str, Any] = {}
        # 当前值由调用方（web）注入到 stats 里；这里只描述 from→to
        if rule.actions.timeout is not None:
            changes["timeout"] = {
                "from": stats.get("current_timeout"),
                "to": rule.actions.timeout,
            }
        if rule.actions.retries is not None:
            changes["retries"] = {
                "from": stats.get("current_retries"),
                "to": rule.actions.retries,
            }
        return EvolutionProposal(
            rule=rule.name,
            scenario=rule.target_scenario,
            step=rule.target_step,
            current=current,
            changes=changes,
            alert=rule.actions.alert,
            reason="；".join(reasons),
            evidence={
                k: stats[k]
                for k in (
                    "total", "ok", "timeout", "error", "failure_rate",
                    "consecutive_timeouts", "p95_duration_ms", "avg_duration_ms",
                )
            },
        )

    def replace_rules(self, rules: list[EvolutionRuleSpec]) -> None:
        """热加载后原地更新规则，保留 cooldown 记录（防震荡状态不因配置更新而清零）。"""
        self.rules = rules

    def mark_applied(self, rule_name: str, now: float | None = None) -> None:
        self._last_applied[rule_name] = time.time() if now is None else now

    def clear_cooldown(self, rule_name: str | None = None) -> int:
        """清空冷静期记录（复位用）。返回清除条数。"""
        if rule_name is None:
            n = len(self._last_applied)
            self._last_applied.clear()
            return n
        return 1 if self._last_applied.pop(rule_name, None) is not None else 0

    def cooldown_remaining(self, rule_name: str, now: float | None = None) -> float:
        """返回某规则冷静期剩余秒数；不在冷静期返回 0。"""
        last = self._last_applied.get(rule_name)
        if last is None:
            return 0.0
        remain = last + _rule_cooldown(self.rules, rule_name) - (time.time() if now is None else now)
        return round(max(0.0, remain), 1)

    def diagnose(
        self,
        store: MetricStore,
        config: AppConfig | None = None,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """逐条规则给出评估状态，供前端解释"为什么没有提案"。

        status 取值：disabled / cooldown / no_data / matched / below_threshold
        """
        now = time.time() if now is None else now
        out: list[dict[str, Any]] = []
        for rule in self.rules:
            item: dict[str, Any] = {
                "rule": rule.name,
                "target": f"{rule.target_scenario}.{rule.target_step}",
                "enabled": rule.enabled,
                "cooldown_seconds": rule.cooldown_seconds,
            }
            if not rule.enabled:
                item["status"] = "disabled"
                out.append(item)
                continue
            last = self._last_applied.get(rule.name)
            if last is not None and now - last < rule.cooldown_seconds:
                item["status"] = "cooldown"
                item["cooldown_remaining"] = round(rule.cooldown_seconds - (now - last), 1)
                # 带上指标快照，便于前端告诉用户"指标已达标，只是冷静期未过"
                _stats = store.stats(rule.target_scenario, rule.target_step)
                item["stats"] = {
                    k: _stats[k]
                    for k in (
                        "total", "ok", "timeout", "error", "failure_rate",
                        "consecutive_timeouts", "p95_duration_ms",
                    )
                }
                out.append(item)
                continue
            stats = store.stats(rule.target_scenario, rule.target_step)
            item["stats"] = {
                k: stats[k]
                for k in (
                    "total", "ok", "timeout", "error", "failure_rate",
                    "consecutive_timeouts", "p95_duration_ms",
                )
            }
            if stats["total"] == 0:
                item["status"] = "no_data"
                out.append(item)
                continue
            if config is not None:
                stats.update(self._current_values(config, rule))
            hit, reasons = self._match(rule, stats)
            item["status"] = "matched" if hit else "below_threshold"
            item["reasons"] = reasons
            if not hit:
                item["threshold"] = {
                    k: v for k, v in rule.trigger.model_dump(exclude_none=True).items()
                }
            out.append(item)
        return out


def _rule_cooldown(rules: list[EvolutionRuleSpec], name: str) -> float:
    for rule in rules:
        if rule.name == name:
            return rule.cooldown_seconds
    return 0.0


class EvolutionError(Exception):
    """演化规则非法或落盘失败。"""


def find_step_yaml(root: Path, scenario: str, step: str) -> tuple[Path, dict[str, Any]]:
    """定位包含目标 step 的 scenario YAML 文件，返回 (路径, 文档)。

    一个场景一个文件（见 loader._raw），按 name 匹配场景，再在 steps 里找 step。
    """
    scenarios_dir = root / "scenarios"
    if not scenarios_dir.is_dir():
        raise EvolutionError(f"没有场景目录：{scenarios_dir}")
    for path in sorted(scenarios_dir.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            continue
        if doc.get("name") == scenario:
            steps = doc.get("steps")
            if not isinstance(steps, list) or not any(
                isinstance(s, dict) and s.get("name") == step for s in steps
            ):
                raise EvolutionError(f"场景 {scenario} 中没有步骤 {step}（{path.name}）")
            return path, doc
    raise EvolutionError(f"找不到场景 {scenario} 的 YAML 文件")


def _patch_step_fields(text: str, step: str, changes: dict[str, Any]) -> str:
    """在 YAML 文本里精准改写某 step 的字段，保留其余原文风格。

    定位 `- name: <step>` 行 → 该 step 块的范围（到下一个 `- name:` 或文件尾）→
    块内若已有该字段则替换其值，否则在块尾追加。缩进沿用块内已有 key 的缩进。
    """
    import re

    lines = text.splitlines(keepends=True)
    # 匹配形如 "  - name: query_order" 或 "- name: query_order"
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*-\s+name:\s*" + re.escape(step) + r"\s*$", line):
            start = i
            break
    if start is None:
        raise EvolutionError(f"YAML 文本中找不到步骤 {step!r}")

    # 块结束：下一个 "- name:" 行（同级或任意缩进的列表项）
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if re.match(r"^\s*-\s+name:\s*", lines[j]):
            end = j
            break

    # 推断 step 直接子 key 的缩进：等于 "- name" 行缩进 + 2（"- " 本身占 2 列）。
    # 不能取块内任意 key 的缩进——那可能钻进 args 子块（更深一层）。
    m = re.match(r"^(\s*)-\s+name:", lines[start])
    key_indent = (m.group(1) if m else "") + "  "

    block = lines[start:end]
    for key, change in changes.items():
        value = change["to"]
        # 标量渲染：数字/布尔直接 str；字符串用 yaml 引号规则（但不含文档结束符）。
        if isinstance(value, str):
            value_repr = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True).strip()
        else:
            value_repr = str(value)
        rendered = f"{key_indent}{key}: {value_repr}\n"
        replaced = False
        for k in range(len(block)):
            # 只匹配与 key_indent 相同缩进的顶层字段，避免误改 args 子块里的同名键
            if re.match(r"^" + re.escape(key_indent) + re.escape(key) + r":\s*", block[k]):
                block[k] = rendered
                replaced = True
                break
        if not replaced:
            # 插到块尾（args/depends_on 等之后）
            block.append(rendered)

    lines[start:end] = block
    return "".join(lines)


def apply_proposal(
    proposal: EvolutionProposal,
    root: Path,
    config_manager: Any,
) -> dict[str, Any]:
    """把提案原子写入 scenario YAML，改完必须过 ConfigManager 契约校验。

    流程：备份原文 → 写改后 YAML → ConfigManager.load() 校验 → 通过才 os.replace。
    任何一步失败都保证原文件字节级不变（先校验后替换，临时文件兜底回滚）。
    """
    root = Path(root)
    path, doc = find_step_yaml(root, proposal.scenario, proposal.step)
    original = path.read_text(encoding="utf-8")

    target_step = next(s for s in doc["steps"] if s["name"] == proposal.step)
    before = {key: target_step.get(key) for key in proposal.changes}

    # 文本级精准 patch：只改目标 step 的字段行，保留原文件的缩进/引号/注释风格。
    # 这样 diff 最小、审计友好——机器改配置也该像人改一样只动该动的行。
    new_text = _patch_step_fields(original, proposal.step, proposal.changes)
    tmp = path.with_suffix(path.suffix + ".evolving")
    try:
        tmp.write_text(new_text, encoding="utf-8")
        # 先用一个临时配置目录跑全量契约校验（含 DAG/绑定/类型），不通过就绝不碰正式文件。
        if config_manager is not None:
            _validate_text(new_text, config_manager, path)
        os.replace(tmp, path)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise EvolutionError(f"落盘失败，原配置未改动：{exc}") from exc

    return {
        "written": True,
        "path": str(path),
        "scenario": proposal.scenario,
        "step": proposal.step,
        "rule": proposal.rule,
        "before": before,
        "after": {key: change["to"] for key, change in proposal.changes.items()},
        "alert": proposal.alert,
        "reason": proposal.reason,
    }


def _validate_text(new_text: str, config_manager: Any, target_path: Path) -> None:
    """在隔离的临时目录里跑 Pydantic 全量校验，失败抛 ConfigError。

    复制整个配置树到临时区，用新文本覆盖目标文件，再让 ConfigManager 加载——
    这样 DAG/绑定/类型/环境覆盖全部走一遍，且不碰正式文件。
    临时区放在配置树的兄弟目录（避免某些沙箱对系统 /tmp 的限制）。
    """
    import shutil
    import uuid

    root = Path(config_manager.root)
    td = root.parent / f".evolve-validate-{uuid.uuid4().hex[:8]}"
    try:
        td.mkdir(parents=True, exist_ok=True)
        for item in root.iterdir():
            if item.is_dir() and item.name != td.name:
                shutil.copytree(item, td / item.name, dirs_exist_ok=True)
            elif item.suffix in (".yaml", ".yml"):
                shutil.copy2(item, td / item.name)
        # 目标文件在配置树里的相对位置保持不变
        rel = target_path.relative_to(root)
        (td / rel).write_text(new_text, encoding="utf-8")
        probe = type(config_manager)(root=td, environment=config_manager.environment)
        probe.load()  # 契约校验；非法抛 ConfigError
    finally:
        shutil.rmtree(td, ignore_errors=True)
