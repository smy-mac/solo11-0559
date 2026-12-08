# 浮梁回声

离线磁浮试验场。双电磁铁、双段长定子和双节点轨道梁各有台架，也可联合推进一辆合成试验车。参数均为教学常量。运行需要 Python 3.11+，依赖均来自标准库。

## 开箱

从仓库根目录运行。以下命令将数据库、命令输入和演示产物写入临时目录。

```sh
work=$(mktemp -d)
python3 -B -m floatbeam --help
python3 -B -m floatbeam --db "$work/line.sqlite" init
python3 -B -m floatbeam --db "$work/line.sqlite" demo > "$work/demo.json"
python3 -B -m floatbeam --db "$work/line.sqlite" show --scene demo-restart --tick 6
for scene in overlap dropout budget cold hot smooth restart hold-reset; do
  python3 -B -m floatbeam --db "$work/line.sqlite" audit --scene "demo-$scene"
done
python3 -B -m unittest discover -s tests -v
```

`fixtures/cases.json` 包含 16 个案例。每个案例含可直接提交的 `seed` 对象以及按拍排列的 `steps` 对象。下例将四种模式的种子和首拍提取为独立命令文件，并使用空库逐一办理。

```sh
python3 -B - "$work" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
cases = json.loads(pathlib.Path('fixtures/cases.json').read_text())
for name in ('coil-cold', 'drive-ok', 'beam-ok', 'overlap'):
    case = cases[name]
    mode = case['seed']['mode']
    (root / (mode + '-seed.json')).write_text(json.dumps(case['seed']))
    (root / (mode + '-step.json')).write_text(json.dumps(case['steps'][0]))
PY
python3 -B -m floatbeam --db "$work/bench.sqlite" init
for mode in coil drive beam sim; do
  python3 -B -m floatbeam --db "$work/bench.sqlite" seed --file "$work/$mode-seed.json"
  python3 -B -m floatbeam --db "$work/bench.sqlite" "$mode" step --file "$work/$mode-step.json"
done
```

## 输入字段

所有双值对象恰含 `A`、`B`。物理量采用 JSON 整数或 `"p/q"`，分子绝对值与正分母均 ≤10000。计算用整数和 `Fraction`，输出为整数或约分字符串。诊断缺值为 `null`。拒绝重复键、缺项、额外字段、浮点及布尔型数字。拍长为 1 s。

种子外层字段为 `scene_id`（非空字符串）、`event_id`（全库唯一的种子键）、`expected_revision`（整数 0）、`rules_version`（整数 1）、`mode` 和 `state`。种子建立后配置固定。

| 模式 | `state` 内字段 |
|---|---|
| `coil` | 双值 `I` [0,8] A、`H` [0,16] °C 温升、`hot` 布尔。H≤4 时锁为 false，H≥8 时锁为 true |
| `drive` | 空对象 |
| `beam` | 双值 `b` [−8,8] mm、`r` [−4,4] mm/拍，`profile` 是字符串整数格 `0`…`20` 到双值 [−4,4] mm 的对象，缺格取零 |
| `sim` | `coil` 和 `beam` 的全部字段，外加 `x` [0,20) m、`v` [0,4] m/s、`W` [0,8] N、`Q` [0,8] N |

步进外层字段为 `scene_id`、`event_id`（场景内唯一的步进键）、`tick`（整数 1…256）、`expected_revision`（整数 0…256）和 `payload`。模式由命令指定。

| 模式 | `payload` 内字段 |
|---|---|
| `coil` | 双值 `g` [−32,32] mm、`L` [0,8] N、`U` [0,8] A |
| `drive` | `x` [0,20] m、`v` [0,4] m/s、`D` [0,8] A、`P` [0,32] W、双值布尔 `available` |
| `beam` | `x` [0,20] m、`W` 和 `Q` 各 [0,8] N、`a` [−4,4] N |
| `sim` | `action` 枚举 `RUN` / `HOLD` / `UNLOAD` / `VERIFY`、`a` [−4,4] N、双值 `U` [0,8] A、`D` [0,8] A、`P` [0,32] W、双值布尔 `available`。除 RUN 外 U、D 均为零 |

## 一拍的结算

