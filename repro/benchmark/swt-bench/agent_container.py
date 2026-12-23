"""在评测容器里运行 CodeBuddy，执行方式与 Claude Code 的原生会话一致。

容器来自实例镜像，仓库在 /testbed，依赖已装在 conda 环境里。node 和 codebuddy 在容器
启动后拷进去，每个会话把 /testbed 复位到基线并按需应用冻结补丁，改动由 git diff 取回。
"""

import io
import json
import os
import shutil
import tarfile
import time
from pathlib import Path
from threading import Lock, Thread

from unidiff import PatchSet

from agent_sandbox import local_credential


REPO = "/testbed"
AGENT_ROOT = "/opt/agent"
NODE_PATH = f"{AGENT_ROOT}/bin/node"
CODEBUDDY_ENTRY = f"{AGENT_ROOT}/codebuddy/bin/codebuddy"
AGENT_HOME = "/tmp/agent-home"
RUNTIME_VOLUME = "swt-agent-runtime"
INFERENCE_TIMEOUT = 1800
MODEL_ENV = ("CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
             "CODEBUDDY_INTERNET_ENVIRONMENT")
PSEUDO_REFS = ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD",
               "REVERT_HEAD", "BISECT_HEAD", "AUTO_MERGE")
_RUNTIME_LOCK = Lock()
_RUNTIME_READY = False


def _codebuddy_package():
    """本机 CodeBuddy 的安装目录，入口脚本所在包的根目录。"""
    executable = shutil.which("codebuddy")
    if not executable:
        raise RuntimeError("PATH 中没有 codebuddy")
    package = Path(executable).resolve().parent.parent
    manifest = package / "package.json"
    if not manifest.is_file() or json.loads(manifest.read_text()).get("name") != "@tencent-ai/codebuddy-code":
        raise RuntimeError(f"未找到 CodeBuddy 安装目录：{package}")
    return package


def _node_binary():
    node = shutil.which("node")
    if not node:
        raise RuntimeError("运行容器内 CodeBuddy 需要本机 node")
    return Path(node).resolve()


def future_history_cleanup_script(repo, base):
    """删除 refs/reflog、伪引用和不可达 Git 对象，并验证未来提交已不可读。

    只删 refs 不够：实例镜像来自完整 clone，`git fsck --unreachable` 仍会列出
    基线之后的提交和 blob，模型可以直接 `git show` 读到官方修复。这里必须同时
    剪掉不可达对象，并在启动 CodeBuddy 前确认对象库里没有残留。
    """
    pseudo = " ".join(PSEUDO_REFS)
    return (
        f"cd {repo} && git checkout -q --detach {base} && "
        "git for-each-ref --format='%(refname)' | while read -r ref; do "
        'git update-ref -d "$ref"; done && '
        "git reflog expire --expire=now --all && "
        f"for ref in {pseudo}; do git update-ref -d \"$ref\"; done && "
        "git gc --prune=now --quiet && "
        'test -z "$(git for-each-ref)" && '
        # fsck 会因为仓库里既有的损坏对象返回非零，这里只关心不可达对象，
        # 不能让它的退出码中断整条清理链。
        "remaining=\"$(git fsck --no-reflogs --unreachable 2>/dev/null || true)\" && "
        "if printf '%s\\n' \"$remaining\" | grep -q '^unreachable '; then "
        "printf '%s\\n' \"$remaining\" | head -20 >&2; exit 1; fi && exit 0"
    )


