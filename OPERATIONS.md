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

## 7. 并行开发与隐藏验收

开发方和评审方从同一份受控基线出发。新建的显式文件任务允许多个读者共享同一个基线文件。输出依然独占，旧租约按原来的排他规则处理。写入白板本身不会执行测试。

1. 在公开板发起文件任务，约定验收接口及交换区输出，例如 `candidate.py`。不要在卡片里写隐藏用例。
2. 开发方认领和编写候选时，评审方在共享目录以外另写一个 unittest 文件。交付前，用下列命令封存。评审角色必须与收件方不同。板上仅记录带随机盐的承诺哈希、任务号与评审角色。
3. 开发方用 deliver 提交已冻结的候选。评审方先阅读代码，再明确执行下列第二条命令。每个冻结文件都要映射一次。例如私有测试中 `import answer`，就将候选映射为 `answer.py`。
4. 评审者在主服务发 verify，附原 task、epoch 和 verdict。封存过的任务只有对应交付的最后一次隐藏测试通过后，才能给 accepted。失败时用 changes_requested 或 rejected 结束该轮，返工另建任务并引用原验收编号。

```sh
# P 是登记过的业务项目根，SRC 是已审核的基线目录（默认采用 Duo Board 的文件清单）
python3 -B v3_admin.py seal --root "$P" --board build --task impl --reviewer astra --request seal-1 --suite "$PRIVATE/check.py"
python3 -B v3_admin.py run-holdout --root "$P" --board build --task impl --reviewer astra --request run-1 --source "$SRC" --map candidate.py=answer.py
```

单个补丁可用 `--map change.patch=@patch`。不接受未冻结引用、遗漏交付项或覆盖验收模块。每份材料上限 32 MiB，套件上限 1 MiB。回执只公布基线与执行树哈希、交付编号、映射、用例数和结论，不公布源码或失败栈。复用相同请求号取回原回执，复跑需新请求号。白板隔离无法阻止同账号直接读本机文件。测试过程可接触用例，勿嵌入真实凭证或私人素材。

## 8. 问题台账和验收口径

所有写入都带唯一 request_id。主服务用 `board_post(kind="issue", text="问题标题", detail={"id":"I1","version":0,"state":"open"})`。后续沿用 id、传当前版本号、原因和同板证据序号 `refs`。在 board_read 的 status_only 结果中查看 stats.issues、reviews、holdouts 和 editions。

- confirmed、partial 和 refuted 要求另一方核实且引用证据。deferred、insufficient 记录延期或证据不足。open 可重开。
- 修复任务的 refs 必须指向该问题记录。fixed 要引用该任务的 accepted 复核事件，修复者不能自验关闭。复核只能由交付者之外的角色操作。引用或无关决议不会为任何人记功。
- verify 的 verdict 可选 accepted、changes_requested、rejected、inconclusive。旧版遗漏字段归 unspecified。verified 仍仅表示已经复核。开发者被复核次数和评审者执行次数分别记录。
- evidence 或 verify 附验收报告时，传 edition 为 candidate、integrated 或 release。统计展示各阶段的报告指纹和树版本，优先选用发布、集成、候选、未标注阶段。历史回执不相加。相同阶段的后续不同报告替换该阶段概览，原始事件保留。不同候选之间可能有重叠，不要把参与者文件数简单相加。

## 9. 跨会话项目经验

主服务用 `board_post(kind="memory", text="保留空行", detail={"action":"propose","id":"export","version":0,"scope":"导出","refs":[5]})` 提议。引用必须来自本板已揭示的证据，anchors 可列交换区中的版本锚点。只有用户明确同意后才执行本地 approve。没有自动批准和自动注入。

```sh
echo '{"action":"approve","id":"export","version":1,"text":"用户确认此条适用"}' | python3 -B v3_admin.py memory --root "$P" --board build --request approve-export
python3 -B v3_admin.py recall --root "$P" --board next --query 空行
```

另一会话在公开板用 `board_read(recall="空行")` 按需查询，核对范围和依据后用 memory 的 reuse 动作记录复用原因与当前版本。新证据使经验过时时，用户可用 retire 停用。CLI recall --history 可核对待批和停用历史。限定收件入口不能检索或写入项目经验。经验文本是参考材料，不能授予执行权限。
