# 05 · 输出

## Schema

```json
{"comments": [
  {
    "path": "pkg/x/y.go",
    "line": 123,
    "body": "一条评论只讲一个问题。第一句写清缺陷：在什么条件下、出了什么错、后果是什么。可选：修复建议。",
    "severity": "Critical|High|Medium|Low",
    "verification": "confirmed|not_reproduced|refuted|unverified|not_applicable",
    "introduced_by_pr": "yes|no|new_code|unknown",
    "static_confidence": "high|medium|low",
    "scenario": "SCN-*",
    "contract_source": "doc|caller|pr_intent|sibling|domain|guess",
    "evidence": "confirmed/refuted/not_reproduced 必填：探针文件 + 测试名 + 关键输出行；差分结果；推翻时写明三要件各自如何满足",
    "rank": 2.7,
    "publish": true
  }
]}
```

与旧 schema 兼容：`comments` 仍是全量数组，`rank` / `publish` 都是可选字段；旧的消费方只看 `verification`，`not_reproduced` 会按"未推翻"处理。

## 两层输出约定（round3 新增）

`comments` 是**内部候选池**，不是对外发布列表。把两者混在一起是设计缺陷：skill 的目标是召回 + 证据，调用方（GitHub bot、榜单提交器、人工面板）的目标才是"发几条、发哪些"。

| 层 | 内容 | 归属 |
|---|---|---|
| 候选池 `comments` | **全量**，含 `refuted` 供审计、`not_reproduced` 供复核；只按 `rank` 排序，**不删条目** | skill 产出 |
| 发布集合 | `[c for c in comments if c.get("publish", True) and c.verification != "refuted"]` | 调用方决定 |

规则：

- **skill 不删候选**。删候选必须满足 `04_verdict.md` 的推翻三要件，且 `refuted` 仍留在候选池里供审计。
- `rank` 由 skill 按 `04_verdict.md` 第 4 节给出，只是排序启发式；`publish` 由调用方按自己的口径（每 PR 条数上限、置信度阈值、榜单策略）填充或覆盖。
- 调用方不填 `publish` 时默认全量发布（兼容旧行为）。⚠️ 在 golden-only 榜单上这会直接压垮 Precision：round3 的 C 组全发 84 条（8.4/PR）得 P 26.2% / F1 40.4%，按 rank 取 Top3/PR 则为 P 46.7% / F1 50.9%。
- 去重（A/B、多 reviewer 合并）属于发布层职责，不要把候选在 skill 内部合并掉。

## body 写法（影响人和 judge 是否能对上）

- 描述**缺陷和影响**，不是描述测试过程。"`GetX` 在身份类型不同但 ID 相同时返回另一个主体的缓存结果，导致越权读取"，而不是"探针 TestProbe_C3 失败，期望 A 得到 B"。
- 测试证据只放 `evidence`，不写进 body。
- 一条评论一个问题；同一问题不重复；不写夸奖、总结和风格类意见。
- 只报 PR 引入或暴露的问题；`introduced_by_pr=no` 只作标注，不构成删除或降级理由（见 `04_verdict.md` 第 2 节）。

## 清理

- 调用方要求不留痕时：删除所有 `*_probe_test.*`，确认工作区只剩原有改动。
- 任何注入缺陷的临时修改都必须已还原（`git status` / `git diff` 中不出现生产文件）。
