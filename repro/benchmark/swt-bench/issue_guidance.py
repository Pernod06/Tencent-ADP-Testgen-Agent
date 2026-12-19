"""读取已知问题 skill 中与当前模型阶段相关的小节。"""

from pathlib import Path


METHOD = Path(__file__).resolve().parents[2] / "docs" / "06-已知问题复现.md"


def method_section(title):
    _, heading, body = METHOD.read_text(encoding="utf-8").partition(f"\n### {title}\n")
    if not heading:
        raise ValueError(f"找不到已知问题复现小节 {title}")
    # 带上小节标题，提示词里的每段方法都能看出出处。
    return f"### {title}\n\n" + body.split("\n##", 1)[0].strip()