1. 进拍重力 `W`、上拍实推力 `Q` 和偏置 `a` 决定 `m=clip(Q/2+a,−W/2,W/2)`。推力迁载系数 1/2 N/N，`L_A=W/2−m`、`L_B=W/2+m`。合法卸载先清零 W。联合 `q_tick` 指向来源拍，0 为种子。独立梁的 Q 来自当前外域事件，`q_tick` 为 `null`。
2. 以旧 `x` 向下取整查轮廓 `p`。进拍 `g=4+p−b−(L−4)/2`，任端 `g≤1` mm 触地。静挠度 `d=L/2−2`，残振 `r_next=(r+d−b)/2`，`b_next=b+r_next`。气隙和静挠度的载荷增益均为 1/2 mm/N，残振每拍换算为位移，递推比例 1/2。抱停时梁仍更新。
3. 旧热锁决定 `u=min(U,4)` 或 `u=U`。`J=I+clip(u−I,−2,2)`，限幅为 2 A/拍。触地或闭锁优先硬切双铁 J 为 0。吸力 `F=J²/g²`，系数为 1 N·mm²/A²，隔离时 F 为零。裕量 `margin=F−L`。`H_next=max(0,H+J²/8−3)`，发热系数为 1/8 °C/(A²·拍)，冷却为 3 °C/拍。未锁在 H_next≥8 时入锁，已有锁在 H_next≤4 时解除。新锁立即影响推进，电流目标从下一拍起受新锁影响。
4. 以进拍 `x` 计算 `w_B=clip((x−8)/2,0,1)`、`w_A=1−w_B`，过渡坡度 1/2 每米。各段 `k=wD`，可用时 `j=k`，掉段时 `j=0`，记录 `lost=k−j`。等效电压 `E=1+v`，速度增益为 1 V/(m/s)。反电势等效电流 `back_emf=w·v`，增益为 1 A/(m/s)。`R=E·Σj`，R=0 时 `s=1`，否则 `s=min(1,P/R)`。候选电流 `c=s·j`，候选推力 `T=max(0,c−back_emf)`，增益为 1 N/A。
5. 独立推进兑现候选。联合模式仅在有效 RUN、无接触且双铁新热锁皆解除时兑现。母线 `power=E·Σactual_current`，`energy=power·1s`，`cumulative_energy` 是实耗累计。有效 RUN 无接触时，`v_next=clip(v+Q_next/4−1,0,4)`，推力速度增益 1/4 (m/s)/N 每拍，阻力减量 1 m/s 每拍。`x_next=min(20,x+v_next·1s)`。到 20 m 保留该拍已交付牵引和电耗，收拍速度置零。热锁下仍按实际零推力减速。

## 保护状态

| 进拍状态 | 允许动作 | 收拍规则 |
|---|---|---|
| `RUNNING` | `RUN` | 触地则冻结位置、清零速度与实推力，转 LATCHED。否则运动，到线尾转 END |
| `LATCHED` | `HOLD`、`UNLOAD`、`VERIFY` | 抱停且梁和热状态继续演算。UNLOAD 清重力并写卸载凭证，零载可重复卸载。HOLD 和 UNLOAD 清计数。VERIFY 失败照实入账并清计数，连续两次合格转 ARMED |
| `ARMED` | `RUN` | 按正常规则复验触地并清计数。触地回 LATCHED，否则进入 RUNNING 或 END |
| `END` | 无 | 拒绝新步进，仍可取原键回执或查历史 |

VERIFY 同时检查 W=0，两端进拍 g≥2 mm，当拍 J=0 A，收拍 H≤4 °C 及收拍 |r|≤1/2 mm/拍。`protection` 记录前后状态、动作、接触端、热锁端、验证观测与失败项。`qualifying_ticks` 保存连续合格凭证的拍号。

## 回执和审计

`show --tick 0` 查询种子，省略拍号查询最新已提交拍。`revision` 表示当前修订，`receipt.revision` 表示该回执入账时的修订。`snapshot` 含联合车体、线圈、梁、累计能耗，非适用域为 `null`。回执的 `entities` 用 `[场景,拍,实体]` 定位记录，`before` 存进拍快照。`coil_state` / `beam_state` 为域状态，`coil_ledger` / `beam_ledger` 为逐端计算凭证，`segments` 为两段凭证，`bus` 为母线单拍结算，`protection` 为联合保护，`unloads` 为单次卸载凭证。

种子与步进在 SQLite `BEGIN IMMEDIATE` 事务内提交，实体通过复合外键关联拍。规范化按命令和模式、排序键及约分后的值比较。同键同规范内容取原回执，优先于新修订和终态检查。同键异文、迟到、跳拍或修订冲突拒绝。`audit` 在隔离内存 SQLite 中用种子和规范事件重放，核对每拍凭证、能耗、快照及回执，另验载荷守恒、母线功率封顶与停机能量。差异给出首个 `tick`、`object` 和 `field`。

