"""为 SWT-Bench 的 CodeBuddy 进程限定文件系统和环境变量。"""

import json
import os
import shutil
import stat
import sys
import sysconfig
from contextlib import contextmanager
from pathlib import Path

from model_proxy import PROXY_SOCKET, PROXY_URL, model_proxy


MODEL_ENV = (
    "CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
    "CODEBUDDY_INTERNET_ENVIRONMENT",
)
PROXY_BRIDGE = "/opt/swt-model-proxy.py"
NODE_RUNTIME = "/opt/swt-node-without-proc.cjs"
CREDENTIAL_CONFIG = Path(os.environ.get(
    "SWT_CREDENTIAL_CONFIG", str(Path(__file__).resolve().parent / "config.ini")))


def local_credential(name):
    """从 gitignored 的本地 config.ini 读取凭证。

    只接受当前用户所有、0600 的普通文件，兼容扁平和 export 写法。
    """
    try:
        fd = os.open(CREDENTIAL_CONFIG, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return ""
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            return ""
        for line in stream:
            stripped = line.strip()
            if stripped.startswith("export "):
                stripped = stripped[7:].strip()
            if not stripped or stripped.startswith(("#", ";", "[")) or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            if key.strip() == name:
                return value.strip().strip("\"'")
    return ""


@contextmanager
def isolated_codebuddy(command, repo, *, read_only=False):
    """为一次 agent 调用启动限域模型代理，并随调用结束关闭。"""
    base_url = os.environ.get("CODEBUDDY_BASE_URL") or local_credential("CODEBUDDY_BASE_URL")
    with model_proxy(base_url) as socket_path:
        yield sandbox_command(command, repo, socket_path, read_only=read_only)


def sandbox_command(command, repo, socket_path, *, read_only=False):
    """只挂载当前检出、CodeBuddy 运行时和必要的系统文件。

    模型 API 经代理访问。隔离的 PID 命名空间不挂载宿主机 proc，
    评测目录、宿主机 HOME、Docker socket 和其他任务的日志均不挂载。
    """
    bubblewrap = shutil.which("bwrap")
    executable = shutil.which(command[0])
    if not bubblewrap or not executable:
        raise RuntimeError("运行 CodeBuddy 需要 Linux bubblewrap 和 PATH 中的 codebuddy")
    executable = Path(executable).resolve()
    prefix = [
        bubblewrap, "--unshare-all", "--new-session", "--die-with-parent",
        "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/tmp/agent-home",
        "--ro-bind" if read_only else "--bind", str(repo.resolve()), "/workspace", "--chdir", "/workspace",
    ]
    # 保留只读 Git 查询，防止 agent 修改宿主收集补丁时使用的 HEAD、配置和索引。
    git_dir = repo / ".git"
    if git_dir.is_dir():
        prefix.extend(("--ro-bind", str(git_dir.resolve()), "/workspace/.git"))
    for name in ("/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin",
                 "/usr/lib", "/usr/lib64", "/usr/share", "/etc/ld.so.cache",
                 "/etc/nsswitch.conf", "/etc/passwd",
                 "/etc/group", "/etc/ssl", "/etc/pki"):
        path = Path(name)
        if path.is_symlink() and path.is_dir() and name.split("/")[1] != "etc":
            prefix.extend(("--symlink", os.readlink(path), name))
        elif path.exists():
            prefix.extend(("--ro-bind", str(path.resolve()), name))

    # npm 安装的 CLI 依赖同包内的模块。二进制安装只需挂载入口本身。
    package = executable.parent.parent
    manifest = package / "package.json"
    if manifest.is_file() and json.loads(manifest.read_text()).get("name") == "@tencent-ai/codebuddy-code":
        prefix.extend(("--ro-bind", str(package), "/opt/codebuddy"))
        entry = str(Path("/opt/codebuddy") / executable.relative_to(package))
    else:
        entry = "/opt/codebuddy"
        prefix.extend(("--ro-bind", str(executable), entry))
    if node := shutil.which("node"):
        prefix.extend(("--ro-bind", str(Path(node).resolve()), "/opt/bin/node"))
    if git := shutil.which("git"):
        prefix.extend(("--ro-bind", str(Path(git).resolve()), "/opt/bin/git"))

    # 给 Bash 提供调用方的 Python 与测试依赖，避免挂载整份虚拟环境或宿主 HOME。
    python = Path(sys._base_executable).resolve()
    python_home = Path(sys.base_prefix).resolve()
    sandbox_python_home = "/usr" if python_home == Path("/usr") else "/opt/python"
    python_target = Path(sandbox_python_home) / python.relative_to(python_home)
    if python_home != Path("/usr"):
        stdlib = Path(sysconfig.get_path("stdlib")).resolve()
        library = Path(sysconfig.get_config_var("LIBDIR") or "") / (sysconfig.get_config_var("LDLIBRARY") or "")
        files = [python, stdlib]
        if library.is_file() and library.is_relative_to(python_home):
            files.append(library)
        for file in files:
            target = str(Path(sandbox_python_home) / file.relative_to(python_home))
            prefix.extend(("--ro-bind", str(file), target))
    prefix.extend(("--symlink", str(python_target), "/opt/bin/python",
                   "--symlink", str(python_target), "/opt/bin/python3"))
    # 使用当前环境的依赖目录，pytest 等框架可通过 python -m 执行。
    dependencies = Path(sysconfig.get_path("purelib"))
    if dependencies.is_dir():
        prefix.extend(("--ro-bind", str(dependencies.resolve()), "/opt/agent-dependencies"))
    prefix.extend(("--ro-bind", str(socket_path), PROXY_SOCKET,
                   "--ro-bind", str(Path(__file__).with_name("model_proxy.py")), PROXY_BRIDGE,
                   "--ro-bind", str(Path(__file__).with_name("node_without_proc.cjs")), NODE_RUNTIME))

    # 通过子进程环境传递个人认证，避免凭证出现在命令参数或 trace 元数据。
    env = {name: os.environ[name] for name in MODEL_ENV if name in os.environ}
    for name in ("CODEBUDDY_BASE_URL", "CODEBUDDY_INTERNET_ENVIRONMENT"):
        if name not in env and (value := local_credential(name)):
            env[name] = value
    if not env.get("CODEBUDDY_API_KEY") and not env.get("CODEBUDDY_AUTH_TOKEN"):
        if key := local_credential("CODEBUDDY_API_KEY"):
            env["CODEBUDDY_API_KEY"] = key
    env.update(HOME="/tmp/agent-home", CODEBUDDY_CONFIG_DIR="/tmp/agent-home/.codebuddy",
               PATH="/opt/bin:/usr/bin:/bin:/usr/sbin", LANG="C.UTF-8", TMPDIR="/tmp",
               NODE_OPTIONS=f"--require={NODE_RUNTIME}",
               PYTHONHOME=sandbox_python_home, PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH="/opt/agent-dependencies", HTTP_PROXY=PROXY_URL, HTTPS_PROXY=PROXY_URL,
               http_proxy=PROXY_URL, https_proxy=PROXY_URL)
    return [*prefix, "--", "/opt/bin/python", "-I", PROXY_BRIDGE, entry, *command[1:]], env
