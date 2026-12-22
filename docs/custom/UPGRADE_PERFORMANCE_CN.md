# 官方升级自动化与性能验收

只对 `o87110/sub2api-custom-public` 生效。先让控制面通过独立普通 PR 进入可信 main。不得从候选分支加载有写权限的流程。正式升级、发布及生产主机维护分别授权。现有通用 Skill 保留。

## Apple 部署测试范围

- Linux 执行通用 Shell、发布和部署检查。仅在 `deploy/apple-container.sh`、`deploy/tests/apple-container-test.sh`、`deploy/tests/fixtures/bin/` 或共享 `deploy/.env.example` 变动时，在 `macos-15-intel` 运行原生测试。Linux amd64 和 arm64 发布验证保持不变。
- PR 比较 Base 与 Head，main 推送比较推送前后提交，手动 CI 比较目标与第一父提交。增删、改名和权限变动都计入。比较失败或结果缺失时阻断。`shell` 必须确认 Linux 成功，且 Apple 在命中时成功、未命中时跳过。

## 普通 PR 可信恢复

- 普通同仓 PR 若 pull_request_target 未启动，在可信 main 的 Validate Official Upgrade PR 中仅设置 validate_only=true、pr_number、expected_head_sha 和 expected_base_sha。只执行引入官方标签检查及历史报告身份验证。旧 SHA、升级分支、批准或恢复参数均拒绝。状态写入前重新读取 PR。此功能须先进入可信 main，无法自行恢复引入本功能的第一个 PR。
