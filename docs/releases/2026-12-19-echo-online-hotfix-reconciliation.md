# Echo 线上热修回仓与统一发布

## 范围

- 基线：`main@f95be4c9e93702298b1e1190995a2e7257cbbdb6`。
- 从正在运行的 API 镜像 `6ffac24a8d1d` 原样同步 6 个修改文件和 1 个新增文件。
- 不修改 iOS、管理后台、Provider 凭据、产品开放开关或数据库迁移。
- 本地未提交的 `tools/voice_bench/` 和两个 voice_bench 测试文件不纳入提交。

## 回仓内容

| 文件（app/services/） | 行为 |
| --- | --- |
| deepseek.py | 本人 Echo 不再固定附加 AI 落款；仅移除一种已知独立结尾，保留身份说明、用户引用及家庭回答；接入 HTTP 耗时观测 |
| echo_provider_timing.py | 超过 3 秒记录 HTTP 阶段耗时，不保留请求、响应、认证信息或原始异常 |
| owner_truth_memory_projection.py | 增加 read_for_context，只读取上下文需要的人物模型字段；保留正式条目、版本、权限、校验及行锁 |
| owner_truth_context_shadow.py | 使用精简读取，减少请求内重复复制 |
| owner_truth_context_shadow_build.py | 排序和过滤减少深拷贝，不共享跨请求缓存 |
| owner_truth_context_materialization.py | 精简最终复核读取；超过 1 秒记录分段耗时 |
| owner_truth_context_authority.py | 减少整个结果的深拷贝，授权描述仍独立复制 |

这些变更来自线上 `live-echo-latency-20261218-1737`、`live-echo-reply-20261218-2053` 发布包。
HTTP 耗时观测不是模型计算耗时，也不是音频或真机听感验收。

## 回归证据

- 本地 232 项针对性回归通过：Echo、Context、引用、权限、投影、Worker、部署合同、注册和短信兼容。
- 隔离容器 22 项通过，其中 6 项是真实 PostgreSQL 测试，其余 16 项为本轮新增单元回归。
- PostgreSQL 使用独立临时数据目录、独立 socket volume、`--network none`，没有生产数据库或 Provider 凭据。
- 验证精简读取与完整读取产生相同条目、checkpoint、引用、上下文和 materializationHash；完整人物模型读取保持不变。
- 验证非 Owner、跨 Vault、撤权、过期 revision、数据库模型约束和损坏读取均不能泄露上下文。
- 验证 checkpoint、人物模型、revision、Vault 行锁仍阻止并发写入。
- 验证连续请求、输出被修改、不同问题不会污染投影或下一请求；最终复核期间撤权会清空上下文和引用。
- 验证个人/家庭、结构化/普通答案、仅落款、引用落款、身份问答、缺失记忆、Provider 错误。
- 验证慢请求阈值、重复阶段、失败传播、请求间独立计时及日志脱敏。
- `git diff --check`、Python 编译检查通过；7 个业务文件与线上快照逐文件 SHA256 一致。

运行本地相关回归时，将 `.venv/bin` 放在 PATH 前方，避免部署合同脚本调用 macOS 的 Xcode python3 shim。

```sh
PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=.:tests STORE_BACKEND=memory \
  .venv/bin/python -m unittest \
  tests.test_echo_provider_timing tests.test_echo_online_hotfix_regression \
  tests.test_echo_answer tests.test_owner_truth_context_shadow \
  tests.test_owner_truth_context_authority tests.test_owner_truth_context_authority_api \
  tests.test_owner_truth_context_partial_vectors \
  tests.test_owner_truth_context_citation_offline_evaluation \
  tests.test_owner_truth_memory_projection tests.test_owner_truth_memory_projection_worker \
  tests.test_owner_truth_person_memory_model tests.test_live_postsave_launch \
  tests.test_worker_activation tests.test_deployment_operations_contract \
  tests.test_phone_registration tests.test_registration_admin_bridge \
  tests.test_tencent_login_compatibility -q
```

PostgreSQL 用例 `tests.test_echo_context_read_postgres` 只接受专用
`DJ_ECHO_HOTFIX_TEST_DSN=host=/run/echo-hotfix-postgres dbname=dj_echo_hotfix_regression user=echo_hotfix_test`。
该 socket 必须由独立、无网络、可销毁的测试 PostgreSQL 容器提供，不得挂载生产数据卷。

## 发布门禁与顺序