| 退出码 | 原因 |
|---|---|
| 0 | 成功查询或已入账，包括物理失败和失败验证 |
| 2 | `ARGUMENT_ERROR`、`INPUT_ERROR`、`DUPLICATE_KEY`、`INVALID_FIELDS`、`INVALID_NUMBER`、`OUT_OF_RANGE`、`INVALID_BOOLEAN`、`INVALID_INTEGER`、`INVALID_PROFILE`、`INVALID_HEAT_LOCK`、`INVALID_ID`、`INVALID_MODE`、`INVALID_ACTION`、`STOP_REQUIRES_ZERO_REQUEST`、`WRONG_MODE`、`UNKNOWN_SCENE`、`UNKNOWN_TICK`、`SCENE_EXISTS`、`IDEMPOTENCY_CONFLICT`、`REVISION_CONFLICT`、`ACTION_NOT_ALLOWED`、`TERMINAL`、`LINE_SPEC`、`NO_CERTIFIED_CENTER`、`LINE_NOT_FOUND`、`LINE_APPLICATION_MISMATCH`、`LINE_START_OUT_OF_RANGE`、`LINE_SCENE_BOUND`、`LINE_SHEET_MISMATCH` |
| 4 | `STORAGE_ERROR` |
| 5 | 审计差异，`ok=false` |

物理原因可并存。`CONTACT` 为气隙触地，`PROTECTION_LOCK` 为闭锁隔离，`THERMAL_DERATE` 为旧热锁压低目标，`SLEW_LIMIT` 为正常供电时斜率限幅，`SUPPORT_SHORT` 为吸力裕量负值。`HOT` / `COOL` 为收拍热状态。`SEGMENT_DOWN` 表示非零请求份额损失，`BUS_LIMIT` 为预算限流，`BACK_EMF` 为非零供给请求的候选电流被反电势抵消，`THERMAL_INTERLOCK` 为新热锁断推，`INTERRUPTED` 为正请求而总实推力为零。失败验证使用 `VERIFY_LOADED` 或 `VERIFY_{GAP|CURRENT|HEAT|VIBRATION}_{A|B}`。

## 起跑标线：本地核区间与标线开场

教员提交一份核区间申请（JSON，标准库解析，拒绝浮点与重复键）：`seed` 是一份合法 `sim` 联合种子（其中 `state.x` 是教员原摆位，其余初值对整条标线固定），`allowed` 是允许摆车的闭区间 `{"lo":..,"hi":..}`，`half_width` 是标线半宽，`sheet` 是 1…6 拍全为 `RUN` 的 payload 列表。课目硬约束：每拍 `P >= 5D`；只有第一拍允许单段掉段，第二拍起双段 `available` 皆真。越界申请以 `LINE_SPEC`/`OUT_OF_RANGE`/`INVALID_ACTION` 退回。候选中心只能是四分之一米刻线 `c=k/4`，且 `[c-half_width, c+half_width]` 必须整体落在 `allowed` 内。

```sh
python3 -B -m floatbeam --db "$work/line.sqlite" init
python3 -B -m floatbeam --db "$work/line.sqlite" line check --file fixtures/line_sheet1.json
python3 -B -m floatbeam --db "$work/line.sqlite" line issue --file fixtures/line_sheet1.json
python3 -B -m floatbeam --db "$work/line.sqlite" line open  --line sheet-one --x 1/2 \
    --file fixtures/line_sheet1.json
python3 -B -m floatbeam --db "$work/line.sqlite" line show  --line sheet-one
python3 -B -m floatbeam --db "$work/line.sqlite" line list
```

`line check` 是纯本地核区间入口（不打开数据库），报告每个候选中心的判定；`line issue` 核验并把**公开默认策略**选中的标线连同完整报告写入 `lines` 表，无合格中心时以 `NO_CERTIFIED_CENTER` 拒绝且不写标线。`line issue --policy max_margin` 可改签余量最优段。`line open` 从已签发标线的闭区间选一个精确实际起点开场：若同时给 `--file`，会重新核对提交的种子、轨面轮廓与拍单和库内标线规范一致（不符为 `LINE_APPLICATION_MISMATCH`），起点超出标线闭区间为 `LINE_START_OUT_OF_RANGE`；开场种子（`x` 替换为实际起点）与采用的范围、拍单存入 `scene_lines`。此后普通 `sim step` 对已核准的前 N 拍按保存拍单受理——payload 规范内容不一致即 `LINE_SHEET_MISMATCH`（退出码 2，事务回滚），同键重取回执仍走幂等原回执；超过 N 拍后按原规则自由报拍。无标线绑定的旧场景不受影响，`show --scene` 与 `audit` 照常复算（audit 的内存重放库不含绑定）。

