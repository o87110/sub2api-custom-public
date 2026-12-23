# 官方升级自动化与性能验收

只对 `o87110/sub2api-custom-public` 生效。先让控制面通过独立普通 PR 进入可信 main。不得从候选分支加载有写权限的流程。正式升级、发布及生产主机维护分别授权。现有通用 Skill 保留。

## 官方升级提示词

确认本机已安装专用 Skill `$sub2api-official-upgrade` 后，在本仓库的 Codex 会话中复制发送以下整段。提示词包含合并和发布授权，仅检查版本或制定计划时请勿使用。

```text
使用 $sub2api-official-upgrade，按仓库规范将 sub2api-custom-public 升级到 Wei-Shaw/sub2api 最新正式版。
先预检并核实进度。已是最新版时只核查发布状态。断点续跑前重新验证输入，仅复用可信且仍有效的结果。
同步上游，审核官方增量、二改重叠、影子来源和数据库变更，更新 Vendor 基线、差异台账及升级报告，完成回归和必需门禁。

授权本次升级所需的分支操作、提交、推送、创建与合并 PR、创建不可变标签及自动构建发布，无需重复确认。
控制面改动先单独合入可信 main。仅同仓普通 PR 的 pull_request_target 未启动时，用可信 main 的 validate_only 恢复。
不得绕过分支保护、CI 或数据库人工审核，不操作生产服务器和生产数据库。遇到待审批或其他阻断时，保留现场并说明下一步。

核实 vendor 标签指向官方提交，Custom Release 对应通过完整 CI 的准确 main SHA。
验收双架构资产、校验和、Manifest 和 GHCR 摘要，汇总版本、PR、验证结果、发布链接、耗时和剩余风险。
```

## Apple 部署测试范围

- Linux 执行通用 Shell、发布和部署检查。仅在 `deploy/apple-container.sh`、`deploy/tests/apple-container-test.sh`、`deploy/tests/fixtures/bin/` 或共享 `deploy/.env.example` 变动时，在 `macos-15-intel` 运行原生测试。Linux amd64 和 arm64 发布验证保持不变。
- PR 比较 Base 与 Head，main 推送比较推送前后提交，手动 CI 比较目标与第一父提交。增删、改名和权限变动都计入。比较失败或结果缺失时阻断。`shell` 必须确认 Linux 成功，且 Apple 在命中时成功、未命中时跳过。

## 基线与度量

历史样本及 PR、升级门禁、发布 CI、实际 Release Run ID 在 [history.tsv](../../deploy/tests/fixtures/upgrade-replay/history.tsv)。墙钟含等待、重试及必要补救。工具按同列取中位数，禁止将重叠 Job 相加。v0.2.28 最终发布包含 #323 的修复，升级合并和发布 SHA 不同。

|版本|升级 PR 合并至发布|预算 PR 至发布|升级门禁|main CI|发布构建|
|---|---|---|---|---|---|
|0.2.28|01:36:30|10:45:32|17:48|09:36|06:16|
|0.2.29|00:16:47|01:15:43|17:27|08:39|06:39|
|0.2.30|00:17:49|02:31:56|16:56|09:29|06:52|
|0.2.31|00:19:53|02:10:11|21:19|10:21|08:12|
|0.2.32|00:19:38|01:33:11|16:26|10:58|07:11|

按 GitHub 升级 PR 的 merged_at、首个预算 PR 的 created_at 分别计至 Custom Release 的 published_at。五次中位数分别为 19 分 38 秒和 2 小时 10 分 11 秒。后者涵盖合并前的准备和等待。运行时长取对应 Run 的 updated_at 减 created_at。执行 `python tools/upgrade_metrics.py` 核对基线。对齐起点后用 `--observed <同列TSV>` 对比。无预算 PR 时另记首次准备至发布的时间，不能伪造历史同口径。保留原始 Run、Attempt、排队、启动、完成、批准等待、重试和验收时间。普通无冲突组独立统计，含人工阻断的全样本同时报告。至少五次真实观察后再判断 30～45 分钟及缩短 40%～60% 的目标。

