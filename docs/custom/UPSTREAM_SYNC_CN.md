# 同步官方版本与升级门禁

## 1. 目标

公开仓库只同步 `Wei-Shaw/sub2api` 的正式 `vX.Y.Z` Tag，不直接跟随官方远程尚未
发布的 `upstream/main`。升级必须保持二改功能、数据库安全、可复现分支和完整
审查证据。

## 2. 引用与分支

| 引用 | 含义 |
| --- | --- |
| `main` | 当前公开二改主线 |
| `upstream/main` | 官方远程尚未审核的最新主线，不作为当前基线 |
| `origin/upstream/main` | 本仓库最近完成审查的官方镜像提交 |
| `refs/upstream-tags/v*` | 从官方仓库获取的隔离 Tag |
| `vendor-X.Y.Z` | 已合入 `main` 的官方基线 |
| `upgrade/vX.Y.Z` | 持久升级分支 |

官方 Tag 和本仓库 Tag 必须保存在不同引用命名空间，不能使用同名本地 Tag 推断
官方来源。

## 3. 启用方式

定时检测默认关闭。完成公开迁移、分支保护和首次手动升级验证后，在仓库变量中设置：

```text
UPSTREAM_SYNC_ENABLED=true
```

未设置时仍可手动运行 `upstream-sync.yml`。

## 4. 检测与准备

同步 Workflow 应：

1. 从 `Wei-Shaw/sub2api` 获取正式 Tag 到隔离引用。
2. 确定当前可达的最新 `vendor-*`。
3. 比较新官方版本和当前二改 Tree。
4. 检查 `.github/upstream-shadowed-sources.tsv`。
5. 用 `.github/custom-thin-bridge-contract.tsv` 复核全部薄桥类型、精确增删预算和
   Custom 目标；不得仅凭差异台账登记判断职责合规。
6. 识别保护路径、数据库 Migration 和 Schema 变化。
7. 创建或复用 `upgrade/vX.Y.Z`。
8. 保留已有升级现场，不重置、不强推。
9. 创建以 `main` 为 Base 的升级 PR。
10. 从受信任 `main` 调度准确 PR Head SHA 的升级门禁。

## 5. 影子来源和保护路径

二改已从部分官方路径迁到 `backend/internal/custom` 与 `frontend/src/custom`。升级时
必须检查官方影子来源是否发生变化，不能直接把新官方实现覆盖到 Custom 目标。

保护范围至少包括：

- `.github/workflows/`；
- `.github/custom-*` 与影子映射；
- `tools/validate_custom_thin_bridges.py` 及其失败夹具；
- `backend/internal/custom/`；
- `frontend/src/custom/`；
- `deploy/release/`；
- 更新、runtime 与发布薄桥接；
- 数据库边界工具和例外表。

## 6. 数据库门禁

以下变化必须人工评审：

- 新增、删除或重排 Migration；
- Ent Schema、生成 Schema 或数据库初始化语义变化；
- 表、列、索引、约束、默认值和数据回填变化；
- 可能影响回退或滚动升级兼容性的代码；
- 对 `.github/custom-database-exceptions.tsv` 的修改。

评审记录必须说明前向迁移、旧版本兼容、备份、回滚和验证方法。没有结论时不得
自动合并或发布。

## 7. PR 权限边界

`pull_request_target` 只用于从默认分支执行可信 Workflow。候选代码视为不可信：

- 只使用 `contents: read`；
- 不注入 Secrets；
- 不授予 Package、Release 或部署写权限；
- 不从 PR 修改后的 Workflow 获取执行步骤；
- 最终写操作只允许受信任 `main` 的 `workflow_dispatch`；
- 写操作前重新验证 PR 状态、Base、Head SHA、检查结果和祖先关系。

## 8. 完整门禁

升级 PR 至少运行：

