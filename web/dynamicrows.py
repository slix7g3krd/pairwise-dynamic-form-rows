"""动态表单行引擎（pairwise-dynamic-form-rows）。

题目描述的是一个前端动态表单的六类缺陷，仓库基线只给出 Python 桩函数，
因此这里把前端交互语义实现为一个纯标准库的内存状态机：

1. 行按稳定标识（dfr_stable_id）
   每一行拥有不可变的 ``row_id``（单调分配器发放，永不按数组长度/下标
   派生），渲染 key、数据绑定、错误映射全部以它为准。删除中间行后，
   幸存行的输入内容跟随自己的标识，不会错位到相邻行。

2. 序号按位置重排（dfr_index_reorder）
   序号（页面上的 1、2、3……）不存储、不复用，每次渲染都按当前
   ``order`` 的位置派生 ``seq = position + 1``。增删之后序号必然连续，
   与稳定标识互不影响。

3. 校验按全量字段（dfr_validate_all）
   ``validate_all`` 遍历 ``order`` 中的每一行、每一个字段，完全忽略
   折叠/收起状态；被收起的段里的空必填值同样会产生错误，提交被拦截，
   空值不会进入载荷。旧的“只校验可见行”路径保留为
   ``validate_visible_only`` 用于对照。

4. 添加按单次触发（dfr_add_once）
   ``click_add`` 是带激活锁的单次触发入口：同一轮快速连点的第二次及
   以后只做幂等去重，不会再产生行；锁在 ``release_add``（对应按钮
   重新可用/冷却结束）后复位。底层标识分配器本身单调唯一，即使绕过
   触发锁直接 ``add_row``，也不可能两行共用一个标识。

5. 空态按行数显示（dfr_empty_state）
   ``empty_state`` 的可见性只由 ``len(order) == 0`` 决定；删掉最后一行
   后渲染模型立即带空态文案与“添加一行”入口，重新添加后空态消失。

6. 错误按标识映射（dfr_error_map）
   校验错误是 ``{"row_id", "field", "message", ...}`` 记录，渲染时按
   ``row_id`` 挂到对应行；删除/重排只改变位置与序号，不改变错误归属。
   按旧下标映射会把错误落到重排后的错误行上，模块里保留了这套旧逻辑
   的对照模拟。

其余九个入口构成 load / build / render / validate / metrics / audit /
fallback / determinism / replay 流水线，全部返回 JSON 安全的普通字典，
并且对 ``fn(1)`` 契约调用与无参调用都给出真实运行结果。
"""

from __future__ import annotations

import itertools
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 六个修复点的稳定键，顺序即题目给出的顺序。
FIX_KEYS: Tuple[str, ...] = (
    "stable_id",
    "index_reorder",
    "validate_all",
    "add_once",
    "empty_state",
    "error_map",
)

