# pairwise-dynamic-form-rows

## 领域

应用开发

## 主题

动态表单行增删

## 说明

行按稳定标识、序号按位置重排、错误按标识映射。

## 目录

- `web/__init__.py`
- `web/dynamicrows.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_dynamicrows.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现说明（六项修复）

`web/dynamicrows.py` 把前端动态表单的六类缺陷实现为纯标准库的内存状态机
（`DynamicForm` + `Field` / `Row` / `Section` / `IdAllocator` /
`SubmitGateway`），15 个入口全部有真实逻辑，`fn(1)` 契约调用与无参调用
都返回 JSON 安全的结果字典。

六个修复点与入口、核心机制的对应：

| 题目修复原则 | 入口 | 机制 |
| --- | --- | --- |
| 行按稳定标识 | `dfr_stable_id` | `IdAllocator` 发放单调不复用的 `row_id`；渲染 `key=row_id`，数据/错误按 id 绑定；附下标 key 错位对照模拟 |
| 序号按位置重排 | `dfr_index_reorder` | `seq = order.index(row_id)+1` 每次渲染现算，删除/新增后连续，标识不变 |
| 校验按全量字段 | `dfr_validate_all` | `validate_all` 遍历全部行，折叠段不过滤；`validate_visible_only` 保留旧路径作对照；提交拦截并自动展开错误段 |
| 添加按单次触发 | `dfr_add_once` | `click_add` 激活锁合并同一突发内的连点，`release_add` 复位；分配器单调唯一，绕过锁也不会共用标识 |
| 空态按行数显示 | `dfr_empty_state` | `empty_state.visible = (len(order)==0)`，删光最后一行给出文案与添加入口 |
| 错误按标识映射 | `dfr_error_map` | 错误记录携带 `row_id`，渲染按 id 取错；附旧下标映射落到错误行的对照 |

九个生命周期入口：`load_dynamicrows`（载入标准十行场景或状态字典）、
`build_dynamicrows`（构造场景并汇总 6/6 需求核验）、`render_dynamicrows`
（视图模型 + 文本清单）、`validate_dynamicrows`（19 条不变量自检，
`{"ok": true, "checks": [...]}`）、`metrics_dynamicrows`（事件计数）、
`audit_dynamicrows`（单调序号事件流）、`fallback_dynamicrows`（通道故障时
本地全量校验拦截空值、合法载荷排队、恢复后补发）、
`determinism_dynamicrows`（两次脚本会话状态完全一致）、
`replay_dynamicrows`（事件流重建状态且可继续操作）。

验证：

```bash
python3 -m pytest -q
# 59 passed：原有 15 个契约用例 + tests/test_dynamicrows_fixes.py 的 44 个回归断言
python3 -c "import web.dynamicrows as m; print(m.validate_dynamicrows(1)['passed'])"
# 19
```

`web/dynamic_form.html` 是同一套修复原则的可运行浏览器演示（原生 HTML/CSS/JS，
无外部依赖）：十行三段、联系信息段默认收起且含两个空必填；打开后直接点
“提交”可看到折叠行错误被全量校验报出并自动展开；快速双击“添加一行”只
产生一行；删光所有行出现空态；每条错误按稳定行 id 定位。
