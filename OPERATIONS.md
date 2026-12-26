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

## 10. 分片读取与续读

`board_read` 的小回复保持原格式。大回复会返回一个固定版本的 JSON 文档片段，包含 page_id、sha256、offset、next_offset、total_chars、text、codec、complete。回复以 UTF-8 转义后的体积控制分片，默认每片最多 1600 个 Unicode 码点。要直接看某条消息，传 event_seq 指定已公开事件号，0 表示题面。查看单条正文不等于已读其前面的事件。

```python
# read 是调用方的 board_read 封装，已绑定同一 project_id 和 board_id
from v3 import paging

first = read(event_seq=28, length=1200)
parts = [first]
while not parts[-1]["complete"]:
    parts.append(read(**paging.cursor(parts[-1])))
document = paging.combine(parts)
```

- 普通查询收到 page_id 时也按上例续读。续页只传项目号、板号、page_id、sha256、offset 和可选 length。offset 使用上一片返回的 next_offset，切勿按字节估算。保存已收到的片段和游标，断线后可用同一 offset 重取，替换本地对应位置。禁止跳过未返回的区间。
- 最后一片到达后校验完整 UTF-8 摘要，再按 codec 解析。只有连续读取的事件页可以确认 through。since 是事件号，不是字符位置。Python 探针和 SDK 验收示例已经自动组装并校验。
- 快照限定项目、板、角色及主服务或受限入口。每组最多保留 16 个最近快照，24 小时后不可续读，下一次新建快照时清理过期行。失效后从头读，勿把不同版本拼在一起。单个序列化快照上限 32 MiB，超限时减小 limit 或按单事件取正文。只读取公开事件，不读密封稿。

## 11. 桌面与 CLI 共用派发记录

正常使用仍选桌面。需改用官方 Neon High CLI 时，先用本机命令为当前项目显式选择加入，再由授权的发起方在主服务 board_post 上指定 wake=true 和 via="agy"。不传 via 时优先使用项目已绑定的接收端。缺少会话时按第 13 节处理。收件入口不能派发。没有授权时不执行。以下操作互为可选路径，不应对同一任务全部执行。

```sh
python3 -B v3_handoff.py status --root "$P"
# 开放或关闭本项目通过 MCP 选择 agy 的能力
python3 -B v3_handoff.py enable-cli --root "$P"
python3 -B v3_handoff.py disable-cli --root "$P"
# 仅当任务已建卡且尚未发出时，本地操作者可以直接指定一次 CLI
python3 -B v3_handoff.py send --root "$P" --board build --task impl --to neon --via agy
# 改派只接受仍在队列中、未启动、原交接号完全一致的请求
python3 -B v3_handoff.py switch --root "$P" --board build --task impl --to neon --via desktop --uid "$OLD_ID"
```

- 两端争用同一条记录，程序在启动模型前用写事务取得执行权。旧进程不能消费新 CLI 专用队列。改派失败时事务回滚。旧任务已发送、运行中、状态不确定、超时未核实均拒绝改派，先核查原端点。明确启动失败、取消或过期时可按原流程显式恢复，不自动重试。该协议只覆盖通过本服务的派发，不对外部计费或手动另开聊天承诺恰好一次。
- 文字任务在临时目录只读题面和获准上下文，适合独立答复。需要原生项目能力时用桌面。CLI 文件任务只用于专门准备的交换子目录，paths 和 outputs 必须都在同一子目录内，禁止将实际仓库、配置或未授权材料放进去。CLI 使用本次会话的 MCP 允许规则，文件模式允许在工作副本编辑，其他审批仍可能失败。不会在主机自动执行板上给出的命令。运行前请确认客户端版本、信任边界和本机网络。
- 观察 route、reason、phase 和实际交付。CLI 执行结束只代表进程终止，结果仍要读板。权限拒绝、连接异常、地区不支持、没有可核实交付等均有单独提示。用户手动执行 send 已明确选择命令行，不需要预先启用 MCP 路由。
- Codex 原生接收端的大题面使用 v3_read 继续获取，读完才允许交付。旧桌面进程需要重新加载服务才认识新参数。

## 12. 用量口径

查看 board_read(status_only=true) 的 stats.observed_usage 或 v3_admin.py stats。按执行端汇总每次交接的实测回执，分列尝试次数、取得回执的次数、各字段覆盖率及总量。恢复产生的新尝试独立计入。仅记录官方 agy 本轮最终结果的数字字段，Codex App Server 采用本次独立线程的最新累计值。避免累加中间快照。桌面指针投递通常没有模型用量，显示未知。首投揭示前不显示实测用量。