**全区间判定不是逐点抽样。** `floatbeam/launch.py` 的 `trace_domain` 用精确 `Fraction` 区间运算按 `beam.py`/`drive.py`/`sim.py` 的同一套公式传播初始起点区间；取格、权重折点（x=8/10）、clip 与触地/到线分支不确定时由 `explore_domain` 递归切分，直到每个叶子被严格区间界证明（任一端任一拍 `g > 1`、无新热锁、最后一拍前不出现 END），或用真实 `sim.step` 在域内特征点复算出具体失败起点。失败中心的报告给出标线内精确 `x`、最早失败拍、失败类型与当时双端气隙，可直接用普通 `sim` 种子+拍单在联合演习里复现；恰好 `g=1` 按失败处理。标准库测试 `tests/test_launch.py` 用稠密精确网格作独立旁证（生产判定仍以区间证明为准）。

**默认选择（公开、稳定）**：`nearest_seed`——在合格中心中取离种子 `state.x` 最近者，等距取较小中心。理由：种子 `x` 是教员原定摆位，默认段让学员开场位置最贴近现场原计划、减少挪车；两种策略兑现同一条全区间承诺。备选 `max_margin`——最大化“整条标线 × 整段演习 × 双端气隙”的最小下确界，并列依次比离种子 x 距离、较小中心。

第一张单（`fixtures/line_sheet1.json`：种子 `x=1/4,v=1,W=8,Q=4`，双端零初态未热锁，第 1 格 B 端 −2、第 2 格 B 端 −3，允许 `[0,7/2]`、半宽 `1/4`，两拍 `a=-2,U=0,D=5,P=32` 双段可用）的 13 个刻线中心：

| 中心 | 标线区间 | 判定 | 报告见证（精确起点 / 最早拍） |
|---|---|---|---|
| `1/4` | `[0,1/2]` | **可贴，默认签发**，全段最小气隙 `2` | — |
| `1/2` | `[1/4,3/4]` | 可贴，最小气隙 `2` | — |
| `3/4` | `[1/2,1]` | 不可贴 | `x=1`，第 2 拍 `CONTACT`，B 气隙恰 `1` |
| `1` | `[3/4,5/4]` | 不可贴 | `x=5/4`，第 2 拍 `CONTACT`（B `1`） |
| `5/4` | `[1,3/2]` | 不可贴 | `x=1`，第 2 拍 `CONTACT` |
| `3/2` | `[5/4,7/4]` | 不可贴 | `x=5/4`，第 2 拍 `CONTACT` |
| `7/4` | `[3/2,2]` | 不可贴 | `x=3/2`，第 2 拍 `CONTACT` |
| `2` | `[7/4,9/4]` | 不可贴 | `x=7/4`，第 2 拍 `CONTACT` |
| `9/4` | `[2,5/2]` | 不可贴 | `x=2`，第 1 拍 `CONTACT`（B `1`） |
| `5/2` | `[9/4,11/4]` | 不可贴 | `x=9/4`，第 1 拍 `CONTACT` |
| `11/4` | `[5/2,3]` | 不可贴 | `x=5/2`，第 1 拍 `CONTACT` |
| `3` | `[11/4,13/4]` | 不可贴 | `x=11/4`，第 1 拍 `CONTACT` |
| `13/4` | `[3,7/2]` | **可贴（余量策略）**，全段最小气隙 `4` | — |

全体合格起点恰为 `[0,1)` 与 `[3,7/2]`：起点 `1` 首拍在第 1 格 B 气隙 `2` 可走、走到 `2`，第二拍取第 2 格 B 轮廓 −3 且载荷为等载 `L=4`，B 气隙恰为 `1` 触地；`[2,3)` 则首拍即在第 2 格触地。默认 `nearest_seed` 签 `[0,1/2]`，学员从该闭区间任选起点（测试以端点 `1/2` 开场）；`max_margin` 签 `[3,7/2]`。

第二张交叠区单（`fixtures/line_sheet2.json`：零初态双端、`W=8,v=1,Q=0`、种子 `x=17/2`，仅第 9 格 B 端 −2，允许 `[8,9]`、半宽 `1/4`，两拍 `a=0,U=0,D=5,P=32`，首拍仅 A 段、次拍双段）只有三个候选中心：