- 冲突与保护路径检查；
- 差异台账和 Candidate Tree；
- 全量薄桥契约、精确增删预算和禁止高风险业务符号回流断言；
- `delegate/view` 未登记新函数、改名循环、普通条件分支、Watcher、重试、协调流程和
  无控制流多步骤函数检查，以及精确到路径、所属函数或模板事件位置、完整控制语句和
  新增执行目标/次数的允许结构；
- 影子来源映射检查；
- 数据库语义门禁；
- 后端 Unit、Integration 和生产构建（由可信升级门禁执行一次）；
- Wire 生成一致性；
- 前端 Typecheck、Custom Vitest 和生产构建（由可信升级门禁执行一次）；
- GoReleaser 校验和 Release 预构建；
- Action Pin、权限和 Actionlint。

普通 CI 与升级专用门禁分工如下：

- 只有名称精确匹配 `upgrade/vX.Y.Z` 的分支才把最终态差异台账和数据库边界检查
  交给受信任升级门禁；普通分支仍按当前 `vendor-*` 基线执行这两项检查。
- 升级分支的普通 CI 只执行快速结构检查；完整后端、前端和适用 Release 预构建由
  可信升级门禁执行一次，避免双轨重复测试。
- 普通 CI 与升级专用门禁的后端 Lint 都加载
  `.github/custom-upstream-baseline.env`，验证可信基线是当前 Head 的祖先，并使用
  `--new-from-rev "$CUSTOM_UPSTREAM_BASE_COMMIT"` 只阻断基线后的新增问题；基线中
  已存在的官方继承 Lint 问题只记录，不通过修改官方源码来消除。
- 后端 Unit、Integration、Wire 生成一致性、前端完整检查和 Release 预构建仍是
  全量硬门禁，不受增量 Lint 范围影响。
- 升级 PR 必须把 `.github/custom-upstream-baseline.env` 精确滚动到目标
  `vendor-X.Y.Z^{commit}`，同步重建 `.github/custom-upstream-delta.tsv`，并按新
  基线更新 `.github/custom-database-exceptions.tsv` 的只读语义指纹。受信任升级
  门禁只允许这三个滚动文件作为控制面例外，验证目标 Tag、官方 Commit、Candidate
  Tree、每个 Blob 和最终数据库边界后才允许合并；其他工作流、发布脚本和控制面
  修改仍须先独立合入 `main`。
- 数据库审批始终绑定升级前 `main` 中的受信任基线。候选分支的新基线只用于验证
  合并后状态，不能缩小本次官方数据库差异或复用旧 Head 的审批。
- Branch Protection 除普通 CI 检查外，还必须要求
  `Required upgrade validation`。该状态由受信任 `main` Workflow 绑定准确 PR Head
  SHA 发布，升级所需的差异台账、影子来源、保护路径和数据库批准均成功后才为
  `success`。
- Security Scan 保持独立报告，不配置为 Required Check。

普通升级 PR 不再因标签变化触发验证，也不重复执行普通 CI 的完整后端、前端和 Lint。
Release preflight 仅在 Dockerfile、GoReleaser、Release 脚本、Go 依赖、前端依赖或服务
版本文件变化时启动；其他升级仍由同一次可信升级门禁完成边界、后端和前端验证。
上游定时检查默认每 6 小时一次，手工调度仍可用于即时检查和失败重试。

## 9. 合并与收尾

门禁通过并完成必要人工批准后：

1. 合并升级 PR 到 `main`。
2. 重新确认合并后的提交包含准确官方 Commit。
3. 将官方 Commit 更新到 `refs/heads/upstream/main`。
4. 创建或验证 `vendor-X.Y.Z` 指向同一官方 Commit。
5. 从受信任 `main` 调度准确合并 SHA 的 CI 与 Security Scan。
6. CI 成功后才允许发布 `vX.Y.Z-custom.1`。

