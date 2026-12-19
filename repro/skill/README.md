# contract-testgen-skills

从行为约定出发生成单元测试：推导约定、定位触发条件、写最小探针，再用修复前后差分验证。主入口是**已知问题复现**（产出可提交的回归测试补丁），次入口是**动态代码评审**（产出带证据等级的评审结论）。入口见 [SKILL.md](SKILL.md)。已知 issue 的流程见 [已知问题复现](docs/06-已知问题复现.md)。

## 为什么要单独做

原 skill 的目标是交付测试资产（design/test-path 文档、命名规范、19 项门禁、变异杀率 ≥80%、批次编排、报告）。在 Martian Code Review Bench 的 round1 实验中，把它直接用于 review 暴露了三个问题：

1. 测试结果被当成二值判决：测试通过就推翻候选，导致 3 条真实问题被删（F1：A 58.0% → B 50.0%）。
2. 只覆盖 Go，而且单测看不到文档/前端/性能类问题。
3. 大量与找 bug 无关的规则和产物消耗上下文和时间（B 比 A 慢约 60%）。

## 保留了什么（原 skill → 本 skill）

| 原 skill | 本 skill | 变化 |
|---|---|---|
| 防代偏第一原则、G20 两步法 | `docs/01_contract.md` | 保留；新增"约定来源"标注 |
| G10 价值判断 | `docs/01_contract.md` 第 1 节 | 压缩为一张表 |
| G05 场景地图（SCN-*） | `docs/02_candidates.md` | 去掉 Go/ADP 专有写法，补 `SCN-RESOURCE`，缓存场景补"key 缺维度/负缓存" |
| G30 原型 + cases C001~C035 | `docs/archetypes.md` | 归纳为 25 条语言无关原型，每条带"抓住它的种子/断言" |
| G41~G44 示例、03 codegen 的断言/mock 下沉规则 | `docs/03_probe.md` + `adapters/` | 保留断言强度与隔离边界原则；gomonkey 规则缩成 Go 适配器里的几条 |
| 04 变异测试 | `docs/04_verdict.md` 推翻三要件第 3 条 | 用途改变：不再给测试打分，只用来证明"通过的探针有资格推翻候选" |
| G42 种子安全 | `docs/03_probe.md` 第 4 节 | 保留 |

## 去掉了什么

- design / test-path 文档、产物路径与命名规范、bug 记录文件
- verify / score / report / execute 脚本与 C1~C19 门禁、追溯链
- 用例数量下限（P≥1/E≥2/F≥2）、杀率 ≥80%、覆盖率
- 批次编排（plan_batches / run_loop / looper）、M-CONTEXT、触发点重读表
- ADP 业务专名（bizID/corpID、TAPD 案例、kb 领域算子）

## 新增了什么

- **证据分级**：`confirmed / not_reproduced / refuted / unverified / not_applicable`；测试通过默认是 `not_reproduced`（保留），推翻要满足三要件。
- **base/head 差分**：`scripts/differential.py` 判断缺陷是否由 PR 引入。
- **分诊**：探针预算优先给"中等把握 + 可测试"的候选。
- **静态补充通道**：不可测的问题照常输出，不因为没有测试就丢掉。
- **排序分**：替代按条数截断。
- **多语言适配器**：Go / Python / TS-JS / Java。

## 评测与复现

Martian Code Review Bench 评测代码评审评论，见仓库根目录的 [Martian 实验](../benchmark/README.md)。[SWT-Bench Verified](benchmark/swt-bench/README.md) 评测本 skill 生成的 Python 探针能否复现 issue。

## 目录

```
SKILL.md              PR 评审与已知问题复现入口
docs/01_contract.md   评审单元、约定、等价类
docs/02_candidates.md 候选来源、风险场景地图、分诊
docs/archetypes.md    缺陷原型库
docs/03_probe.md      探针写法、断言强度、隔离、种子安全
docs/04_verdict.md    证据分级、差分、推翻三要件、排序
docs/05_report.md     输出 schema 与 body 写法
docs/06-已知问题复现.md  定位、探针、候选修复与差分验证
adapters/*.md         各语言命令与环境保真提示
scripts/differential.py  base/head 差分执行
benchmark/swt-bench/     Verified 测试补丁生成和官方评测入口
```
