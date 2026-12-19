# Go 适配器

| 项 | 做法 |
|---|---|
| 探针文件 | 与被测文件同包：`<stem>_probe_test.go`（必须以 `_test.go` 结尾）；⛔ 不改已有 `*_test.go` |
| 测试名 | `TestProbe_<CandidateID>_<场景>`，对照组 `TestProbe_<CandidateID>_Control` |
| 单条执行 | `go test -run '^TestProbe_C3_' -count=1 -timeout 300s ./path/to/pkg/` |
| 并发 | 加 `-race`；并发用例用 `sync.WaitGroup`，断言最终值精确 |
| 预热 | `go test -count=1 -run XXX_NONE ./path/to/pkg/`（只编译不跑） |
| 工具链 | 用仓库 `go.mod` 声明的版本；不要在探针执行中切换 `GOTOOLCHAIN` |

## 隔离

- DB：先找仓库已有的测试 DB 设施（如 `sqlstore`/`db.InitTestDB` 之类的 helper、testcontainers 配置）；没有再用内存 sqlite 跑真实 DAO。
- 外部服务：优先用仓库已有 fake 或接口替身；HTTP 用 `httptest.Server`。
- 时间：可注入 clock 优先；没有时才打桩。

## 打桩（gomonkey 等）只作最后手段

需要打桩未暴露接口的函数时：
- 运行需加 `-gcflags=all=-l` 禁用内联，否则桩不生效。
- 每个用例 `Apply` 一次并 `t.Cleanup(p.Reset)`；⛔ 不用 `sync.Once`/包级变量做常驻补丁（组合运行时随机失败的头号原因）。
- macOS arm64 上稳定性较差，结果可疑时改用接口替身。

## 环境保真提示

内存 sqlite 与 MySQL/Postgres 在 `RowsAffected`（matched vs changed）、事务隔离、大小写比较、JSON 列、`ON CONFLICT` 语义上不同；wire/fx 等 DI 装配问题单测通常复现不了。命中这些语义的候选，最多 `unverified`。
