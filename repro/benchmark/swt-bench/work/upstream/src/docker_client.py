import os

import docker

# 上游各处直接用 docker.from_env()，客户端默认读超时只有 60 秒。
# vfs 存储下创建容器要把整个镜像复制一份，大镜像的容器创建、启动和 exec 都会超过 60 秒，
# 于是在评测超时（1800 秒）远未到达时就抛 ReadTimeout。统一在这里把客户端超时调大。
DEFAULT_CLIENT_TIMEOUT = int(os.environ.get("SWT_DOCKER_CLIENT_TIMEOUT", "3600"))


def get_docker_client(timeout: int | None = None) -> docker.DockerClient:
    return docker.from_env(timeout=timeout or DEFAULT_CLIENT_TIMEOUT)