`refs/heads/upstream/main` 与 `vendor-*` 的更新必须由同一次受控收尾负责。官方
Commit 可能包含 Workflow 文件变化，临时 `GITHUB_TOKEN` 不通过 Git Push 上传这类
对象；最终器应在确认对象已经随已合并 PR 进入仓库后，使用 Git Database API 先做
镜像分支的非强制快进，再创建指向同一 Commit 的不可移动注释 Tag，并重新抓取验证
分支、Tag 类型和 peeled Commit。任何一步失败都不得移动已有 Tag。

若希望这类升级也全自动收尾，可配置 Repository Secret
`UPGRADE_FINALIZER_TOKEN`，其权限只用于更新包含 Workflow 变化的受控引用。Secret
仅注入从受信任 `main` 手动调度、且全部候选门禁已成功的最终器，不进入候选代码、
构建、测试或发布 Job。未配置时，最终器必须在合并前识别 Workflow 差异并失败关闭；
维护者可在门禁证据仍精确绑定时通过本机受信任 SSH 恢复引用，再运行显式恢复模式。

若 PR 已合并但上述引用或精确 SHA 调度未完成，只允许从受信任 `main` 显式启用
`resume_finalization`。恢复任务必须重新绑定原 PR 的 base SHA、Head SHA 和 merge SHA，
确认三者仍在当前 `main` 历史中，重跑同一候选门禁，并仅补齐缺失引用或调度。镜像已
快进但 Tag 尚未创建、或 Tag 已正确创建但后续调度失败，均按相同验证规则恢复；不同
目标或轻量 `vendor-*` Tag 必须失败关闭。

创建新的 `vendor-*` Tag 前，最终器必须读取仓库 `release.yml` 的当前状态。若其处于
active，先通过 Actions API 临时停用，再创建注释 Tag，并在成功路径和异常退出路径
恢复原状态。原因是官方 Workflow 的 `v*` 模式也会匹配 `vendor-*`，而 Tag 事件读取
的是 Tag 所指官方 Commit 中的 Workflow；仅收紧 `main` 上的 Custom Tag 模式不能阻止
该官方 Release 误触发。原本已停用的 Workflow 不得被最终器擅自启用。创建 Tag 后
必须等待事件收敛再恢复 Workflow，并短时轮询同 `vendor-*`、同官方 Commit 的 Push
Release；若仍因竞态出现，先取消运行再失败关闭，只允许通过精确最终器恢复继续。

## 10. 阻断恢复

官方 v0.2.24 升级合并后 `main` CI 补录两项：`backend/internal/server/routes/gateway.go`
相对新基线的 `+47/-0` 薄桥预算 override（升级门禁按机械合并树跳过该 auto-merge 文件，
合并后 boundaries 按候选树重算），以及 `admin_service_create_user_test.go` 进入
sync/gate 保护模式与 CODEOWNERS（该官方测试因 25 参数签名适配成为二改保留差异）。
补录不修改业务实现、结构校验或历史预算；生产发布等待补录后的准确 `main` 提交通过
CI，已有 Vendor Tag 不移动。

官方 v0.2.34（73c6954c498473e98a166d2143d5653dae8458d3）按合并树核对并登记 47 项非默认预算，
增删数沿用上版。仅对该提交的 no_account_error.go 登记 Gin 请求判空和共享上下文函数
classifyNoAccountErrorWithContext 的三处分支及一次 MarkOpsClientBusinessLimited 调用，
使显式上下文和 Gin 路径共用本地策略拒绝与模型不存在的归因。历史规则和默认预算保持不变。
迁移 255 和违规计数 SQL 在升级 PR 中按最终候选单独审核。

官方 v0.2.33（efc24fdc0bc22376cb0c5652960c4637269155b9）沿用经合并树复核的 46 项非默认预算。
预登记 content_moderation_openai_safety.go 的委托桥、影子映射和保护路径，旧基线要求
官方 Blob 完全一致。新基线仅允许 +2/-2，读取用户有效阈值并接收处罚后的通知配置。
按该提交和所属函数登记一次用户配置解析，以及原始 Chat Completions 最终推理强度
限制新增的一次官方拒绝响应。默认规则与历史预算不变。控制面不含业务和数据库修改。
升级候选的违规计数查询变化、迁移 254 和例外指纹须另行人工复核。