_DEFAULT_FIELD_NAME = "名称"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def is_blank(value: Any) -> bool:
    """空值判定：None 或去掉空白后为空字符串。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _as_dict(value: Any) -> Optional[Dict[str, Any]]:
    return dict(value) if isinstance(value, Mapping) else None


# ---------------------------------------------------------------------------
# 稳定标识分配器
# ---------------------------------------------------------------------------


class IdAllocator:
    """单调递增的行标识分配器。

    标识形如 ``dfr-row-0001``，只增不复用、不依赖当前行数，因此删除任意
    行、快速连点或重放事件流都不会让两行拿到同一个标识。
    """

    def __init__(self, prefix: str = "dfr-row", width: int = 4, start: int = 1) -> None:
        self.prefix = prefix
        self.width = max(1, width)
        self._next = start

    def next_id(self) -> str:
        rid = f"{self.prefix}-{self._next:0{self.width}d}"
        self._next += 1
        return rid

    def sync_to(self, existing_ids: Sequence[str]) -> None:
        """根据已有标识把计数器推到最大后缀之后（重放/载入用）。"""
        peak = 0
        marker = f"{self.prefix}-"
        for rid in existing_ids:
            text = str(rid)
            if text.startswith(marker):
                suffix = text[len(marker):]
                if suffix.isdigit():
                    peak = max(peak, int(suffix))
        self._next = max(self._next, peak + 1)

    def to_state(self) -> Dict[str, Any]:
        return {"prefix": self.prefix, "width": self.width, "next": self._next}

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "IdAllocator":
        return cls(
            prefix=str(state.get("prefix", "dfr-row")),
            width=int(state.get("width", 4)),
            start=int(state.get("next", 1)),
        )


# ---------------------------------------------------------------------------
# 提交通道与降级
# ---------------------------------------------------------------------------


class GatewayError(RuntimeError):
    """提交通道不可用（模拟网络/后端故障）。"""


class SubmitGateway:
    """模拟行数据提交接口；``down=True`` 时每次提交都失败。"""

    def __init__(self, down: bool = False) -> None:
        self.down = down
        self.calls: List[Dict[str, Any]] = []
        self.accepted: List[Dict[str, Any]] = []

    def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        if self.down:
            raise GatewayError("提交通道不可用")
        self.accepted.append(payload)
        return {"ok": True, "accepted_rows": len(payload.get("rows", []))}

    def recover(self) -> None:
        self.down = False


# ---------------------------------------------------------------------------
# 表单数据结构
# ---------------------------------------------------------------------------


@dataclass
class Field:
    """一行中的一个输入控件定义与当前值。"""

    name: str
    label: str
    value: Any = ""
    required: bool = False
    kind: str = "text"  # text / email / number

    def validate(self) -> Optional[str]:
        """返回错误文案；None 表示通过。"""
        if self.required and is_blank(self.value):
            return f"{self.label}不能为空"
        if not is_blank(self.value):
            text = str(self.value).strip()
            if self.kind == "email" and not _EMAIL_RE.match(text):
                return f"{self.label}格式不正确"
            if self.kind == "number":
                try:
                    float(text)
                except ValueError:
                    return f"{self.label}必须是数字"
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "value": self.value,
            "required": self.required,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Field":
        return cls(
            name=str(data["name"]),
            label=str(data.get("label", data["name"])),
            value=data.get("value", ""),
            required=bool(data.get("required", False)),
            kind=str(data.get("kind", "text")),
        )


@dataclass
class Section:
    """可收起的分段（一段包含若干行）。"""

    id: str
    title: str
    collapsed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "title": self.title, "collapsed": self.collapsed}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Section":
        return cls(
            id=str(data["id"]),
            title=str(data.get("title", data["id"])),
            collapsed=bool(data.get("collapsed", False)),
        )


@dataclass
class Row:
    """一条动态行；``id`` 是永不改变的稳定标识。"""

    id: str
    fields: Dict[str, Field]
    section_id: Optional[str] = None
    collapsed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "section_id": self.section_id,
            "collapsed": self.collapsed,
            "fields": {name: field.to_dict() for name, field in self.fields.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Row":
        raw_fields = data.get("fields", {})
        fields: Dict[str, Field] = {}
        if isinstance(raw_fields, Mapping):
            for name, fdata in raw_fields.items():
                fields[name] = (
                    fdata if isinstance(fdata, Field) else Field.from_dict(fdata)
                )
        elif isinstance(raw_fields, Sequence):
            for fdata in raw_fields:
                field = fdata if isinstance(fdata, Field) else Field.from_dict(fdata)
                fields[field.name] = field
        return cls(
            id=str(data["id"]),
            fields=fields,
            section_id=data.get("section_id"),
            collapsed=bool(data.get("collapsed", False)),
        )


# ---------------------------------------------------------------------------
# 动态表单状态机
# ---------------------------------------------------------------------------


class DynamicForm:
    """动态表单的权威状态与全部操作。

    权威数据按稳定 ``row_id`` 存放在 :attr:`rows`；显示顺序单独保存在
    :attr:`order`，序号始终由 ``order`` 的位置派生。事件流 :attr:`events`
    带单调序号，可用于审计与重放。
    """

    def __init__(
        self,
        schema: Optional[Sequence[Field]] = None,
        gateway: Optional[SubmitGateway] = None,
        allocator: Optional[IdAllocator] = None,
    ) -> None:
        self.schema: List[Field] = [
            Field(name=f.name, label=f.label, value=f.value,
                  required=f.required, kind=f.kind)
            for f in (schema or [Field(_DEFAULT_FIELD_NAME, _DEFAULT_FIELD_NAME, required=True)])
        ]
        self.sections: Dict[str, Section] = {}
        self.section_order: List[str] = []
        self.rows: Dict[str, Row] = {}
        self.order: List[str] = []
        self.errors: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.outbox: List[Dict[str, Any]] = []
        self.gateway = gateway
        self.ids = allocator or IdAllocator()
        self.add_locked = False
        self.last_added_id: Optional[str] = None
        self._clock = itertools.count(1)

    @property
    def row_count(self) -> int:
        return len(self.order)

    # ----- 事件与指标 -----------------------------------------------------

    def audit(self, kind: str, **payload: Any) -> Dict[str, Any]:
        event = {"seq": next(self._clock), "kind": kind, **payload}
        self.events.append(event)
        return event

    def metrics(self) -> Dict[str, int]:
        counts = Counter(event["kind"] for event in self.events)
        errors_found = sum(
            int(event.get("error_count", 0))
            for event in self.events
            if event["kind"] == "validate.run"
        )
        return {
            "row_count": len(self.order),
            "rows_added": counts["row.added"],
            "rows_removed": counts["row.removed"],
            "add_clicks": counts["add.click"],
            "duplicate_adds_blocked": counts["add.trigger_dedup"],
            "add_releases": counts["add.released"],
            "sequence_renumbers": counts["sequence.renumbered"],
            "field_updates": counts["field.updated"],
            "section_collapses": counts["section.collapsed"],
            "section_expands": counts["section.expanded"],
            "validations": counts["validate.run"],
            "validation_errors_found": errors_found,
            "submits_blocked": counts["submit.blocked"],
            "submits_sent": counts["submit.sent"],
            "submits_queued": counts["submit.queued"],
            "outbox_pending": len(self.outbox),
            "empty_states_shown": counts["empty.shown"],
            "events_total": len(self.events),
        }

    # ----- 分段 -----------------------------------------------------------

    def add_section(self, section_id: str, title: str, collapsed: bool = False) -> Section:
        if section_id in self.sections:
            return self.sections[section_id]
        section = Section(id=section_id, title=title, collapsed=collapsed)
        self.sections[section_id] = section
        self.section_order.append(section_id)
        self.audit(
            "section.added",
            section_id=section_id,
            title=title,
            collapsed=collapsed,
        )
        return section

    def set_section_collapsed(self, section_id: str, collapsed: bool) -> Section:
        section = self.sections.get(section_id)
        if section is None:
            raise KeyError(f"未知分段标识: {section_id!r}")
        section.collapsed = collapsed
        self.audit(
            "section.collapsed" if collapsed else "section.expanded",
            section_id=section_id,
            collapsed=collapsed,
        )
        return section

    # ----- 行的增删改 -----------------------------------------------------

    def _coerce_fields(self, values: Any) -> List[Field]:
        """把多种入参形态归一化为 Field 列表。"""
        if values is None:
            return [
                Field(name=f.name, label=f.label, value="",
                      required=f.required, kind=f.kind)
                for f in self.schema
            ]
        if isinstance(values, Field):
            return [Field(name=values.name, label=values.label, value=values.value,
                          required=values.required, kind=values.kind)]
        if isinstance(values, Mapping):
            schema_by_name = {f.name: f for f in self.schema}
            fields: List[Field] = []
            for name, value in values.items():
                proto = schema_by_name.get(str(name))
                if proto is not None:
                    fields.append(Field(
                        name=proto.name, label=proto.label, value=value,
                        required=proto.required, kind=proto.kind,
                    ))
                else:
                    fields.append(Field(name=str(name), label=str(name), value=value))
            return fields
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            fields = []
            for item in values:
                if isinstance(item, Field):
                    fields.append(Field(
                        name=item.name, label=item.label, value=item.value,
                        required=item.required, kind=item.kind,
                    ))
                elif isinstance(item, Mapping):
                    fields.append(Field.from_dict(item))
            return fields
        return [Field(name=_DEFAULT_FIELD_NAME, label=_DEFAULT_FIELD_NAME, value=values)]

    def add_row(
        self,
        values: Any = None,
        *,
        row_id: Optional[str] = None,
        section_id: Optional[str] = None,
        collapsed: bool = False,
        guarded: bool = False,
    ) -> Row:
        """新增一行，返回新建的 Row。标识由分配器发放或显式指定（重放用）。"""
        rid = row_id or self.ids.next_id()
        if rid in self.rows:
            raise ValueError(f"行标识重复，拒绝写入: {rid!r}")
        fields = {f.name: f for f in self._coerce_fields(values)}
        row = Row(id=rid, fields=fields, section_id=section_id, collapsed=collapsed)
        was_empty = not self.order
        self.rows[rid] = row
        self.order.append(rid)
        self.audit(
            "row.added",
            row_id=rid,
            section_id=section_id,
            collapsed=collapsed,
            guarded=guarded,
            fields=[f.to_dict() for f in fields.values()],
        )
        if was_empty:
            self.audit("empty.hidden", row_count=1)
        return row

    def click_add(self, values: Any = None) -> Dict[str, Any]:
        """“添加一行”按钮的单次触发入口（带激活锁）。

        同一激活窗口内的重复点击被去重：第一次真正建行走 :meth:`add_row`
        并上锁；后续点击返回 ``dedup=True``，不再产生行。调用
        :meth:`release_add` 表示本次点击突发结束、按钮重新可用。
        """
        self.audit("add.click", locked=self.add_locked)
        if self.add_locked:
            self.audit(
                "add.trigger_dedup",
                last_row_id=self.last_added_id,
                row_count=len(self.order),
            )
            return {
                "ok": True,
                "dedup": True,
                "row_id": self.last_added_id,
                "row_count": len(self.order),
                "message": "重复触发已合并为一次添加",
            }
        row = self.add_row(values=values, guarded=True)
        self.add_locked = True
        self.last_added_id = row.id
        return {
            "ok": True,
            "dedup": False,
            "row_id": row.id,
            "row": row.to_dict(),
            "row_count": len(self.order),
        }

    def release_add(self) -> None:
        """结束本次添加激活窗口（对应按钮冷却结束/重新启用）。"""
        self.add_locked = False
        self.audit("add.released", row_count=len(self.order))

    def remove_row(self, row_id: str) -> Dict[str, Any]:
        """按稳定标识删除行；序号随后续渲染按位置重排。"""
        row = self.rows.get(row_id)
        if row is None:
            return {"ok": False, "error": f"未知行标识: {row_id!r}", "row_id": row_id}
        position = self.order.index(row_id)
        self.rows.pop(row_id)
        self.order.remove(row_id)
        # 错误按标识归属，行删除后其错误一并移除（下次提交全量重算）。
        self.errors = [e for e in self.errors if e["row_id"] != row_id]
        self.audit(
            "row.removed",
            row_id=row_id,
            position=position,
            sequence=self.sequence(),
        )
        self.audit("sequence.renumbered", sequence=self.sequence())
        if not self.order:
            self.audit("empty.shown", row_count=0)
        return {
            "ok": True,
            "removed_id": row_id,
            "position": position,
            "sequence": self.sequence(),
            "empty_state": self.empty_state(),
        }

    def update_field(self, row_id: str, field_name: str, value: Any) -> Dict[str, Any]:
        row = self.rows.get(row_id)
        if row is None:
            return {"ok": False, "error": f"未知行标识: {row_id!r}"}
        field = row.fields.get(field_name)
        if field is None:
            field = Field(name=field_name, label=field_name, value=value)
            row.fields[field_name] = field
        field.value = value
        # 值已变化：清掉该字段上一次的错误，避免旧错误粘在已修正的行上。
        self.errors = [
            e for e in self.errors
            if not (e["row_id"] == row_id and e["field"] == field_name)
        ]
        self.audit("field.updated", row_id=row_id, field=field_name, value=value)
        return {"ok": True, "row_id": row_id, "field": field_name, "value": value}

    def toggle_row_collapsed(self, row_id: str, collapsed: Optional[bool] = None) -> Dict[str, Any]:
        row = self.rows.get(row_id)
        if row is None:
            return {"ok": False, "error": f"未知行标识: {row_id!r}"}
        row.collapsed = (not row.collapsed) if collapsed is None else collapsed
        self.audit(
            "row.collapsed" if row.collapsed else "row.expanded",
            row_id=row_id,
            collapsed=row.collapsed,
        )
        return {"ok": True, "row_id": row_id, "collapsed": row.collapsed}

    # ----- 位置派生视图 ---------------------------------------------------

    def sequence(self) -> List[Dict[str, Any]]:
        """序号视图：seq 永远等于当前位置 + 1。"""
        return [
            {"row_id": rid, "position": index, "seq": index + 1}
            for index, rid in enumerate(self.order)
        ]

    def is_row_visible(self, row: Row) -> bool:
        if row.collapsed:
            return False
        if row.section_id is not None:
            section = self.sections.get(row.section_id)
            if section is not None and section.collapsed:
                return False
        return True

    def visible_order(self) -> List[str]:
        return [rid for rid in self.order if self.is_row_visible(self.rows[rid])]

    def empty_state(self) -> Dict[str, Any]:
        """空态只按当前行数显示。"""
        count = len(self.order)
        return {
            "visible": count == 0,
            "row_count": count,
            "icon": "empty-dynamic-rows",
            "title": "还没有任何行",
            "message": "当前表单没有可填写的行，点击“添加一行”创建第一行。",
            "cta_label": "添加一行",
            "action": "add_row",
        }

    def error_map(self, errors: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, List[Dict[str, Any]]]:
        source = list(self.errors if errors is None else errors)
        return {
            rid: [dict(e) for e in source if e.get("row_id") == rid]
            for rid in self.order
            if any(e.get("row_id") == rid for e in source)
        }

    # ----- 校验：全量 vs 旧的可见-only ------------------------------------

    def _validate_targets(self, target_ids: Sequence[str]) -> Dict[str, Any]:
        errors: List[Dict[str, Any]] = []
        fields_checked = 0
        for rid in target_ids:
            row = self.rows[rid]
            position = self.order.index(rid)
            for field in row.fields.values():
                fields_checked += 1
                message = field.validate()
                if message is not None:
                    errors.append({
                        "row_id": rid,
                        "seq": position + 1,  # 仅作展示快照；归属以 row_id 为准
                        "position": position,
                        "field": field.name,
                        "label": field.label,
                        "message": message,
                    })
        row_ids = list(target_ids)
        return {
            "ok": not errors,
            "valid": not errors,
            "rows_checked": len(row_ids),
            "fields_checked": fields_checked,
            "error_count": len(errors),
            "errors": errors,
            "error_ids": [e["row_id"] for e in errors],
            "error_map": self.error_map(errors),
        }

    def validate_all(self) -> Dict[str, Any]:
        """全量校验：所有行、所有字段，折叠状态不参与过滤。"""
        report = self._validate_targets(self.order)
        self.errors = report["errors"]
        self.audit(
            "validate.run",
            scope="all",
            rows_checked=report["rows_checked"],
            fields_checked=report["fields_checked"],
            error_count=report["error_count"],
        )
        return report

    def validate_visible_only(self) -> Dict[str, Any]:
        """旧实现对照：只校验未收起的行（折叠段内的空值会漏检）。"""
        report = self._validate_targets(self.visible_order())
        self.audit(
            "validate.run",
            scope="visible_only",
            rows_checked=report["rows_checked"],
            fields_checked=report["fields_checked"],
            error_count=report["error_count"],
        )
        return report

    # ----- 渲染视图模型 ---------------------------------------------------

    def render(self) -> Dict[str, Any]:
        seq_by_id = {item["row_id"]: item["seq"] for item in self.sequence()}
        rows_view: List[Dict[str, Any]] = []
        for index, rid in enumerate(self.order):
            row = self.rows[rid]
            row_errors = [e for e in self.errors if e["row_id"] == rid]
            fields_view = []
            for field in row.fields.values():
                field_error = next(
                    (e["message"] for e in row_errors if e["field"] == field.name),
                    None,
                )
                fields_view.append({
                    "name": field.name,
                    "label": field.label,
                    "value": field.value,
                    "required": field.required,
                    "kind": field.kind,
                    "error": field_error,
                })
            rows_view.append({
                "key": rid,  # 关键：渲染 key 永远是稳定标识，不是下标
                "row_id": rid,
                "seq": seq_by_id[rid],
                "position": index,
                "section_id": row.section_id,
                "collapsed": row.collapsed,
                "visible": self.is_row_visible(row),
                "fields": fields_view,
                "errors": row_errors,
            })
        sections_view = []
        for sid in self.section_order:
            section = self.sections[sid]
            member_ids = [rid for rid in self.order if self.rows[rid].section_id == sid]
            sections_view.append({
                "id": section.id,
                "title": section.title,
                "collapsed": section.collapsed,
                "row_ids": member_ids,
                "row_count": len(member_ids),
                "visible_row_count": sum(
                    1 for rid in member_ids if self.is_row_visible(self.rows[rid])
                ),
            })
        return {
            "rows": rows_view,
            "sections": sections_view,
            "sequence": self.sequence(),
            "empty_state": self.empty_state(),
            "error_map": self.error_map(),
            "error_count": len(self.errors),
            "row_count": len(self.order),
        }

    def render_text(self) -> str:
        """人类可读的序号清单（探针/日志用）。"""
        view = self.render()
        lines = [f"动态表单：共 {view['row_count']} 行；空态：{'是' if view['empty_state']['visible'] else '否'}"]
        for row in view["rows"]:
            values = "，".join(
                f"{f['label']}={'' if is_blank(f['value']) else f['value']!r}"
                for f in row["fields"]
            )
            flag = " [已收起]" if not row["visible"] else ""
            err = f" ⚠ {';'.join(e['message'] for e in row['errors'])}" if row["errors"] else ""
            lines.append(f"[{row['seq']}] key={row['key']}{flag} {values}{err}")
        for section in view["sections"]:
            if section["collapsed"]:
                lines.append(
                    f"分段 {section['title']}（{section['id']}）已收起，"
                    f"含 {section['row_count']} 行（校验不跳过）"
                )
        return "\n".join(lines)

    # ----- 提交与降级 -----------------------------------------------------

    def build_payload(self) -> Dict[str, Any]:
        """构造提交载荷：包含全部行（含折叠段），标识用稳定 row_id。"""
        return {
            "form": "dynamic-rows",
            "version": 1,
            "rows": [
                {
                    "id": rid,
                    "section_id": self.rows[rid].section_id,
                    "fields": {
                        name: field.value for name, field in self.rows[rid].fields.items()
                    },
                }
                for rid in self.order
            ],
        }

    def _expand_error_containers(self) -> List[str]:
        expanded: List[str] = []
        for error in self.errors:
            row = self.rows.get(error["row_id"])
            if row is None:
                continue
            if row.collapsed:
                row.collapsed = False
                self.audit("row.expanded", row_id=row.id, reason="validation_error")
                expanded.append(row.id)
            if row.section_id is not None:
                section = self.sections.get(row.section_id)
                if section is not None and section.collapsed:
                    self.set_section_collapsed(row.section_id, False)
                    if section.id not in expanded:
                        expanded.append(section.id)
        return expanded

    def submit(self) -> Dict[str, Any]:
        """提交：先全量校验；有错误则按标识回报并自动展开错误容器。"""
        report = self.validate_all()
        if report["error_count"] > 0:
            expanded = self._expand_error_containers()
            self.audit(
                "submit.blocked",
                error_count=report["error_count"],
                error_row_ids=report["error_ids"],
                auto_expanded=expanded,
            )
            first = self.errors[0] if self.errors else None
            return {
                "ok": False,
                "submitted": False,
                "reason": "validation_failed",
                "errors": self.errors,
                "error_map": self.error_map(),
                "first_error": first,
                "auto_expanded": expanded,
                "validation": {
                    "rows_checked": report["rows_checked"],
                    "fields_checked": report["fields_checked"],
                    "error_count": report["error_count"],
                },
            }
        payload = self.build_payload()
        if self.gateway is None:
            self.audit("submit.sent", scope="local", row_count=len(payload["rows"]))
            return {"ok": True, "submitted": True, "payload": payload, "gateway": None}
        try:
            response = self.gateway.submit(payload)
        except GatewayError as exc:
            self.outbox.append(payload)
            self.audit("submit.queued", reason=str(exc), outbox_size=len(self.outbox))
            return {
                "ok": True,
                "submitted": False,
                "queued": True,
                "error": str(exc),
                "outbox_size": len(self.outbox),
                "payload": payload,
            }
        self.audit("submit.sent", scope="gateway", row_count=len(payload["rows"]))
        return {"ok": True, "submitted": True, "payload": payload, "gateway": response}

    def flush_outbox(self) -> Dict[str, Any]:
        """通道恢复后补发降级期间排队的载荷。"""
        sent = 0
        still: List[Dict[str, Any]] = []
        for payload in self.outbox:
            if self.gateway is None:
                still.append(payload)
                continue
            try:
                self.gateway.submit(payload)
                sent += 1
                self.audit("submit.sent", scope="outbox_retry",
                           row_count=len(payload.get("rows", [])))
            except GatewayError:
                still.append(payload)
        self.outbox = still
        return {"ok": not still, "sent": sent, "outbox_pending": len(self.outbox)}

    # ----- 序列化 / 重放 --------------------------------------------------

    def domain_state(self) -> Dict[str, Any]:
        """领域状态快照（JSON 安全），用于确定性比较与重放基线。"""
        return {
            "schema": [f.to_dict() for f in self.schema],
            "sections": [section.to_dict() for section in self.sections.values()],
            "section_order": list(self.section_order),
            "rows": {rid: self.rows[rid].to_dict() for rid in self.order},
            "order": list(self.order),
            "errors": [dict(e) for e in self.errors],
            "outbox": [dict(payload) for payload in self.outbox],
            "last_added_id": self.last_added_id,
        }

    def serialize(self) -> Dict[str, Any]:
        state = self.domain_state()
        state["allocator"] = self.ids.to_state()
        state["events"] = list(self.events)
        return state

    @classmethod
    def from_dict(cls, state: Mapping[str, Any], gateway: Optional[SubmitGateway] = None) -> "DynamicForm":
        form = cls(gateway=gateway)
        schema_data = state.get("schema")
        if isinstance(schema_data, Sequence) and not isinstance(schema_data, (str, bytes)) and schema_data:
            form.schema = [Field.from_dict(item) for item in schema_data]
        for section_data in state.get("sections", []):
            section = Section.from_dict(section_data)
            form.sections[section.id] = section
            form.section_order.append(section.id)
        raw_rows = state.get("rows", {})
        if isinstance(raw_rows, Mapping):
            for rid, row_data in raw_rows.items():
                row = Row.from_dict(row_data) if isinstance(row_data, Mapping) else row_data
                form.rows[row.id] = row
        form.order = [str(rid) for rid in state.get("order", list(form.rows.keys()))]
        form.errors = [dict(e) for e in state.get("errors", [])]
        form.outbox = [dict(p) for p in state.get("outbox", [])]
        form.last_added_id = state.get("last_added_id")
        allocator_state = state.get("allocator")
        if isinstance(allocator_state, Mapping):
            form.ids = IdAllocator.from_state(allocator_state)
        else:
            form.ids.sync_to(form.order)
        return form

    @classmethod
    def replay(cls, events: Sequence[Mapping[str, Any]], base: Optional["DynamicForm"] = None) -> "DynamicForm":
        """按事件流重建表单状态；事件载荷包含足够的建 row 信息。"""
        if base is not None:
            form = cls.from_dict(base.domain_state(), gateway=base.gateway)
        else:
            form = cls()
        schema_seeded = base is not None
        for event in events:
            kind = event.get("kind")
            if kind == "section.added":
                form.add_section(
                    str(event["section_id"]),
                    str(event.get("title", event["section_id"])),
                    bool(event.get("collapsed", False)),
                )
            elif kind in ("section.collapsed", "section.expanded"):
                sid = event.get("section_id")
                if sid in form.sections:
                    form.set_section_collapsed(sid, bool(event.get("collapsed", kind == "section.collapsed")))
            elif kind == "row.added":
                field_snapshots = event.get("fields")
                if not schema_seeded and isinstance(field_snapshots, Sequence) and field_snapshots:
                    # 事件流自带行字段快照：据此还原表单字段 schema 原型。
                    form.schema = [
                        Field(
                            name=str(fdata["name"]),
                            label=str(fdata.get("label", fdata["name"])),
                            required=bool(fdata.get("required", False)),
                            kind=str(fdata.get("kind", "text")),
                        )
                        for fdata in field_snapshots
                        if isinstance(fdata, Mapping)
                    ]
                    schema_seeded = True
                form.add_row(
                    values=field_snapshots,
                    row_id=event.get("row_id"),
                    section_id=event.get("section_id"),
                    collapsed=bool(event.get("collapsed", False)),
                    guarded=bool(event.get("guarded", False)),
                )
                if event.get("guarded"):
                    form.last_added_id = event.get("row_id")
            elif kind == "row.removed":
                form.remove_row(str(event["row_id"]))
            elif kind == "field.updated":
                form.update_field(
                    str(event["row_id"]),
                    str(event["field"]),
                    event.get("value", ""),
                )
            elif kind in ("row.collapsed", "row.expanded"):
                row = form.rows.get(str(event["row_id"]))
                if row is not None:
                    row.collapsed = bool(event.get("collapsed", kind == "row.collapsed"))
            elif kind == "add.click":
                if event.get("row_id"):
                    form.last_added_id = event["row_id"]
            elif kind == "add.released":
                form.add_locked = False
            elif kind == "validate.run":
                form.validate_all()
            # submit.* / add.trigger_dedup / empty.* / sequence.renumbered
            # 都是派生或观测事件，不改变权威领域状态。
        form.ids.sync_to(form.order)
        return form

    def summary(self) -> Dict[str, int]:
        return {
            "row_count": len(self.order),
            "section_count": len(self.sections),
            "field_count": sum(len(row.fields) for row in self.rows.values()),
            "error_count": len(self.errors),
            "outbox_pending": len(self.outbox),
            "event_count": len(self.events),
        }


# ---------------------------------------------------------------------------
# 旧实现缺陷的对照模拟（让六个修复前后的差异可计算、可断言）
# ---------------------------------------------------------------------------


def simulate_index_key_reuse(
    values: Sequence[Any], delete_position: int
) -> Dict[str, Any]:
    """模拟旧实现“输入控件按下标作为 key”在删除中间行后的错位。

    新列表的子节点 key 仍是 0..n-2；React 按 key 复用同一下标的输入
    实例，非受控输入保留删除前的显示值。于是新位置 p 上的框显示的是
    旧下标 p 的内容，而权威数据已经是重排后的行。
    """
    old_display = [str(v) for v in values]
    display = old_display[: max(0, len(old_display) - 1)]
    expected = [str(v) for i, v in enumerate(values) if i != delete_position]
    misplaced = [
        i for i, (shown, truth) in enumerate(zip(display, expected)) if shown != truth
    ]
    return {
        "mode": "index-key",
        "delete_position": delete_position,
        "display": display,
        "expected": expected,
        "misplaced_positions": misplaced,
        "content_shift": bool(misplaced),
    }


def simulate_stable_key_reuse(
    ids: Sequence[str], values: Sequence[Any], removed_id: str
) -> Dict[str, Any]:
    """模拟新实现“按稳定标识作为 key”：被删行的输入卸载，其余各随其 id。"""
    by_id = {rid: str(v) for rid, v in zip(ids, values)}
    new_order = [rid for rid in ids if rid != removed_id]
    display = [by_id[rid] for rid in new_order]
    return {
        "mode": "stable-id-key",
        "removed_id": removed_id,
        "display": display,
        "expected": list(display),
        "misplaced_positions": [],
        "content_shift": False,
    }


def simulate_naive_double_add() -> Dict[str, Any]:
    """复现旧缺陷：快速两次添加在同一批次读到同一个长度，两行共用标识。"""
    stale_length = 0  # 两次触发都基于尚未更新的同一份渲染状态
    first_id = f"row-{stale_length + 1}"
    second_id = f"row-{stale_length + 1}"
    store: Dict[str, Dict[str, str]] = {}
    store[first_id] = {"id": first_id, "name": "第一行内容"}
    store[second_id] = {"id": second_id, "name": "第二行内容"}  # 同标识互相覆盖
    return {
        "generated_ids": [first_id, second_id],
        "shared_id": first_id == second_id,
        "store_values": list(store.values()),
        "overwritten": len(store) == 1 and store[first_id]["name"] == "第二行内容",
    }


# ---------------------------------------------------------------------------
# 标准场景工厂
# ---------------------------------------------------------------------------


def build_canonical_form() -> DynamicForm:
    """题目主场景：添加十行、分三段，收起“联系方式”段，其中两个必填为空。

    可见的 basic / extra 两段共 7 行全部已填；被收起的 contact 段 3 行中
    第 5、7 行为空。旧的可见-only 校验会认为全部通过，空值直接发出；
    全量校验必须报出这两个折叠行错误。
    """
    form = DynamicForm(schema=[Field("name", "名称", required=True)])
    form.add_section("basic", "基本信息")
    form.add_section("contact", "联系方式", collapsed=True)
    form.add_section("extra", "补充信息")
    specs: List[Tuple[str, str]] = [
        ("basic", "张三"),
        ("basic", "李四"),
        ("basic", "王五"),
        ("basic", "赵六"),
        ("contact", ""),
        ("contact", "13800000000"),
        ("contact", ""),
        ("extra", "钱七"),
        ("extra", "孙八"),
        ("extra", "周九"),
    ]
    for section_id, name in specs:
        form.add_row(section_id=section_id, values={"name": name})
    return form


def scripted_session() -> DynamicForm:
    """生命周期入口共用的确定性脚本会话（增删改、连点、折叠、校验、提交、空态）。"""
    form = DynamicForm(schema=[Field("name", "名称", required=True)])
    form.add_section("basic", "基本信息")
    form.add_section("contact", "联系方式", collapsed=True)
    form.add_section("extra", "补充信息")
    specs: List[Tuple[str, str]] = [
        ("basic", "张三"),
        ("basic", ""),
        ("basic", "李四"),
        ("basic", "王五"),
        ("contact", ""),
        ("contact", "13800000000"),
        ("contact", ""),
        ("extra", "赵六"),
        ("extra", ""),
        ("extra", "钱七"),
    ]
    row_ids: List[str] = []
    for section_id, name in specs:
        row_ids.append(form.add_row(section_id=section_id, values={"name": name}).id)

    # 快速双击添加：第一次建一行，第二次被单次触发锁去重。
    burst = form.click_add()
    burst_id = str(burst["row_id"])
    form.click_add()
    form.release_add()
    form.update_field(burst_id, "name", "快速添加行")

    # 删除 basic 段中间一行（李四），序号随后重排。
    form.remove_row(row_ids[2])
    form.update_field(row_ids[0], "name", "张三（已修改）")

    # 全量校验发现 4 个空必填（含折叠段 2 个），提交被拦截并自动展开。
    form.validate_all()
    form.submit()

    # 补齐全部空值后重新校验、提交成功（本地通道）。
    form.update_field(row_ids[1], "name", "张二")
    form.update_field(row_ids[4], "name", "客服甲")
    form.update_field(row_ids[6], "name", "客服乙")
    form.update_field(row_ids[8], "name", "赵九")
    form.validate_all()
    form.submit()

    # 删光所有行触发空态，再添加第一行让空态消失。
    for rid in list(form.order):
        form.remove_row(rid)
    form.render()
    form.click_add()
    form.release_add()
    return form


def _coerce_form_arg(args: Sequence[Any], kwargs: Mapping[str, Any]) -> Optional[DynamicForm]:
    """从入口参数里提取已有的 DynamicForm 或状态字典；``1`` 等契约参数忽略。"""
    for arg in list(args) + [kwargs.get("state"), kwargs.get("form")]:
        if isinstance(arg, DynamicForm):
            return arg
        state = _as_dict(arg)
        if state is not None and ("order" in state or "rows" in state):
            return DynamicForm.from_dict(state)
    return None


# ---------------------------------------------------------------------------
# 六个修复点的语义入口（契约测试以 fn(1) 调用；均返回带证据的报告字典）
# ---------------------------------------------------------------------------


def dfr_stable_id(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 1：行按稳定标识绑定，删除中间行后输入内容不串位。"""
    form = DynamicForm(schema=[Field("item", "条目", required=False)])
    ids = [
        form.add_row(values={"item": value}).id
        for value in ("alpha", "beta", "gamma")
    ]
    values = ["alpha", "beta", "gamma"]
    removed_id = ids[1]  # 删除中间行
    form.remove_row(removed_id)

    after_view = form.render()
    surviving = {row["row_id"]: row for row in after_view["rows"]}
    values_follow_id = (
        form.rows[ids[0]].fields["item"].value == "alpha"
        and form.rows[ids[2]].fields["item"].value == "gamma"
        and surviving[ids[2]]["fields"][0]["value"] == "gamma"
        and after_view["rows"][1]["key"] == ids[2]
    )
    index_demo = simulate_index_key_reuse(values, delete_position=1)
    stable_demo = simulate_stable_key_reuse(ids, values, removed_id)
    render_keys = [row["key"] for row in after_view["rows"]]

    fix_verified = bool(
        values_follow_id
        and render_keys == form.order
        and stable_demo["misplaced_positions"] == []
        and index_demo["content_shift"]
        and not stable_demo["content_shift"]
    )
    return {
        "ok": True,
        "fix": "stable_id",
        "fix_verified": fix_verified,
        "id_scheme": "monotonic-immutable-row-id",
        "ids_before": ids,
        "values_before": dict(zip(ids, values)),
        "removed_id": removed_id,
        "ids_after": form.order,
        "render_keys_after": render_keys,
        "keys_are_stable_ids": render_keys == form.order,
        "values_follow_id": values_follow_id,
        "index_key_demo": index_demo,
        "stable_key_demo": stable_demo,
        "no_content_shift": not stable_demo["content_shift"],
    }


