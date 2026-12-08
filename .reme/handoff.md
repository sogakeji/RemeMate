# Current handoff

> 新增 2026-12-08：分支 `feature/learning-loop-v2`（自 `feature/experimental-mcp@c9a672b`）已本地提交，未推送、未部署、无迁移。
> 内容：首页动力条（连续天数/每日目标/待复习）、复习卡一键翻面+快捷键+间隔预告+阅读原句出处、完成页下一步、
> easy 毕业奖励（4 天/10 天）、设置页每日目标、阅读器「立即学习」+ 原句朗读/慢速/跟读、统计页连续与记住率；
> 修复复习卡释义为空时渲染「None」。计划与发现：[learning-loop-v2](../docs/plans/2026-12-08-learning-loop-v2.md)。
> onlytest 全量通过；合并顺序：先合 PR #2（MCP）到 master，再把本分支变基/合入。以下为 MCP 分支原交接，仍有效。

> handoff@feature/experimental-mcp · phase: 实验性单用户 MCP 已部署并启用，等待合并 master · checked: 2026-11-29

- 用户已批准实现、部署到 Tencent-old、启用自己的账号，并按验收建议收尾合并。
- 功能分支 `feature/experimental-mcp` 已推送，PR #2 已开。生产 `/srv/rememate` 在部署时 fast-forward 到 `838938b`；其后的 commit 只改测试 runner 和 GitHub Actions，未再次部署。
- MCP 入口是现有 Flask 应用里的 `POST /mcp`。生产 `.env` 已设置 `MCP_API_TOKEN` 与 `MCP_USER_EMAIL=shinypig88@gmail.com`，`get_profile` 返回 user id 4。token 不进入 Git、文档或聊天记录。
- 部署前备份：`/home/ubuntu/rememate-backups/deploy-20261129T0014Z-9d74b36-to-838938b`，含数据库 dump 与部署前 Git bundle，sha256 已核验。没有 migration；数据库保持 `e9f0a1b2c3d4`。
- 部署后验证：服务 active，本机 8891 与公网首页 200，启用前 `/mcp` 为 404，启用后 `get_profile` 成功。
- GitHub Actions `isolated-tests` 在 `8046d78` 全绿：migration、Asia/Shanghai 过期检查和全量测试通过。修复是测试 URL 明确使用已安装的 psycopg2，并为 runner 安装 tzdata。
- 已接受但不修改的残留风险：并发 `add_words` 可能给同一个已有词追加重复释义；停用时 PUT/DELETE/PATCH 会暴露路由存在。见规格第 7 节。
- 不要从旧的 `master@9d74b36` 直接做生产热修。先合并本分支，否则生产上的 MCP 会被覆盖。
- 下一动作：合并 PR #2 到 master，然后确认生产 HEAD 与 master 的差异只来自未再次部署的 CI 修复。不在本步改 token、加 OAuth、加工具或开始 D03。
- 当前计划：[experimental MCP](../docs/plans/2026-11-28-experimental-mcp.md)
- 历史 SEO S01：[SEO S01](../docs/plans/2026-09-12-seo-growth-v2-audit.md)
- 历史 D02：[D02](../docs/plans/2026-09-06-d02-learning-observation.md)
- 产品待办：[BACKLOG](../docs/BACKLOG.md)
- 历史详细交接（截至 D02）：[HANDOFF](../docs/HANDOFF.md)
- 状态快照：[state.yaml](./state.yaml)