官方 v0.2.32 的薄桥预算按官方提交
`998890b2d8841464191cea06a297b27d39adb2f6` 登记。对照 v0.2.31 二改主线与 v0.2.32 正式版
的合并树，46 个偏离默认值的薄桥逐项复核后与上版增删数相同。涉及的组合分组
错误响应、模型目录、工具清理及上游模型记录均保留官方增量。先在独立 PR 中登记
新提交的准确预算，保持历史预算、校验规则及影子映射不变。

官方 v0.2.31 的薄桥预算按官方提交
`eb78a3370021d777dba47b3c5774e8165c49eea3` 精确登记 46 个非默认预算的薄桥：41 个数值与
v0.2.30 相同；`admin_group.go` 为 `+158/-88`、`api_key_auth_cache_impl.go` 为 `+17/-2`、
`subscription_service.go` 为 `+193/-32`，随官方增量与冲突解决变化；`backend/cmd/server/wire.go`
（`+33/-3`）因官方为应用新增蓝绿生命周期的 Wire 接线而偏离默认预算，
`gateway_scheduling.go`（`+44/-1`）因官方把选号结果提为局部变量而少计一行删除，两者首次登记。
按合并后 `main` 的方式逐行驱动校验器，官方提交不需要新的基线专属调用规则；默认登记表、旧基线、
校验器代码与其单测均未改。官方新增的 `AppSidebar.channels.spec.ts` 因二改侧边栏渲染二改更新器
徽标而需要一个组件桩，该路径先进入 sync/gate 保护模式与 CODEOWNERS。预算、登记与保护模式先
独立合入可信 `main`，升级 PR 再合入该提交。

官方 v0.2.30 的薄桥预算按官方提交
`bbdd6de93857a7c3c1a678488f9a963ba4406896` 精确登记 44 个非默认预算的薄桥：41 个数值与
v0.2.29 相同，`openai_gateway_handler.go` 为 `+131/-53`、`openai_gateway_forward.go` 为
`+8/-0`、`gateway_handler_responses.go` 为 `+5/-0`，随本次三处薄桥改动变化；
`openai_chat_completions.go` 与 `openai_embeddings.go` 回到默认预算。三处改动均由官方增量
与二改的交叉暴露：其一，官方 v0.2.1 的“按渠道映射后的模型选号”修复（`5e4958c88`）在二改
v0.2.1 升级解决冲突时于三条 HTTP 路径被留成按客户端原始模型选号，仅 WebSocket 路径带入，
官方 v0.2.30 新增的 HTTP 渠道别名用例因此失败，候选恢复官方选号参数而不修改官方测试；
其二，官方新增的 Codex `video_read` 桥接在 `Forward` 入口先于既有二改最终模型守卫分流，
候选在同一入口补该守卫并新增回归测试 `custom_codex_video_read_access_test.go`；其三，官方
在 Anthropic 平台 `/v1/responses` 取得并发名额之后新增一次 `requestCtx = c.Request.Context()`，
二改在渠道映射绑定后的同一赋值因中间没有读取而成为无效赋值，升级门禁的 Lint 以
`ineffassign` 阻断，候选删除这条已被官方覆盖的赋值，行为不变。校验器只为该提交登记 1 条
基线专属调用规则（守卫解析实际发送模型的 3 个调用），默认登记表与旧基线不变；回归测试
路径先进入 sync/gate 保护模式与 CODEOWNERS。官方本次未改工作流、Go 工具链与依赖。
预算、登记与保护模式先独立合入可信 `main`，升级 PR 再合入该提交。