class AgentContainer:
    """一个任务对应一个容器，会话之间复用，避免重复拷贝运行时。"""

    def __init__(self, instance, log_dir):
        self.instance = instance
        self.log_dir = Path(log_dir)
        self.client = None
        self.container = None
        self.spec = None
        self.base_untracked = set()

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()

    def start(self):
        import docker
        from src.constants import MAP_VERSION_TO_INSTALL
        from src.docker_build import build_instance_image_from_exec_spec
        from src.exec_spec import make_exec_spec
        from src.utils import setup_logging

        self.log_dir.mkdir(parents=True, exist_ok=True)
        setup_logging(self.log_dir, self.instance["instance_id"])
        self.spec = make_exec_spec({**self.instance, "golden_code_patch": ""})
        # 拷贝运行时、取回补丁和长会话的流式读取都要走隧道，默认的 60 秒超时不够。
        self.client = docker.from_env(timeout=INFERENCE_TIMEOUT)
        build_instance_image_from_exec_spec(self.spec, False, "api")
        self._ensure_runtime()
        config = MAP_VERSION_TO_INSTALL[self.spec.repo][self.spec.version]
        self.container = self.client.containers.create(
            image=self.spec.instance_image_key,
            name=self.spec.get_instance_container_name(),
            user="root" if not config.get("execute_test_as_nonroot", False) else "nonroot",
            detach=True,
            command="tail -f /dev/null",
            nano_cpus=config.get("nano_cpus"),
            platform=self.spec.platform,
            network_mode=os.environ.get("SWT_CONTAINER_NETWORK") or None,
            volumes={RUNTIME_VOLUME: {"bind": AGENT_ROOT, "mode": "rw"}},
        )
        self.container.start()
        self.container.exec_run(["mkdir", "-p", AGENT_HOME], user="0")
        self.container.exec_run(["chmod", "1777", AGENT_HOME], user="0")
        self._strip_future_history()
        self.base_untracked = self._untracked()
        return self

    def close(self):
        if self.container is not None:
            self.container.remove(force=True)
            self.container = None

    def _ensure_runtime(self):
        """把 node 和 codebuddy 放进命名卷，所有任务容器共用，省掉每题一次的拷贝。"""
        global _RUNTIME_READY
        with _RUNTIME_LOCK:
            if _RUNTIME_READY and self._volume_exists():
                return
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as tar:
                tar.add(_node_binary(), arcname="bin/node")
                tar.add(_codebuddy_package(), arcname="codebuddy")
            helper = self.client.containers.create(
                self.spec.instance_image_key, "tail -f /dev/null",
                network_mode=os.environ.get("SWT_CONTAINER_NETWORK") or None,
                volumes={RUNTIME_VOLUME: {"bind": AGENT_ROOT, "mode": "rw"}})
            try:
                helper.start()
                helper.exec_run(["mkdir", "-p", f"{AGENT_ROOT}/bin"], user="0")
                helper.put_archive(AGENT_ROOT, archive.getvalue())
                # 镜像可能以非 root 用户跑测试，运行时目录需要可读可执行。
                helper.exec_run(["chmod", "-R", "a+rX", AGENT_ROOT], user="0")
            finally:
                helper.remove(force=True)
            _RUNTIME_READY = True

    def _volume_exists(self):
        try:
            self.client.volumes.get(RUNTIME_VOLUME)
            return True
        except Exception:
            return False

    def _exec(self, command, user=""):
        result = self.container.exec_run(command, user=user or None)
        return result.exit_code, result.output.decode("utf-8", "replace")

    def _strip_future_history(self):
        """删掉基线之后的引用并清理不可达对象，模型查不到官方修复。

        实例镜像带着完整仓库历史，HEAD 停在基线提交上，但分支和标签仍然指向未来提交，
        `git log --all`、`git show <sha>`、`git log -S 关键词` 都能直接看到官方修复。
        删掉引用、reflog 和伪引用后还要用 `git gc --prune=now` 真正清掉不可达对象；
        否则模型仍可用 `git fsck --unreachable` 找出未来提交的 SHA。
        """
        base = self.instance["base_commit"]
        code, output = self._exec(["bash", "-lc", future_history_cleanup_script(REPO, base)])
        if code:
            raise RuntimeError(f"清理容器仓库引用失败：{output[-300:]}")

    def _untracked(self):
        code, output = self._exec(
            ["git", "-C", REPO, "status", "--porcelain", "-z", "--untracked-files=all"])
        if code:
            raise RuntimeError(f"读取容器工作区状态失败：{output[-300:]}")
        return {record[3:] for record in output.split("\0") if record.startswith("??")}

    def reset_repo(self, patch=""):
        """把 /testbed 复位到基线并应用冻结补丁。"""
        base = self.instance["base_commit"]
        code, output = self._exec(["bash", "-lc", f"cd {REPO} && git reset --hard -q {base}"])
        if code:
            raise RuntimeError(f"容器工作区复位失败：{output[-300:]}")
        # 镜像自带的构建产物属于基线，只删除会话里新增的未跟踪文件。
        extra = sorted(self._untracked() - self.base_untracked)
        if extra:
            self.container.exec_run(["rm", "-rf", "--", *[f"{REPO}/{name}" for name in extra]])
        if patch:
            self._apply_patch(patch)

    def _apply_patch(self, patch):
        archive = io.BytesIO()
        data = patch.encode("utf-8")
        with tarfile.open(fileobj=archive, mode="w") as tar:
            info = tarfile.TarInfo("frozen.patch")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        self.container.put_archive("/tmp", archive.getvalue())
        code, output = self._exec(["git", "-C", REPO, "apply", "/tmp/frozen.patch"])
        if code:
            raise RuntimeError(f"冻结补丁无法应用到容器工作区：{output[-300:]}")

    def diff(self):
        """取回容器里相对基线的完整改动，提交过的改动也能取到。"""
        base = self.instance["base_commit"]
        code, output = self._exec(["bash", "-lc", f"cd {REPO} && git add -N . && git diff --binary {base}"])
        if code:
            raise RuntimeError(f"读取容器补丁失败：{output[-300:]}")
        if not self.base_untracked:
            return output
        # 镜像自带的构建产物在基线里就是未跟踪文件，git add -N 之后会混进补丁。
        return "".join(str(file) for file in PatchSet(output)
                       if file.path not in self.base_untracked)
        return output

    def environment(self):
        env = {
            "HOME": AGENT_HOME,
            "CODEBUDDY_CONFIG_DIR": f"{AGENT_HOME}/.codebuddy",
            "PATH": (f"{AGENT_ROOT}/bin:/opt/miniconda3/envs/{self.spec.env_name}/bin:"
                     "/opt/miniconda3/bin:/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "TMPDIR": "/tmp",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for name in MODEL_ENV:
            value = os.environ.get(name) or local_credential(name)
            if value:
                env[name] = value
        return env

    def run(self, command, stream_path, stderr_path, timeout=INFERENCE_TIMEOUT):
        """在容器里跑一次会话，输出流式落盘，返回终止原因和耗时。"""
        exec_id = self.client.api.exec_create(
            self.container.id, command, environment=self.environment(), workdir=REPO)["Id"]

        def pump():
            with Path(stream_path).open("wb") as out, Path(stderr_path).open("wb") as err:
                for stdout, stderr in self.client.api.exec_start(exec_id, stream=True, demux=True):
                    if stdout:
                        out.write(stdout)
                    if stderr:
                        err.write(stderr)

        worker = Thread(target=pump, daemon=True)
        started = time.monotonic()
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            self._kill(exec_id)
            termination = "wall_timeout"
        else:
            termination = f"exit:{self.client.api.exec_inspect(exec_id).get('ExitCode')}"
        return termination, round(time.monotonic() - started, 1)

    def _kill(self, exec_id):
        """超时后结束容器里残留的进程。"""
        try:
            pid = self.client.api.exec_inspect(exec_id).get("Pid")
            if pid:
                self.container.exec_run(["bash", "-lc", f"pkill -9 -P {pid}; kill -9 {pid}"], user="0")
        except Exception:
            pass