def dfr_index_reorder(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 2：序号按位置重排，始终连续，标识不变。"""
    form = DynamicForm(schema=[Field("name", "名称", required=False)])
    ids = [form.add_row(values={"name": name}).id for name in ("A", "B", "C", "D")]
    before = form.sequence()
    removed = form.remove_row(ids[1])  # 删除位置 1 的中间行 B
    after_delete = form.sequence()
    seqs_after = [item["seq"] for item in after_delete]
    new_row = form.add_row(values={"name": "E"})
    after_add = form.sequence()
    seqs_after_add = [item["seq"] for item in after_add]

    renumbered = seqs_after == [1, 2, 3]
    continuous = seqs_after_add == [1, 2, 3, 4]
    ids_preserved = form.order[:3] == [ids[0], ids[2], ids[3]]
    return {
        "ok": True,
        "fix": "index_reorder",
        "fix_verified": bool(renumbered and continuous and ids_preserved),
        "before": before,
        "removed_id": ids[1],
        "after_delete": after_delete,
        "seqs_after_delete": seqs_after,
        "renumbered_continuously": renumbered,
        "ids_unchanged_after_delete": ids_preserved,
        "new_row_id": new_row.id,
        "after_add": after_add,
        "seqs_after_add": seqs_after_add,
        "continuous_after_add": continuous,
        "seq_derived_from_position": True,
    }


def dfr_validate_all(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 3：校验按全量字段，折叠段内的空值也必须被校验。"""
    form = build_canonical_form()
    collapsed_row_ids = [
        row.id for row in form.rows.values() if not form.is_row_visible(row)
    ]
    full = form.validate_all()
    legacy = form.validate_visible_only()

    collapsed_error_ids = [
        e["row_id"] for e in full["errors"] if e["row_id"] in collapsed_row_ids
    ]
    legacy_payload = form.build_payload()
    empty_payload_ids = [
        row["id"]
        for row in legacy_payload["rows"]
        if is_blank(row["fields"].get("name"))
    ]
    submit = form.submit()  # 全量校验拦截 + 自动展开含错误的折叠段

    flags = {
        "all_rows_checked": full["rows_checked"] == 10,
        "all_fields_checked": full["fields_checked"] == 10,
        "full_error_count_is_two": full["error_count"] == 2,
        "error_ids_are_collapsed_rows": full["error_ids"] == ["dfr-row-0005", "dfr-row-0007"],
        "collapsed_rows_traversed": len(collapsed_row_ids) == 3,
        "collapsed_errors_reported": sorted(collapsed_error_ids) == ["dfr-row-0005", "dfr-row-0007"],
        "legacy_checked_only_visible": legacy["rows_checked"] == 7,
        "legacy_misses_collapsed_empties": legacy["error_count"] == 0,
        "legacy_payload_contains_empty": sorted(empty_payload_ids) == ["dfr-row-0005", "dfr-row-0007"],
        "fixed_submit_blocked": submit["submitted"] is False,
        "auto_expanded_contact": "contact" in submit.get("auto_expanded", []),
        "no_empty_payload_sent": submit["submitted"] is False,
    }
    return {
        "ok": True,
        "fix": "validate_all",
        "fix_verified": all(flags.values()),
        "flags": flags,
        "full_validation": {
            "rows_checked": full["rows_checked"],
            "fields_checked": full["fields_checked"],
            "error_count": full["error_count"],
            "error_ids": full["error_ids"],
            "errors": full["errors"],
        },
        "legacy_visible_only": {
            "rows_checked": legacy["rows_checked"],
            "error_count": legacy["error_count"],
            "error_ids": legacy["error_ids"],
        },
        "collapsed_section_id": "contact",
        "collapsed_row_ids": collapsed_row_ids,
        "collapsed_error_ids": collapsed_error_ids,
        "legacy_payload_empty_row_ids": empty_payload_ids,
        "submit": {
            "submitted": submit["submitted"],
            "reason": submit.get("reason"),
            "auto_expanded": submit.get("auto_expanded"),
            "first_error": submit.get("first_error"),
        },
    }


def dfr_add_once(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 4：添加按单次触发，连点不产生重复行，标识绝不共用。"""
    form = DynamicForm()  # 默认 schema：一个必填“名称”字段
    first = form.click_add()
    second = form.click_add()  # 快速连点的第二次（同一激活窗口）
    rows_after_burst = form.row_count
    form.release_add()

    later = form.click_add()  # 冷却/重新可用后的真实点击
    form.release_add()

    direct_a = form.add_row(values={"name": "直加 A"})
    direct_b = form.add_row(values={"name": "直加 B"})

    all_ids = list(form.order)
    naive = simulate_naive_double_add()

    first_added = first["dedup"] is False and first["row_id"] is not None
    second_dedup = second["dedup"] is True and second["row_id"] == first["row_id"]
    later_new_id = later["dedup"] is False and later["row_id"] != first["row_id"]
    unique_ids = len(set(all_ids)) == len(all_ids) == 4
    direct_distinct = (
        direct_a.id != direct_b.id
        and direct_a.id not in (first["row_id"], later["row_id"])
        and direct_b.id not in (first["row_id"], later["row_id"], direct_a.id)
    )
    # 稳定分配器保证真实路径无碰撞；naive 对照必须复现旧缺陷。
    fix_verified = bool(
        first_added
        and second_dedup
        and rows_after_burst == 1
        and later_new_id
        and unique_ids
        and direct_distinct
        and naive["shared_id"] is True
        and naive["overwritten"] is True
    )
    return {
        "ok": True,
        "fix": "add_once",
        "fix_verified": fix_verified,
        "rapid_clicks_in_burst": 2,
        "rows_after_rapid_burst": rows_after_burst,
        "first_click": first,
        "second_click": second,
        "single_trigger": rows_after_burst == 1 and second_dedup,
        "later_click": later,
        "later_click_new_id": later_new_id,
        "direct_add_ids": [direct_a.id, direct_b.id],
        "all_row_ids": all_ids,
        "all_ids_unique": unique_ids,
        "no_shared_identity": unique_ids,
        "naive_double_add": naive,
        "double_click_guard": "activation-lock + monotonic-id-allocator",
    }


def dfr_empty_state(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 5：空态按行数显示，删光最后一行有明确提示与添加入口。"""
    form = DynamicForm(schema=[Field("name", "名称", required=False)])
    form.add_row(values={"name": "行一"})
    form.add_row(values={"name": "行二"})

    state_with_two = form.render()["empty_state"]
    form.remove_row("dfr-row-0001")
    state_with_one = form.render()["empty_state"]
    last_remove = form.remove_row("dfr-row-0002")
    state_with_zero = form.render()["empty_state"]

    form.click_add()
    form.release_add()
    state_after_add = form.render()["empty_state"]

    counts_trace = [2, 1, 0, 1]
    fix_verified = bool(
        state_with_two["visible"] is False
        and state_with_one["visible"] is False
        and state_with_zero["visible"] is True
        and bool(state_with_zero["message"])
        and bool(state_with_zero["cta_label"])
        and last_remove["empty_state"]["visible"] is True
        and state_after_add["visible"] is False
        and state_after_add["row_count"] == 1
    )
    return {
        "ok": True,
        "fix": "empty_state",
        "fix_verified": fix_verified,
        "counts_trace": counts_trace,
        "empty_state_with_two_rows": state_with_two,
        "empty_state_with_one_row": state_with_one,
        "empty_state_when_zero": state_with_zero,
        "last_remove_result_empty_state": last_remove["empty_state"],
        "empty_state_after_readd": state_after_add,
        "shown_only_when_zero": state_with_zero["visible"]
        and not state_with_two["visible"]
        and not state_with_one["visible"],
        "add_dismisses_empty": state_after_add["visible"] is False,
    }


def dfr_error_map(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """修复 6：错误按稳定标识映射；删除中间行重排后错误仍落到正确行。"""
    form = DynamicForm(schema=[Field("name", "名称", required=True)])
    id_a = form.add_row(values={"name": "Alice"}).id   # 0001 合法
    id_b = form.add_row(values={"name": "Bob"}).id     # 0002 合法（将被删除的中间行）
    id_c = form.add_row(values={"name": ""}).id        # 0003 空必填，出错
    id_d = form.add_row(values={"name": "Dave"}).id    # 0004 合法

    first = form.validate_all()
    original_error = first["errors"][0]
    old_index = original_error["position"]  # 删除前错误行位于下标 2

    form.remove_row(id_b)  # 删除中间行 Bob
    after_order = list(form.order)
    after_seq = form.sequence()

    second = form.validate_all()  # 提交时全量重算
    mapped_error = second["errors"][0]
    view = form.render()
    row_view = next(row for row in view["rows"] if row["row_id"] == id_c)

    # 旧映射：把删除前的下标直接套到重排后的列表上。
    naive_target_id = after_order[old_index]
    naive_target_row = form.rows[naive_target_id]
    stable_target_seq = next(item["seq"] for item in after_seq if item["row_id"] == id_c)

    stable_correct = mapped_error["row_id"] == id_c and row_view["seq"] == stable_target_seq
    no_error_on_others = all(
        not any(e["row_id"] == rid for e in second["errors"])
        for rid in (id_a, id_d)
    )
    naive_wrong = (
        naive_target_id == id_d
        and naive_target_row.fields["name"].value == "Dave"
        and naive_target_id != id_c
    )
    map_by_id = view["error_map"].get(id_c, [])
    fix_verified = bool(
        stable_correct
        and no_error_on_others
        and naive_wrong
        and len(map_by_id) == 1
        and map_by_id[0]["message"] == "名称不能为空"
        and row_view["fields"][0]["error"] == "名称不能为空"
    )
    return {
        "ok": True,
        "fix": "error_map",
        "fix_verified": fix_verified,
        "order_before": [id_a, id_b, id_c, id_d],
        "original_error": original_error,
        "old_index": old_index,
        "removed_middle_id": id_b,
        "order_after_delete": after_order,
        "sequence_after": after_seq,
        "fresh_error": mapped_error,
        "stable_mapping": {
            "row_id": id_c,
            "seq_after_reorder": stable_target_seq,
            "highlighted_row_key": row_view["key"],
            "field_error": row_view["fields"][0]["error"],
        },
        "naive_index_mapping": {
            "stale_index": old_index,
            "target_row_id_after_reorder": naive_target_id,
            "target_value": naive_target_row.fields["name"].value,
            "maps_to_wrong_row": naive_wrong,
        },
        "error_map_keys": list(view["error_map"].keys()),
        "error_map_keys_are_ids": list(view["error_map"].keys()) == [id_c],
        "mapping_correct_by_id": stable_correct and no_error_on_others,
    }


def run_six_fixes() -> List[Dict[str, Any]]:
    """依次运行六个修复场景，返回报告列表。"""
    return [
        dfr_stable_id(),
        dfr_index_reorder(),
        dfr_validate_all(),
        dfr_add_once(),
        dfr_empty_state(),
        dfr_error_map(),
    ]


# ---------------------------------------------------------------------------
# 生命周期 / 质量保障入口（15 个契约函数中的后 9 个）
# ---------------------------------------------------------------------------


def load_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """加载表单：传入 DynamicForm/状态字典则载入，否则加载十行标准场景。"""
    form = _coerce_form_arg(args, kwargs)
    source = "provided" if form is not None else "canonical-fixture"
    if form is None:
        form = build_canonical_form()
    return {
        "ok": True,
        "source": source,
        "row_count": len(form.order),
        "state": form.domain_state(),
        "view": form.render(),
    }


def build_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """构造标准动态表单并汇总六个需求点的核验结果。"""
    form = _coerce_form_arg(args, kwargs) or build_canonical_form()
    fix_reports = run_six_fixes()
    fixes = {report["fix"]: bool(report.get("fix_verified")) for report in fix_reports}
    summary = form.summary()
    summary.update({
        "requirements_total": len(FIX_KEYS),
        "requirements_met": sum(1 for key in FIX_KEYS if fixes.get(key)),
        "fixes": fixes,
    })
    return {
        "ok": True,
        "summary": summary,
        "state": form.domain_state(),
        "view": form.render(),
    }


def render_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """渲染显示模型：key=稳定 id、seq=位置序号、空态与按 id 的错误表。"""
    form = _coerce_form_arg(args, kwargs) or build_canonical_form()
    view = form.render()
    return {
        "ok": True,
        "view": view,
        "text": form.render_text(),
        "keys_are_stable_ids": [row["key"] for row in view["rows"]] == form.order,
        "seqs_by_position": [row["seq"] for row in view["rows"]] == list(range(1, len(form.order) + 1)),
    }


def _invariant_checks() -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: Any, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:240]})

    for report in run_six_fixes():
        add(f"six-fix:{report['fix']}", report.get("fix_verified"),
            f"fix_verified={report.get('fix_verified')}")

    # 全量校验确实覆盖折叠行（类 API 直测）。
    canonical = build_canonical_form()
    full = canonical.validate_all()
    add("validate-all-ten-rows", full["rows_checked"] == 10 and full["error_count"] == 2,
        f"rows={full['rows_checked']} errors={full['error_count']}")
    add("collapsed-section-errors-by-id",
        set(full["error_ids"]) == {"dfr-row-0005", "dfr-row-0007"}, str(full["error_ids"]))

    # 单次触发锁。
    guard_form = DynamicForm()
    g1 = guard_form.click_add()
    g2 = guard_form.click_add()
    guard_form.release_add()
    g3 = guard_form.click_add()
    guard_form.release_add()
    add("add-once-guard-coalesces-burst",
        g1["dedup"] is False and g2["dedup"] is True and len(guard_form.order) == 2
        and g3["row_id"] != g1["row_id"],
        f"order={guard_form.order}")

    # 空态按行数显示。
    empty_form = DynamicForm(schema=[Field("n", "n", required=False)])
    add("empty-state-visible-at-zero", empty_form.empty_state()["visible"] is True)
    empty_form.add_row(values={"n": "x"})
    add("empty-state-hidden-with-rows", empty_form.empty_state()["visible"] is False)
    empty_form.remove_row(empty_form.order[0])
    add("empty-state-visible-after-last-remove", empty_form.empty_state()["visible"] is True)

    # 错误按标识映射 + 删除重排。
    map_report = dfr_error_map()
    add("error-map-survives-reorder", map_report["mapping_correct_by_id"],
        str(map_report["stable_mapping"]))

    # 降级补发场景。
    fallback = _fallback_scenario()
    add("fallback-local-validation-blocks-invalid", fallback["invalid_blocked"],
        fallback.get("invalid_detail", ""))
    add("fallback-queue-and-flush",
        fallback["queued_on_outage"] and fallback["flush_succeeded"]
        and fallback["queue_drained"] and fallback["payload_ids_stable"],
        f"sent={fallback.get('flushed_sent')}")

    # 确定性。
    det = _determinism_scenario()
    add("determinism-two-runs-identical", det["deterministic"], det.get("reason", ""))

    # 重放。
    replay = _replay_scenario()
    add("replay-reconstructs-state", replay["replayed"] and replay["state_match"],
        f"events={replay['event_count']}")
    add("replay-extension-ids-unique", replay["extension_unique"], replay.get("extension_id", ""))

    # 全部入口输出可 JSON 序列化（独立验证脚本可能直接 json.dumps）。
    entry_fns = [
        dfr_stable_id, dfr_index_reorder, dfr_validate_all, dfr_add_once,
        dfr_empty_state, dfr_error_map, load_dynamicrows, build_dynamicrows,
        render_dynamicrows, metrics_dynamicrows, audit_dynamicrows,
        fallback_dynamicrows, determinism_dynamicrows, replay_dynamicrows,
    ]
    import json
    serializable = True
    bad = ""
    for fn in entry_fns:
        try:
            json.dumps(fn(1), ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            serializable = False
            bad = f"{fn.__name__}: {exc}"
            break
    add("all-entry-results-json-serializable", serializable, bad)
    return checks


def validate_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """运行全部不变量自检，返回逐条检查结果（供验证脚本/测试直接断言）。"""
    checks = _invariant_checks()
    passed = sum(1 for check in checks if check["ok"])
    return {
        "ok": passed == len(checks),
        "passed": passed,
        "total": len(checks),
        "checks": checks,
        "failed": [check["name"] for check in checks if not check["ok"]],
    }


def metrics_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """输出确定性脚本会话的过程指标。"""
    form = scripted_session()
    return {"ok": True, **form.metrics()}


def audit_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """输出有序审计事件流，验证序号单调、关键链路齐全。"""
    form = scripted_session()
    kinds = [event["kind"] for event in form.events]
    seqs = [event["seq"] for event in form.events]
    required_kinds = {
        "row.added", "row.removed", "sequence.renumbered", "validate.run",
        "submit.blocked", "submit.sent", "empty.shown", "add.trigger_dedup",
    }
    return {
        "ok": True,
        "event_count": len(form.events),
        "kinds": kinds,
        "events": form.events,
        "seq_monotonic": seqs == sorted(seqs),
        "seq_starts_at_one": bool(seqs) and seqs[0] == 1,
        "required_kinds_present": required_kinds.issubset(set(kinds)),
    }


def _fallback_scenario() -> Dict[str, Any]:
    """降级场景：通道故障时本地全量校验仍拦截空值，合法载荷排队、恢复后补发。"""
    # 场景 A：含空必填行，通道故障也绝不允许空值发出。
    bad_gateway = SubmitGateway(down=True)
    bad_form = DynamicForm(schema=[Field("name", "名称", required=True)], gateway=bad_gateway)
    bad_form.add_row(values={"name": "有效行"})
    bad_form.add_row(values={"name": ""})
    bad_submit = bad_form.submit()
    invalid_blocked = (
        bad_submit["submitted"] is False
        and bad_submit["reason"] == "validation_failed"
        and len(bad_gateway.calls) == 0
        and bad_form.outbox == []
    )

    # 场景 B：全部合法，通道故障 → 载荷进本地 outbox；恢复后补发成功。
    gateway = SubmitGateway(down=True)
    form = DynamicForm(schema=[Field("name", "名称", required=True)], gateway=gateway)
    ids = [form.add_row(values={"name": name}).id for name in ("甲", "乙", "丙")]
    outage_submit = form.submit()
    queued = (
        outage_submit["submitted"] is False
        and outage_submit.get("queued") is True
        and len(form.outbox) == 1
        and len(gateway.calls) == 1  # 尝试过一次但失败
    )
    payload_ids = [row["id"] for row in form.outbox[0]["rows"]] if form.outbox else []
    payload_ids_stable = payload_ids == ids

    gateway.recover()
    flushed = form.flush_outbox()
    flush_succeeded = flushed["ok"] is True and flushed["sent"] == 1
    queue_drained = form.outbox == [] and len(gateway.accepted) == 1
    accepted_payload = gateway.accepted[0] if gateway.accepted else {}
    accepted_ids = [row["id"] for row in accepted_payload.get("rows", [])]
    no_empty = all(
        not is_blank(row["fields"].get("name")) for row in accepted_payload.get("rows", [])
    )
    return {
        "ok": True,
        "invalid_blocked": invalid_blocked,
        "invalid_detail": f"gateway_calls={len(bad_gateway.calls)}",
        "queued_on_outage": queued,
        "flushed_sent": flushed["sent"],
        "flush_succeeded": flush_succeeded,
        "queue_drained": queue_drained,
        "payload_ids_stable": payload_ids_stable and accepted_ids == ids,
        "no_empty_payload_after_recovery": no_empty,
        "outbox_size_during_outage": outage_submit.get("outbox_size"),
    }


def fallback_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """降级入口：返回通道故障/恢复全过程的真实结果。"""
    return _fallback_scenario()


def _determinism_scenario() -> Dict[str, Any]:
    first = scripted_session()
    second = scripted_session()
    state_a = first.domain_state()
    state_b = second.domain_state()
    match = state_a == state_b
    return {
        "ok": True,
        "deterministic": match,
        "state_match": match,
        "reason": "" if match else "两次脚本会话的领域状态不一致",
        "row_ids_run_a": list(state_a["rows"].keys()),
        "row_ids_run_b": list(state_b["rows"].keys()),
        "final_order": state_a["order"],
        "canonical_state": state_a,
    }


def determinism_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """同一脚本在两个全新实例上执行，领域状态必须完全一致。"""
    return _determinism_scenario()


def _replay_scenario() -> Dict[str, Any]:
    original = scripted_session()
    events = list(original.events)
    replayed = DynamicForm.replay(events)
    state_match = replayed.domain_state() == original.domain_state()
    replayed_flag = state_match  # 必须在任何追加操作之前计算
    extension = replayed.add_row(values={"name": "重放后的新行"})
    extension_unique = (
        extension.id not in original.rows
        and len(set(replayed.order)) == len(replayed.order)
    )
    return {
        "ok": True,
        "replayed": replayed_flag,
        "state_match": state_match,
        "event_count": len(events),
        "replayed_order": list(replayed.order),
        "original_order": list(original.order),
        "extension_id": extension.id,
        "extension_unique": extension_unique and len(set(replayed.order)) == len(replayed.order),
        "replayed_text_head": replayed.render_text().splitlines()[0],
    }


def replay_dynamicrows(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """重放审计事件流重建状态，并验证重放后仍可继续操作且标识不冲突。"""
    return _replay_scenario()
