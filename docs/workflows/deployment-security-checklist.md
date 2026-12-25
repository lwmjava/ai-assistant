# 部署安全开关决策清单

> 适用：单实例试点与正式部署前的安全配置评审。代码默认值保持不变，启用是部署决策。
> 关联：`.env.example` 安全段、ADR-0024（资源级 ACL）、ADR-0030（审批）。

## 1. 开关与决策

| 开关 | 代码默认 | 试点建议 | 前提与影响 |
|---|---|---|---|
| `SECURITY_ENABLED` | true | 保持开启 | 输入/输出安全总开关 |
| `SECURITY_INJECTION_DETECTION` | true | 保持开启 | 注入检测，告警落日志 |
| `SECURITY_BLOCK_ON_INJECTION` | false | **开启** | 开启后命中注入的输入返回 403；误报会阻断正常用户，需观察告警日志调阈值（`SECURITY_INJECTION_THRESHOLD`，默认 0.5） |
| `SECURITY_RATE_LIMIT` | false | **开启** | 进程内令牌桶（`SECURITY_RATE_LIMIT_RATE`/`_CAPACITY`，默认 60/60）；超限 429 + Retry-After，对话页显示倒计时。**仅单进程有效**，多副本不共享计数 |
| `RAG_RESOURCE_ACL_ENABLED` | false | 暂不开启 | 开启后缺授权主体即拒绝检索；**必须先完成文档分类与显式授权**（ADR-0024），否则存量知识库不可检索 |
| `RAG_EFFECTIVE_DATE_FILTER` | true | 保持开启 | 生效日过滤，官方评测通过后已是生产默认 |
| `MCP_ENABLED` / `WORKFLOW_ENABLED` / `EVOLUTION_ENABLED` | false | 按需逐项验收后开启 | 启用前逐服务器/逐工作流验收 |

## 2. 启用步骤

1. 在部署 env 文件设置上表「试点建议」列的值。
2. **重启进程**：限流器为进程单例并缓存配置，热改不生效。
3. 验证：
   - 限流：`pytest tests/test_rate_limit_retry.py tests/test_p0_regression.py -k rate`
   - 注入阻断：`pytest tests/test_sec_007_injection_block.py`
   - ACL（启用后）：`pytest tests/test_rag_resource_acl_read_chain.py tests/test_rag_resource_acl.py`
4. 观察期：关注注入告警日志与 429 比例，误报高时先调阈值再考虑回退阻断。

## 3. 回退

- 任一开关改回 false 并重启即回退；无数据迁移。
- ACL 回退关闭后恢复租户共享检索；已写入的授权记录保留，不删除。

## 4. 边界声明

- 限流与在线计数单进程有效；多副本需共享计数（未实现）。
- 注入阻断不替代输出侧过滤与不可信围栏。
- 本清单不改变代码默认值；生产默认值变更须另走配置评审。