官方 v0.2.29 的薄桥预算按官方提交
`b0d97176144fddc6e860a011bb43e10397650165` 精确登记 44 个非默认预算的薄桥，数值与 v0.2.28
逐一相同：官方增量只改动 `openai_gateway_handler.go` 等 6 个薄桥的非二改区域和
`frontend/src/types/index.ts`，没有改变任何二改接入的增删行。候选相对受信任 `main` 未在
薄桥中新增二改调用或控制流；校验器只为该提交登记 1 条基线专属调用规则——官方在 raw
Chat Completions 转发函数里为 GPT-6.3 持久推理上限新增的一次策略拒绝响应
（`writeChatCompletionsError`）。二改基线在同一函数里对同一被调函数的次数更多，多重集合
差分无法把这一处官方调用归入官方增量，合并后的 `main` CI 会把它判为未批准调用而阻断
发布；默认登记表与旧基线不变，单测钉住这条规则的范围。
官方把 Go 升级到 1.27.5：`backend/go.mod` 的 go 指令与 `.github/custom-tool-versions.env`
的版本、下载地址和 Linux amd64 校验和经同一控制面 PR 先行对齐，校验和取自 Go 官方下载
元数据并与实际归档核对一致；v0.2.22 起登记的 1.27.4 校验和与归档不符，一并由新值取代。
三个工作流的版本校验自 v0.2.22 起由 `verify-go-toolchain.sh` 统一执行，官方对硬编码
版本行的调整不移植，升级分支的工作流定义与受信任 `main` 逐字节一致。预算与工具链均先
独立合入可信 `main`，升级 PR 再合入该提交。

官方 v0.2.28 的薄桥预算按官方提交
`aa5d53fe81509314f371d53e3b3aa6495ac88b00` 精确登记 44 个非默认预算的薄桥：36 个数值与
v0.2.27 相同，8 个随官方增量和评审过的冲突解决变化。校验器只为该提交登记 4 个薄桥的
基线专属规则——二改 Gemini 最终模型守卫随官方改名归属 `forwardClaudeBodyAsOpenAI`、
无可用账号诊断的缓存键并入二改请求访问键、Codex 本地回退清单的策略守卫——默认登记表
与旧基线不变。官方对 `cla.yml` 触发条件的调整经同一控制面 PR 先行合入，使升级分支的
工作流定义与受信任 `main` 保持一致；三个官方 ClaudeCodeOnly 降级用例因夹具需要二改
最低余额 loader 进入 sync/gate 保护模式与 CODEOWNERS。预算、登记与工作流均先独立合入
可信 `main`，升级 PR 再合入该提交。

官方 v0.2.28 合并后 `main` CI 补录一项：新增的 Codex 回退清单回归用例
`backend/internal/handler/custom_codex_models_fallback_test.go` 进入 sync/gate 保护模式与
CODEOWNERS。`deploy/tests/upstream-sync-safety-test.sh` 在 `upgrade/*` 分支上只按
`origin/main` 反查测试覆盖，升级分支新增的非 custom 目录测试要到合并后才被检查，因此
升级前应在普通分支名下用同一提交再跑一遍。补录不修改业务实现；生产发布等待补录后的
准确 `main` 提交通过 CI，已有 Vendor Tag 不移动。

官方 v0.2.24 的薄桥预算按官方提交
`5c2982a81b46e2142d0143d2f83c1ce9c4da1d24` 精确登记 `gateway_handler.go` 的语义移植
预算 `+22/-15`：官方 Anthropic 长上下文模型扩展整体并入二改 nil 防御外壳后，相对新
Vendor 基线的增删行数偏离默认 `+8/-1`。预算登记先于升级 PR 独立合入可信 `main`，
升级分支再合入该提交；不修改业务实现、结构校验、影子映射或历史预算。合并后
`main` CI 按新 Vendor 基线验证该 override 后方可发布。

