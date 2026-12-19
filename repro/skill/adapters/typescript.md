# TypeScript / JavaScript 适配器

| 项 | 做法 |
|---|---|
| 探针文件 | 与被测文件同目录或仓库测试目录：`<stem>.probe.test.ts`（按仓库已有测试的位置与后缀） |
| 测试名 | `describe('probe C3: <约定>')`，对照组 `it('control: ...')` |
| 单条执行 | jest：`npx jest path/x.probe.test.ts -t 'probe C3'`；vitest：`npx vitest run path/x.probe.test.ts -t 'probe C3'` |
| 前端组件 | 用仓库已有的 Testing Library 配置渲染，断言用户可见行为（文本/角色/事件），不断言实现细节 |
| 预热 | 先确认 `node_modules` 已装且已有测试能跑；装不起来的仓库直接走 `unverified` |

## 隔离

- 网络：仓库已有 msw / fetch mock 优先。
- 时间：`jest.useFakeTimers()` / `vi.useFakeTimers()`。

## 环境保真提示

jsdom 不是真实浏览器：布局、CSS、滚动、IntersectionObserver、真实网络时序问题复现不了 → `unverified`。