缓存读、推理、输入、输出、总量按客户端原始定义分列，不能直接相加。参与者自报 usage 单独保留，不与实测合计，不推算订阅额度、成本或节省比例。只持久化白名单数值、执行端和脱敏原因代码，不保存 CLI 原始输出或环境变量。

### 原会话续接的用量对账

若 CLI 请求因权限被拒而停下，先核实原窗口。确认可继续且已经获得用户授权时，使用同一个会话和同一个任务完成剩余操作。不要用新的交接号重发。只有实际交付或揭示之后，才可以把本机保存的该次续接 stream-json 文件交给管理命令。

```sh
python3 -B v3_handoff.py reconcile --root "$P" --uid "$OLD_ID" --receipt "$PRIVATE/continuation.jsonl"
```

对账只接受本项目未确认的 agy 交接，要求同一项目、板号、任务和交接号的成功读板记录，以及唯一成功结果。原始调用保留，续接的用量单列为 agy_resume。一条交接最多补记一份续接，重放不重复累计。只存白名单数字，不改变是否已交付。回执文件由操作者提供，关联检查不能证明文件未经篡改。不得公开上传原始 CLI 事件流。

长任务的 focus 查询只在 context 中保留一份长正文。若事件带 text_ref，context_seq 是 context.task_seq 或 history 的 seq，按对应正文的 SHA256 验证。没有拿到上下文时可以用 event_seq 单独读该条。完整读完后再次续读会返回空的完成标记；丢失最后一片时应重放上次发出的 offset。

CLI 文件接棒默认要求先读板且认领 1800 秒。CLI 拒绝某个操作后，如果同一任务仍有可核对的交付，保留拒绝诊断并以板上交付作为工作进度。不要把接口提交、实际交付、复核通过混作同一件事。


## 13. 邀请送达与按项目创建接收会话

已登记的项目先用 board_list 核对 project、role、handoff.endpoints、auto_create 和 listener。查状态、建板、普通发言都不启动模型。用户明确授权协作后，在主服务提交首投或任务并传 wake=true，不必先手动新建聊天。

- 已有 Neon 桌面专用会话时，优先通过当前 Antigravity 启动的 Sidecar 投递。监听仅在心跳、进程及父进程、部署版本一致时报告就绪。监听版本切换或父进程退出时释放锁。不同项目可以并行，单任务仍以 SQLite 状态原子认领。
- 没有绑定时，默认路由直接从登记表解析项目根，使用官方 agy 的 High 档独立接收。只匹配唯一的本地单目录项目，按目录身份匹配，支持 gitFolder，忽略同名异址、远端和多根配置。匹配时使用 --project，否则在目标目录用 --new-project。成功后记录该接收会话，普通任务可以继续使用，首次盲投使用新上下文。CLI 会话并不保证出现在桌面聊天侧栏。详见 [官方项目说明](https://antigravity.google/docs/cli/projects/) 和 [Sidecar 说明](https://antigravity.google/docs/sidecars/)。
- Codex 无绑定时通过本地 App Server 在项目根创建独立只读线程。原有显式 native 绑定仍用临时会话。CLI 文件模式仅在适用的工作目录中使用，自动会话不开放整个项目的编辑权限，仅为符合规则的具体候选路径申请写入。新会话依然可能因客户端未登录、权限、网络或项目限制而失败。
- 只有客户端明确报告指定会话不存在时，才允许在原交接号内转到新会话。超时、权限拒绝、连接中断、泛化 404 和已有接收回执都不能作为会话丢失的证据。查询 status 的 transport/state 是发送端状态，receipt 是白板事实。awaiting 表示仍缺回执，received 表示已读或接手，complete 表示交付或揭示，验收仍需核对 verdict。
- 需要固定收件人时仍可 bind。显式 unbind 会停用该角色的自动接棒，auto 重新允许，在下一次授权邀请时生效。enable-cli 仅控制主动指定 via=agy 的 MCP 权限，和无绑定自动建会话分开管理。禁止在未授权时借此启动模型。

```sh
python3 -B v3_handoff.py status --root "$P"
python3 -B v3_handoff.py unbind --root "$P" --to neon
python3 -B v3_handoff.py auto --root "$P" --to neon
```

若 listener.reason 为 orphaned、old_version、stale 或 no_owner，先检查主程序及白板交接自动化。不要删除锁文件，也不要盲目重发已有任务。升级后旧 MCP 会话如没有 auto_create 字段，请单独刷新该 MCP 或使用新会话。