2026-12-22 Windows 单机同树抽测，原 704 条台账含薄桥从 150.63 秒至 8.24 秒。旧版和新版数据库报告清单逐字节相同，.30→.31 为 12 条（33.18→1.33 秒），.31→.32 为 0 条（9.89→0.66 秒），.32→原 Custom main 为 95 条已登记例外（34.15→0.88 秒）。本机缓存和并行负载会影响结果，远端墙钟另验。

## 执行顺序

原流程为人工查版本 → 多次获取对象 → 合并后检查数据库 → 人工整理台账与预算 → 串行升级后端 → main CI 等待整套 macOS 脚本 → 发布。

当前流程为版本和引用核对 → 分段分析与合并前数据库清单 → 候选语义移植和草案 → 人工审核 → 双重薄桥检查 → 后端分项及前端并行 → 可信最终器 → main 完整 CI（Linux 和原生 Apple 分开）→ 精确 SHA 发布 → 远端资产复核。

专用 Skill 负责按授权编排升级流程，人工审批仍由维护者完成。也可从仓库根目录直接运行以下入口。Windows 用 Git Bash 执行仓库 Shell，Python 建议加 `-B -X utf8`。

|入口（python tools/sub2api_upgrade.py）|行为与阻断条件|
|---|---|
|inspect [--tag vX.Y.Z]|核对 origin、upstream、远端 main、正式 Release、Tag OID 与 peeled SHA、Vendor 基线、工具及工作区。默认用官方 latest，排除草稿及预发布。|
|prepare --tag vX.Y.Z|仅在授权后更新 origin/main 和隔离 refs/upstream-tags，批量补缺失对象。无共同历史、基线漂移、非前向、Tag 移动一律停。|
|analyze --tag vX.Y.Z [--candidate 完整对象ID]|B 为旧 Vendor，U 为正式目标，M 为可信 main，C 为候选。比较 B→U、B→M、M→C、U→C，列出重叠、精确及同目录伴生影子来源。无 C 时不作候选结论。|
|generate --tag vX.Y.Z|在含 M、U 的持久升级分支生成私有 drafts/候选树/，包含基线、台账、例外、报告。未知分类、例外增删或 Blob、SQL 语义、逐文件摘要变化阻断。不得覆盖人工报告。|
|verify --tag vX.Y.Z|用临时 Git 目录模拟未来 Vendor 引用，验证候选树、影子映射、数据库 final、diff。原仓库无新 Tag。仍需按变更运行定向回归、升级门禁与完整 CI。|
|status、resume [--tag vX.Y.Z]|读取 git rev-parse --git-path sub2api-upgrade 下按版本保存的 state.json。原子记录输入、策略摘要、阶段、耗时及可选 --run-id。逐项匹配才可重新分析。分支、Head、C、main、Tag 或规则变化后重新准备。记录不替代审核。|
|accept --release vX.Y.Z-custom.N --sha 完整发布SHA|取得对应本地不可变 Custom Tag 和准确 main 后只读执行。需 gh、jq、oras、sha256sum、unzip。核对正式 Release、Tag、Notes、Manifest、资产集合与字节、双架构 checksums 和 GHCR 多架构索引与单架构 Digest。|

允许累计的前提是每个中间正式版本均可解析、前向连续且无跨系列、工具链、控制面和数据库风险。远端 check-range 逐段复核；中途出现又被撤销的迁移仍需拆分。影子源即便自动合并也需语义移植审查。冲突保留现场，resolve 后重新计算四树。同步报告区分 unchanged、review_required、pending_candidate 和 analysis_failed。数据库审批必须绑定最终 Head、官方 Tag、旧基线及规范化指纹；例外重绑也要评审。仅重绑时 semantic_changes=false，exceptions_changed=true，仍须人工批准。指纹按 C 排序合并两侧语义清单，有重绑时再追加一行 exceptions、制表符、例外表最终 Blob 与换行。副本验证、备份和回退方案缺一不可。