| 中心 | 标线区间 | 判定 | 关键核算 |
|---|---|---|---|
| `33/4` | `[8,17/2]` | 不可贴 | 见证 `x=8`：首拍 A 权重 `1`、实推 `4 N`、走到 `9`；次拍第 9 格 B 气隙恰 `1`，第 2 拍 `CONTACT` |
| `17/2` | `[33/4,35/4]` | **可贴，默认签发**（恰为种子原摆位），最小气隙 `9/8` | `x=17/2` 首拍 A 权重 `3/4`、实推 `3 N`、走到 `37/4`；带着自己的 `Q=3` 跨拍，次拍 B 气隙 `5/4` |
| `35/4` | `[17/2,9]` | 可贴（余量策略），最小气隙 `5/4` | 端点 `17/2` 处次拍 B 气隙 `5/4` |

```sh
python3 -B -m unittest tests.test_launch -v
```

## 演示数值

用独立的离线分数脚本逐拍复算以下夹具，并与实际 CLI 演示的分录核对。双值按 A、B 顺序。

| 案例 | 可核对的结果 |
|---|---|
| `overlap` | 拍1 权重 (1/2,1/2)，电流 (4,4) A，24 W，6 N，x=23/2 m、v=5/2 m/s。拍2 载荷 (1,7) N，气隙 (11/2,5/2) mm，累计 48 J |
| `dropout` | 拍1 权重 (1/2,1/2)，实电流 (4,0) A，12 W，3 N，x=43/4 m、v=7/4 m/s。拍2 载荷 (5/2,11/2) N，气隙 (19/4,13/4) mm，权重 (0,1)，实推力与功率为零，v=3/4 m/s、x=23/2 m，累计 12 J |
| `budget` | 拍1 电流 (2,2) A、推力 2 N、功率 12 W，累计 12 J |
| `cold` | 拍1 A 实电流 8 A、温升 5 °C、吸力 4 N，实推 4 N。拍2 载荷 (2,6) N、气隙 (5,3) mm，A 温升 13/2 °C，仍 COOL，累计 4 J |
| `hot` | 拍1 A 实电流 8 A、温升 9 °C、吸力 4 N，候选 4 N、实推零。拍2…5 均为等载荷 (4,4) N、气隙 (4,4) mm。A 电流 6、4、2、0 A，温升 21/2、19/2、7、4 °C，末拍解除热锁，累计 0 J |
| `smooth` | 拍1 实推 8 N，x=1 m、v=1 m/s。拍2 载荷 (0,8) N、气隙 (6,2) mm，未触地，累计 24 J |
| `restart` | 拍2 载荷 (0,8) N、气隙 (6,1) mm、梁 b 和 r 均为 (−1,1)，原地 LATCHED，实推和实耗为零。拍3 卸载 W=0、气隙 (7,4) mm。拍4…7 收拍残振依次 (−1/2,−3/2)、(0,−1)、(1/4,−1/4)、(1/4,1/4) mm/拍，计数 0、0、1、2。拍7 在 x=1 m 转 ARMED。拍8 实推 8 N，空载行至 x=2 m，转 RUNNING，累计 16 J |
| `hold-reset` | 拍6…8 的计数为 1、0、1，累计 8 J |
| `coil-cold` / `coil-hot` | A 电流 8 A、吸力 4 N、裕量 0 N，温升分别为 5、8 °C，后者恰进入热锁 |
| `drive-ok` / `drive-dropout` | 分别为 (4,4) / (4,0) A，24 / 12 W，6 / 3 N |
| `drive-back-emf` / `drive-zero` | 前者两段均以 1 A 抵消 1 A 等效反电势、6 W 而实推零；后者零预算、零功率、零推力 |
| `beam-ok` / `beam-contact` | 气隙分别为 (6,2) / (6,1) mm，后者恰触地 |

演示使用专属 `demo-*` 场景，重复运行取回原回执且事实数量保持一致。故障恢复测试在复起案拍6写入首条线圈凭证后引发异常，重开仍在拍5、计数0，同键重试仅入账一次。

## 后续边界

1. 多节车增加支点并协调跨车支承。
2. 梁格增加跨节点振型和边界条件。
3. 双源气隙观测校验时标与故障分歧。
4. 低速再生把制动能量分给储能或耗散。
5. 分区母线支持隔离及跨区转供。
6. 相邻电磁铁共享冷却并计算互热。
7. 支承垫求接触次序、压缩和反力。
8. 多段失相后的同步重捕获及跳段接力。
