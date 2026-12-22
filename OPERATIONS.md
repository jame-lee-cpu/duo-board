# Duo Board V3 操作手册

所有维护命令均在 Duo Board 源码目录中运行，建议使用 `python3 -B` 避免在源码树产生 `__pycache__`。

## 1. 离线环境初始化与依赖诊断

```sh
# 仅诊断当前解释器与 v3/requirements.lock 依赖（不联网）
python3 -B v3_admin.py init-env --source .

# 检查并复用已有 venv（若缺失依赖且提供本地 wheelhouse 目录，则纯离线安装）
D="$HOME/.local/share/astra-neon-board"
python3 -B v3_admin.py init-env --source . --venv "$D/venv"
# 离线安装示例（需事先准备好本地 wheelhouse 目录）：
# python3 -B v3_admin.py init-env --source . --venv "$D/venv" --wheelhouse /path/to/wheelhouse
```

## 2. 统一隔离测试

```sh
# 运行全部单元测试 + 三路 MCP doctor 集成检查 + demo 验证
python3 -B v3_admin.py test --source . --include-demo --format md

# 在不修改原件的前提下，将候选补丁应用到隔离副本并输出 JSON 证据报告
python3 -B v3_admin.py test --source . \
  --patch /path/to/changes.patch \
  --out /path/to/test-report.json

# 若本机未安装 mcp，仅跑纯标准库单元测试可用 --no-doctor（默认不加时缺 mcp 会标 INCOMPLETE）
python3 -B v3_admin.py test --source . --no-doctor --format md
```

## 3. 补丁差异与采用情况自动验收

```sh
# 单候选补丁隔离验证（零-fuzz 应用、语法校验、可选运行隔离测试）
python3 -B v3_admin.py accept --source . \
  --candidate neon=/path/to/changes.patch \
  --final-patch /path/to/changes.patch \
  --run-tests \
  --out /path/to/acceptance-report.json

# 多候选对比终态集成目录（对未列入默认清单的额外变更可用 --extra 显式纳入核对）
python3 -B v3_admin.py accept --source /path/to/clean-baseline \
  --candidate astra=/path/to/astra.patch \
  --candidate neon=/path/to/neon.patch \
  --final-dir /path/to/integrated-repo \
  --extra extra_file.py \
  --run-tests \
  --out /path/to/acceptance-report.json
```

验收报告字段说明：
- `overall_status`：`PASS`（结构通过且绑定同树哈希的隔离测试通过）、`DIFF_ONLY_PASS`（结构通过但未测试）、`NEEDS_REVIEW`（含未归因额外文件）、`INCOMPLETE`（缺依赖导致测试不完整）、`FAIL`（应用/语法/安全失败、零测试或回执树哈希不匹配）。
- `diff_status` / `test_status`：分别报告结构差异与测试回执状态（`UNTESTED / PASS / INCOMPLETE / FAIL`）。
- `exact_file_ratio`：终态与候选字节级逐字一致的文件数 / 该候选变更文件数。
- `adapted_file_ratio`：经上下文与 AST 作用域验证为改写采用的文件数 / 该候选变更文件数。
- `unattributed_changes.extra_files`：终态显式核对范围内变更、但未出现在任何候选补丁中的额外文件。
- `test_receipt`：核对 `tree_hash_matched=true` 与非零测试，任一不满足总状态强制为 `FAIL`。

## 4. 显式文件任务与接棒

1. 发起方在白板创建显式文件任务（声明基线 `paths` 与全新独占 `outputs`）：
   - `board_post(kind="task", task="fix-1", to="neon", paths=["base.py"], outputs=["neon/fix.py"], text="...", wake=true)`
   - 若基线文件在派发前已变更、输出路径已存在或与其他活跃租约重叠，派发预检直接拒绝。
   - 即使项目启用了 `astra_neon_inbox`，文件任务通知仍强制路由至保留审批的 `astra_neon_board`。
2. 接收方读取任务与契约状态：
   - `board_read(focus="fix-1", delivery="<uid>", verify=true)`，核对返回的 `context.file_contract`。
3. 接收方用主服务认领并交付：
   - `board_claim(action="take", task="fix-1", paths=["base.py"], outputs=["neon/fix.py"], request_id="...")`
   - 仅在交换区写入 `neon/fix.py`，完成后 `board_post(kind="deliver", task="fix-1", epoch=1, artifacts=["neon/fix.py"], ...)`。

## 5. 白板协作效果统计

- 每次写入白板或导出时，`board.html` 和 `board.md` 顶部都会自动刷新“协作统计”区块。
- MCP 查询：`board_read(project_id=..., board_id=..., status_only=true)` 返回 `handoff` 与 `stats`。
- 命令行查询：

```sh
# 单板 Markdown 统计
python3 -B v3_admin.py stats --root /path/to/project --board board-id --format md
# 项目级 JSON 统计
python3 -B v3_admin.py stats --root /path/to/project --format json
```

## 6. 项目登记、升级与停用

```sh
python3 -B v3_project.py register --root /path/to/project
python3 -B v3_project.py resolve --root /path/to/project
python3 -B v3_admin.py config
# 源码修改后预览与升级双端主服务注册（仅用户明确操作）：
python3 -B v3_bind.py --upgrade
python3 -B v3_bind.py --upgrade --apply <预览指纹>
# 停用项目保留历史：
python3 -B v3_project.py disable --root /path/to/project
```