草案仅机械填充已有决策和当次报告。审核并取用后，在最终候选树重新核对 Blob。报告补充人工内容后可重新 generate，保留五项身份一致的已有报告，按新 Blob 再取用台账。既有同步报告身份过期须先人工核对、修订。缺失源记 @absent，台账自身保留 @self。禁止依据生成成功宣称门禁通过。本地按影响执行 Go、Vitest、Wire、部署测试。远端保留 Unit、登记的 Integration、正式构建、Wire、增量 Lint、runtime、前端及适用的 Release 预构建。全部必需 Job 成功才允许汇总成功。

普通 PR 的完整模式由独立 Unit、登记的 Integration、Wire 与构建、前端和 Lint 任务各执行一次。只有快速模式且对应代码发生变动时才运行定向后端或前端任务。汇总拒绝缺失的分类和需要运行却被跳过的定向任务。官方升级 PR 继续交由可信升级门禁执行完整检查。

## 恢复与保守启用

- 本地 Skill 执行前先检查线上 main、远程跟踪引用及本地工具的一致性。首次合入前会拒绝启动。
- 普通同仓 PR 若 pull_request_target 未启动，在可信 main 的 Validate Official Upgrade PR 中仅设置 validate_only=true、pr_number、expected_head_sha 和 expected_base_sha。只执行引入官方标签检查及历史报告身份验证。旧 SHA、升级分支、批准或恢复参数均拒绝。状态写入前重新读取 PR。此功能须先进入可信 main，无法自行恢复引入本功能的第一个 PR。
- Apple 原生测试命中上述路径时必须成功。用 `python tools/upgrade_metrics.py --apple-run RUN_ID --sha SHA` 判断，只有第一次尝试、零步骤、明确托管容量错误、可信 main 未移动且已授权才可加 `--retry-apple`。任务标为 cancelled 时也必须有明确的未分配执行器错误，且无执行器、无步骤。仅有排队提示、被新任务替代、人工取消、测试超时或未知错误均不重试。若重跑缺少唯一成功的 boundaries 或 Full validation，重新走完整 CI。
- 薄桥快照只供观察。登记绑定官方与 Custom 提交、双侧 Blob、路径、契约、预算、有序差异和三行上下文、所属函数、调用及控制流。移位相同也要审查。继续执行原预算及结构门禁，再按合并后第一父提交复核。新预算、工具链或规则变化先走控制面 PR。历史回放和至少一次真实观察后才可另行评审启用复用。
- 最终器记录同一 SHA 上已有 CI、Security Scan、Publish，保留原显式调度。Security Scan 独立如实报告。自动去重须另行评审可信事件与并发竞争。Release 等待与预检使用共同解析器，选最新主线 Run 及 Attempt，核准唯一成功门禁，再读一次排除漂移。前端产物保留精确来源和 Digest 校验。正式 Go 缓存关闭，Buildx 只加速。
- 仅在受信 Linux、准确干净 main、已核实前端产物环境运行 `bash deploy/tests/upgrade-go-cache-experiment.sh`。每架构五组冷暖对比，固定日期、版本、提交，独立临时目录且不上传。相同输入二进制必须一致，至少节省 20% 且来源隔离、工具链与依赖失效策略另审后方可考虑正式启用。
- 本地回放用 `bash deploy/tests/upgrade-replay-test.sh`，需历史 Vendor 与合并对象。另执行生成器、Python、Go、Actions、上游同步、发布及候选树测试。回放读取历史树，不触发真实 PR、CI、Tag 或发布。
- 推行次序建议为普通 PR 恢复与身份隔离 → 分析、生成、数据库和台账 → 升级门禁并行 → 发布解析与验收。每组单独校验台账并进入可信 main。数据库命令在 backend 下，属于既有自动发布输入。合入前按可能触发新版本安排发布窗口，不得关闭门禁。异常时停止新调度，保留原始证据，经新控制面 PR 回退对应变更。已经发布的 Tag 及资产禁止覆盖，只能只读复核或按原不可变 Tag 处理未完成阶段。主机安装和业务验证单列。
