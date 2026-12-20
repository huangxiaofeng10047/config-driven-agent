"""YAML 加载 + 环境差异覆盖 + 启动期契约校验 + 变更检测。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .models import AppConfig

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_SUBDIRS = ("capabilities", "executors", "scenarios", "mappings", "evolution")


class ConfigError(Exception):
    """配置加载/校验失败。"""


def _merge(base: Any, overlay: Any) -> Any:
    """字典递归合并；具名列表按 name 合并（环境覆盖只写差异项）。"""
    if isinstance(base, dict) and isinstance(overlay, dict):
        result = dict(base)
        for key, value in overlay.items():
            if key in result:
                result[key] = _merge(result[key], value)
            else:
                result[key] = value
        return result

    if (
        isinstance(base, list)
        and isinstance(overlay, list)
        and all(isinstance(item, dict) and "name" in item for item in base + overlay)
    ):
        result = list(base)
        index = {item["name"]: i for i, item in enumerate(result)}
        for item in overlay:
            if item["name"] in index:
                i = index[item["name"]]
                result[i] = _merge(result[i], item)
            else:
                index[item["name"]] = len(result)
                result.append(item)
        return result

    return overlay


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败 {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}")
    return data


class ConfigManager:
    def __init__(self, root: Path | str | None = None, environment: str = "dev"):
        self.root = Path(root) if root else DEFAULT_CONFIG_DIR
        self.environment = environment
        self._fingerprint: str | None = None
        self._config: AppConfig | None = None

    def source_files(self) -> list[Path]:
        paths: list[Path] = []
        app = self.root / "app.yaml"
        if app.exists():
            paths.append(app)
        for subdir in _SUBDIRS:
            paths.extend(sorted((self.root / subdir).glob("*.y*ml")))
        env_file = self.root / "environments" / f"{self.environment}.yaml"
        if env_file.exists():
            paths.append(env_file)
        if not paths:
            raise ConfigError(f"配置目录没有 YAML 文件：{self.root}")
        return paths

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for path in self.source_files():
            digest.update(str(path.relative_to(self.root)).encode())
            digest.update(path.read_bytes())
        return digest.hexdigest()

    def _raw(self) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for path in self.source_files():
            data = _read_yaml(path)
            # scenarios/ 下每个文件就是一个场景对象，自动包进具名列表，作者不用套一层。
            # mappings/ 同理：一个文件一个映射契约。evolution/ 一个文件一条演化规则。
            if path.parent.name == "scenarios":
                data = {"scenarios": [data]}
            elif path.parent.name == "mappings":
                data = {"mappings": [data]}
            elif path.parent.name == "evolution":
                data = {"evolution_rules": [data]}
            merged = _merge(merged, data)
        merged.setdefault("environment", self.environment)
        return merged

    def load(self) -> AppConfig:
        raw = self._raw()
        try:
            config = AppConfig.model_validate(raw)
        except ValidationError as exc:
            details = "\n".join(
                f"  - {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
            )
            raise ConfigError(f"配置契约校验失败（{self.root}, env={self.environment}）:\n{details}") from exc
        self._config = config
        self._fingerprint = self.fingerprint()
        return config

    @property
    def config(self) -> AppConfig:
        if self._config is None:
            return self.load()
        return self._config

    def reload_if_changed(self) -> tuple[bool, AppConfig | None]:
        """热加载：返回 (是否变化, 新配置)。校验失败时保留旧配置并把异常抛给调用方。"""
        current = self.fingerprint()
        if current == self._fingerprint:
            return False, None
        return True, self.load()