1. 固定提交后构建一个带 `org.opencontainers.image.revision` 的镜像。
2. 依赖清单与原 API 镜像一致时复用其已验证依赖层，清空旧程序目录后复制完整提交源码，禁止保留额外热修文件。
3. 从实际运行容器冻结配置与回滚镜像；配置可能含凭据，只存服务器 root-only 文件，不进 Git。
4. 保持 API、6 个已启用常驻 Worker、独立 biography Worker 的现有环境、作用域、挂载和资源限制，不启用关闭的 Worker。
5. 校验 schema 仍为 0131、Worker activation、合成回归和有效数据库备份后，再逐个替换容器。
6. 验证所有目标容器运行相同镜像，重启数为零，公开 readiness smoke 和源码哈希一致。
7. 保留旧镜像与回滚配置，不重启 PostgreSQL、Redis、ClamAV、管理后台，不发送真实短信或训练请求。

发布前发现定时备份失败：旧 current 发布目录仍携带 schema 0128 的清单，而数据库已到 0131，错误为 `schemaHeadMismatch`。
必须用本次提交的迁移清单生成有效加密备份，并使后续定时任务跟随固定发布版本；不得跳过校验。
磁盘约剩 2.7GB，需要检查实际空间，不自动删除旧备份、生产数据或回滚镜像。

## 部署结果

- 业务代码提交：`629a7f7ed28a0a2c0ea02434f47a475ba99771f1`，已推送 `origin/main`。
- 发布目录：`/opt/services/dreamjourney/releases/echo-hotfix-reconcile-20261219`。
- 统一镜像：`dreamjourney-backend:629a7f7ed28a`，镜像短 ID `0802baa533e8`。
- 镜像内 `app/`、`db/`、`scripts/` 的 1,011 个文件与该提交逐文件一致，`pip check` 通过。
- 最终镜像再次通过 22 项隔离回归；临时 PostgreSQL 容器及 socket volume 已清理。
- 8 个目标服务均通过部署前 schema 校验，6 个注册表 Worker 均通过 activation；没有新增迁移或启用关闭的 Worker。
- API 已更新，线上 readiness smoke 通过 `database/schema/auth/incident ready`。
- 北京时间 2026-12-19 10:55 完成 API、6 个注册表 Worker 及独立 biography Worker 的统一部署，8 个容器镜像均为 `sha256:0802baa533e89afeae977f93046b27efe5584e9588a20fdb66f508dc37aaca28`。
- 逐个核验实际容器的环境变量、启动命令、入口、挂载、网络与资源配置，均与发布前快照一致；没有切换账号或自传处理作用域。
- 全部目标容器运行中且重启数为 0，API 健康状态为 healthy；启动后的日志抽查未见 traceback。Worker 没有 HTTP healthcheck，不将其 running 状态冒充端到端业务验收。
- 实际容器内 1,011 个程序文件的汇总校验值全部一致：`e9782b5647cdda9e08b5c4eddda17928423a3bfdd978d56469211654357cb75b`。
- PostgreSQL、Redis、ClamAV、管理 API、管理 collector 的容器 ID、镜像和重启数均与发布前一致，没有重启或重建这些服务。
- 部署前后分别运行线上 readiness smoke，均通过；数据库仍为 schema `0131`。

### 备份与回滚

- 部署前有效加密备份：`dj-20261219T024808Z-dd544271`，schema `0131`，已验证归档与 manifest。
- 修正 `dreamjourney-db-backup.service.d/release.conf`，将工作目录、备份脚本和 `COMPOSE_FILE` 固定到本次发布，不再使用旧 `current` 目录里的迁移清单。
- 修正后通过正式 systemd 服务再次生成备份：`dj-20261219T025008Z-07437969`，schema `0131`；服务退出码为 0，原定时器仍 active。
- 凭据、加密配置和数据保留策略未更改；旧备份、旧镜像及原 systemd drop-in 保留。
- 业务项目与自传项目各自的 `*.runtime.private.json`、`*.rollback.private.json` 存在本次发布目录，仅 root 可读，不纳入 Git。它们包含敏感环境配置，不得粘贴到日志或工单。
- 后续运维应明确使用上述固定发布目录和项目对应配置，不应仅根据历史 `current` 符号链接判断运行版本。
- 当前磁盘约剩 2.4GB，本轮未做历史文件或生产数据清理；需要单独安排容量维护。

### 验收边界

本次覆盖代码回仓、针对性单测、隔离 PostgreSQL、镜像一致性及线上基础就绪检查。
没有发送真实短信、启动训练、调用生产语音合成，也不包含真机音质或听感验收。
本地 voice_bench 未提交文件保持原样，不包含在本次提交中。
