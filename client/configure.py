"""Configure a named model endpoint in the current Linux user's home."""
import argparse
from getpass import getpass, GetPassWarning
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import warnings


def _paths(name, *, create=False):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise ValueError("配置名只能包含英文字母、数字、下划线和短横线，并以字母或数字开头")
    folder = Path.home() / ".config" / "osmemory"
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(folder, stat.S_ISDIR)
    return folder / f"{name}.json", folder / f"{name}.key"


def _private(path, expected):
    info = path.lstat()
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"请检查 {path} 的所有者和权限，配置目录应为 700，文件应为 600")


def _read(path):
    _private(path, stat.S_ISREG)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("配置文件格式错误")
    return data


def _write(path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def credentials(name):
    """A changed endpoint must never silently receive the previous service's key."""
    profile, secret = _paths(name)
    config, key = _read(profile), _read(secret)
    if config["url"] != key["url"]:
        raise ValueError("服务地址与密钥绑定不符，请重新配置")
    return config["url"], config["model"], key["api_key"], config.get("reasoning_effort")


def main():
    from .chat import ChatCompletions

    parser = argparse.ArgumentParser(description="配置 OS Memory 模型客户端，不发起网络请求")
    parser.add_argument("name", nargs="?", default="main", help="配置名，默认 main")
    parser.add_argument("--model", help="只更新已有配置的模型名，保留服务地址和密钥")
    parser.add_argument("--reasoning-effort", help="设置推理强度，如 high。使用 default 清除显式设置")
    args = parser.parse_args()
    try:
        profile, secret = _paths(args.name, create=True)
        effort = args.reasoning_effort
        update = args.model is not None or (effort is not None and profile.exists())
        if update:
            url, model, key, previous = credentials(args.name)
            if args.model is not None:
                model = args.model.strip()
            if effort is None:
                effort = previous
        else:
            if profile.exists() or secret.exists():
                if input("该配置已存在。重新输入地址、模型和密钥并替换？[y/N] ").strip().lower() != "y":
                    return
            url = input("模型 API 完整 URL > ").strip()
            model = input("模型 ID > ").strip()
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key = getpass("API Key（输入不显示）> ").strip()
        if effort == "default":
            effort = None
        ChatCompletions(url=url, model=model, api_key=key, reasoning_effort=effort)
        config = {"url": url, "model": model}
        if effort is not None:
            config["reasoning_effort"] = effort
        if not update:
            _write(secret, {"url": url, "api_key": key})
        _write(profile, config)
        print(f"已保存配置 {args.name}，尚未调用模型服务。")
    except (GetPassWarning, EOFError, KeyboardInterrupt):
        parser.exit(1, "输入已取消或终端无法隐藏密钥，请在 Linux 交互终端运行。\n")
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        parser.exit(1, "配置失败，请检查配置名、完整 URL、模型 ID、密钥和文件权限。首次配置请省略 --model。\n")


if __name__ == "__main__":
    main()
