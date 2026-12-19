# Python 适配器

| 项 | 做法 |
|---|---|
| 探针文件 | 放在仓库已有测试目录：`test_<stem>_probe.py`（满足 pytest 默认收集规则） |
| 测试名 | `test_probe_<candidate_id>_<场景>`，对照组 `..._control` |
| 单条执行 | `python -m pytest path/test_x_probe.py -k probe_c3 -x -q -p no:cacheprovider --timeout=300`（无 pytest-timeout 时去掉 `--timeout`） |
| 并发 | 线程/asyncio 用例断言最终值精确；可多次重复运行（`--count` / 循环）提高命中率 |
| 环境 | 用仓库已有的虚拟环境/依赖声明；先跑一次已有测试确认环境可用 |

## 隔离

- DB：仓库已有 fixture（conftest）优先；其次 sqlite 内存库跑真实 ORM。
- 外部调用：`monkeypatch` / `unittest.mock.patch` 只打在 I/O 边界（HTTP 客户端、SDK）。
- 时间：`freezegun` / 可注入 clock。

## 环境保真提示

动态类型下注意：mock 掉的对象可能接受任何属性访问，掩盖拼写错误类缺陷（可用 `autospec=True`）。
