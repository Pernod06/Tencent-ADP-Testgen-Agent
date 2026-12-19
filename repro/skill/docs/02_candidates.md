# 02 · 生成候选与分诊

候选来源有三条，**并集**输出，去重后进入分诊：

1. **约定偏离**：`01_contract.md` 第 4 步中，实现不满足约定的等价类。
2. **风险场景扫描**：按下表识别代码特征，逐条检查对应不变量。
3. **常规静态 review**：探针视角天然看不到的问题必须靠这一路补：注释/文档/测试描述与代码不符、前端/配置/SQL 迁移、性能退化、日志/可观测性、安全、API 兼容。⛔ 不能因为"不可测"就不报。

## 风险场景地图（语言无关）

| ID | 识别信号 | 必查不变量 | 典型缺陷 |
|---|---|---|---|
| `SCN-INPUT` | 判空、长度/范围/格式校验 | 非法输入明确报错，且**下游零调用** | 漏非正数校验、必填缺失放行 |
| `SCN-RULE` | 多条件组合、阈值 | 组合与单条件结果分别正确，阈值临界不误判 | `&&`/`||` 写反、`>`/`>=` 差一 |
| `SCN-STATE` | 状态枚举、终态守卫、哨兵错误 | 非法迁移拒绝；可重试态不被当终态；终态不可覆盖 | 临时失败被记为最终失败 |
| `SCN-ERROR` | 错误分支、事务、降级兜底 | 错误不被吞；不用 0/空值伪装成功；回滚完整 | 事务内错误吞掉返回 nil |
| `SCN-QUERY` | 查询条件、过滤器、软删/租户维度 | 条件闭合；Count 与 List 对称；列名真实存在 | 漏 `is_deleted`、未知列被静默忽略 |
| `SCN-PAGE-BATCH` | offset/limit、分批、IN 列表 | 不重叠不遗漏；`batch+1` 余数处理；空 IN 合法 | 循环变量遮蔽丢余数 |
| `SCN-ORDER` | 排序、TopN、重排 | 序列逐项正确；先排序后分页；相同键稳定 | 先分页后排序 |
| `SCN-PROPAGATION` | 连续同类型参数、上下文/租户 ID 透传、默认常量 | 下游收到的是**当前**值；同类型参数不互换 | ID 传反、默认空间替代当前空间 |
| `SCN-AUTHZ` | 按 ID 取资源后直接使用、角色判断 | 非归属者被拒绝且下游零调用 | 越权读取他人会话 |
| `SCN-ASSEMBLY` | 构造请求/结构体/更新 map、循环内构造 | 必填字段齐全且值正确；循环中**每个**请求都正确 | updates 漏字段、字段来源错配 |
| `SCN-PARSE-SERDE` | 解析、序列化、类型断言、表达式拼接 | 精确值不丢；roundtrip 无损；畸形输入不崩溃 | 大整数精度丢失、分隔符被截断 |
| `SCN-CONFIG` | 开关、默认值、clamp、多维配额、禁用资源 | 开/关两态都对；无效配置有兜底；每个维度单独限流；禁用资源拒绝 | 只限 QPM 不限 TPM |
| `SCN-SIDE-EFFECT` | 成功后上报/计费/释放/通知 | 成功时恰好调用一次，失败时不调用 | 漏计费、失败也上报 |
| `SCN-IDEMPOTENT` | 消费入口 insert、回调/重试 | 同一业务键重复 N 次 == 1 次 | 重复扣费、撞唯一键报错 |
| `SCN-SET` | 多源合并、去重 | 按业务 key 唯一，不过度去重 | 列表重复 |
| `SCN-CACHE` | 写后读、缓存 key、多域缓存 | 写后失效；key 包含全部区分维度；负缓存会过期 | 缓存串号（key 缺身份类型）、拒绝结果永久缓存 |
| `SCN-STREAM` | 事件序列、channel、SSE | 序列完整有序；终止事件必达；出错后不再发增量 | done 早于 completed |
| `SCN-GRAPH` | 递归、parent 引用、DAG | 自环/互引用不 hang；深度有上限 | 环导致死循环 |
| `SCN-CONCURRENCY` | 共享 map/变量、锁、goroutine/线程/async | 最终状态精确；竞态检测干净；锁顺序一致 | 丢更新、数据竞争 |
| `SCN-RESOURCE` | 打开/关闭、超时、上下文取消 | 所有路径释放资源；取消可传播 | 错误路径泄漏连接 |

缺陷原型（跨场景的"基因"）见 `docs/archetypes.md`，用于举一反三：发现一个后，横向扫描同 PR 中的同类代码。

## 候选记录（内部工作格式）

```
id, path, line, unit, scenario(SCN-*), archetype,
contract, contract_source, violating_class(V/I/B + 具体输入),
expected(按约定), suspected_actual, static_confidence(high|medium|low),
testability(unit|unit-with-fake|needs-real-infra|not-testable)
```

## 分诊：哪些写探针

| static_confidence | testability = unit / unit-with-fake | needs-real-infra / not-testable |
|---|---|---|
| high | 可选：预算有余才写，用来**补证据**，不影响是否输出 | 直接输出 `unverified` |
| medium | **优先写探针**，结论最可能被改变 | 输出 `unverified`，在 body 中写明前提 |
| low | 预算有余才写；探针失败可升级为输出 | 不输出 |

同等条件下按 severity 从高到低排。PR 引入的回归优先于存量问题。
