# Java / Kotlin 适配器

| 项 | 做法 |
|---|---|
| 探针文件 | 与被测类同包的测试源集：`<Class>ProbeTest.java` |
| 测试名 | `probe_C3_<场景>()`，对照组 `probe_C3_control()` |
| 单条执行 | Maven：`mvn -q -Dtest='<Class>ProbeTest' -DfailIfNoTests=false -Dsurefire.failIfNoSpecifiedTests=false test -pl <module>`；Gradle：`./gradlew :<module>:test --tests '<pkg>.<Class>ProbeTest'` |
| 并发 | `ExecutorService` + `CountDownLatch` 同时放行，断言最终值精确 |

## 隔离

- DB：仓库已有 testcontainers / H2 配置优先（H2 与生产方言差异见下）。
- 外部调用：Mockito 只打在客户端接口；Spring 项目优先切片测试而不是整个上下文。

## 环境保真提示

H2 兼容模式不等于 MySQL/Postgres；Spring 事务代理、AOP 切面在直接 new 对象时不生效 → 涉及这些语义的候选最多 `unverified`。