官方 v0.2.23 的薄桥契约按官方提交
`5af9afb588c4b014b3df9db7d4073af1f8ae01b6` 精确登记 42 个行数与默认预算不符的既有薄桥。
升级门禁以预期合并树检查语义移植；合并后 `main` CI 仍须按新 Vendor 基线验证准确增删行数。
升级前应额外对照新 Vendor 和候选树，核对所有已登记薄桥的准确预算，避免升级门禁通过后
合并提交仍被 `boundaries` 阻断。预算补录应独立审核，不修改业务、结构校验、影子映射或历史预算；
生产发布必须等待补录后的准确 `main` 提交通过 CI，已有 Vendor Tag 不移动。

官方 v0.2.22 的薄桥预算按官方提交
`b0fa9f3e6eeab1968a53e1289b69daa4bb40ca2b` 精确登记。新增覆盖值只描述已审核候选树
相对该版本的既有 Custom 接入差异；保留历史版本预算、默认预算及所有结构检查。
审核包括新增 Ultra Fast 分组字段、认证快照 v28、批量扣费复用周期用量事务钩子、
Wire 关停生命周期，以及官方变化影响的 DTO、模型过滤、支付和页面薄接入点。
控制面预算必须先独立通过 PR 合入可信 `main`，升级 PR 再合入该提交并重新绑定候选
台账、数据库语义和准确 Head 审批；预算登记不替代完整回归或数据库门禁。

工具链也必须先在可信控制面收敛：v0.2.22 使用准确 Go 1.27.4，`backend/go.mod` 与
`.github/custom-tool-versions.env` 同步，并使用 Go 官方下载元数据的 Linux amd64
SHA-256 校验和。CI、Release 和 Security Scan 共用 `verify-go-toolchain.sh`，同时
校验模块声明、固定工具版本及实际 `go env GOVERSION`；不接受补丁不一致、重复声明
或只匹配子串的版本。此检查保留失败关闭行为，不通过删除校验解决官方工具链升级。

v0.2.22 新增 Grok 异步错误透传测试时，既有共享夹具也必须提供二改任务启动前权限
复核所需的 API Key 仓储。仅补齐夹具依赖，保留官方错误状态、脱敏和重试次数断言，
并验证 Grok/OpenAI 黑名单及仓储读取失败仍拒绝任务；不得关闭或旁路生产权限复核。
共享夹具路径提前登记到同步/升级保护规则及 CODEOWNERS。

官方 v0.2.19 的薄桥契约按准确官方提交登记：订阅额度重置在幂等执行或缓存重放后
复用官方权限响应投影；Gemini 新增声明模型列表复用已有 Custom 黑名单过滤。
对应调用仅批准指定文件、所属函数和调用次数，重复调用及移入其他函数仍须失败。
新基线的行预算保留历史版本覆盖，不改变旧基线或放宽控制流检查。

| 状态 | 处理 |
| --- | --- |
| `conflict` | 在现有升级分支解决并补充测试 |
| `protected_overlap` | 先审查官方变化如何映射到 Custom 路径 |
| `database_review` | 完成人工数据库评审和回滚说明 |
| `tests` | 修复候选分支，不能关闭检查绕过 |
| 收尾失败 | 核对 `main`、`origin/upstream/main`、`vendor-*` 后，从可信 `main` 对准确已合并 PR 启用 `resume_finalization` |
| Release/GHCR 失败 | 保持 Tag 不变，按发布恢复流程处理 |

AI 或维护者修复后继续使用同一个 `upgrade/vX.Y.Z`，确保历史和讨论可追溯。

## 11. 升级记录模板

```markdown
# Official upgrade vX.Y.Z

- Official tag and commit:
- Previous vendor baseline:
- Upgrade branch and PR:
- Custom/official overlap:
- Shadow source changes:
- Database review:
- CI and Security Scan:
- Release preflight:
- Rollback notes:
- Final vendor tag:
```

记录不得包含生产凭据、主机信息或真实用户数据。
