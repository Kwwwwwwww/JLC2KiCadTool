# 定位转换器工作区和配置文件，解析可由环境变量覆盖的路径。
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


# 优先采用显式工作区路径，否则向父目录查找配置文件。
def workspace_root() -> Path:
    explicit = os.environ.get("JLC_WORKSPACE_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "config" / "workspace.json").is_file():
            return candidate
    raise RuntimeError("找不到工作区根目录；请设置 JLC_WORKSPACE_ROOT")


# 读取工作区统一配置 workspace.json。
def workspace_config() -> dict[str, Any]:
    return json.loads((workspace_root() / "config" / "workspace.json").read_text(encoding="utf-8"))


# 按环境变量、配置值和默认值的顺序选择路径，并解析相对路径。
def configured_path(section: str, key: str, fallback: str, env_name: str | None = None) -> Path:
    if env_name and os.environ.get(env_name):
        return Path(os.environ[env_name]).expanduser().resolve()
    relative = workspace_config().get(section, {}).get(key, fallback)
    return (workspace_root() / relative).resolve()
