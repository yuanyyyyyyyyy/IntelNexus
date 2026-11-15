<!-- PR 描述：单人项目也走 PR，这份描述就是你的 Code Review 记录 -->

## 改了什么
<一两句说清变更内容，列出关键文件>

## 为什么
<对应哪份 spec / 哪个 bug / 哪条审计发现>

## 怎么验证的
- 新增/修改测试：<test 文件名>
- 本地运行：`pytest -q` 结果：<N passed>
- arch gate：`pytest tests/test_arch_gate.py -q` 通过

## AI 交叉审查意见（如有）
<把其他 Agent 的审查结论贴在这里：提了什么问题、采纳了哪条、拒绝了哪条及理由>

## 自查清单
- [ ] 没有模块级读 env / 代理嗅探 / 裸 except（arch gate 三规则）
- [ ] 依赖方向符合 CODING_STANDARDS 第 1 节（没有 ui→core 反向 import 之类）
- [ ] 行为变更带测试，文档（README/USER_GUIDE）同步更新
- [ ] 没有顺手改无关文件（diff 只含本 PR 目的）
