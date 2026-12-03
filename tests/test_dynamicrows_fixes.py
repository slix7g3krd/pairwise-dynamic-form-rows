"""动态表单行增删六类缺陷的回归测试（附加，不改动原有契约测试）。

对应题目里的六个修复原则：

1. 行按稳定标识：row_id 单调不可变，渲染 key 与数据绑定都用它；删除中间
   行后幸存行的输入内容跟随自己的标识，不串到相邻行。
2. 序号按位置重排：seq 不存储，每次渲染按 order 位置派生，增删后连续。
3. 校验按全量字段：折叠/收起段里的行同样参与校验，空值拦截提交。
4. 添加按单次触发：快速连点被激活锁合并为一次添加；标识分配器单调唯一，
   即使绕过锁直接添加也不会两行共用标识。
5. 空态按行数显示：行数为 0 时给出空态文案与添加入口，有行时隐藏。
6. 错误按标识映射：错误记录携带 row_id，删除重排后仍高亮正确的行。

全部基于内存状态机与确定性数据，不依赖浏览器、网络或时序。
"""

from __future__ import annotations

import json

import pytest

import web.dynamicrows as m


# ---------------------------------------------------------------------------
# 0. 契约入口：15 个函数 f(1) 均返回非 None 的 JSON 安全结果
# ---------------------------------------------------------------------------

ENTRY_NAMES = [
    "dfr_stable_id",
    "dfr_index_reorder",
    "dfr_validate_all",
    "dfr_add_once",
    "dfr_empty_state",
    "dfr_error_map",
    "load_dynamicrows",
    "build_dynamicrows",
    "render_dynamicrows",
    "validate_dynamicrows",
    "metrics_dynamicrows",
    "audit_dynamicrows",
    "fallback_dynamicrows",
    "determinism_dynamicrows",
    "replay_dynamicrows",
]


@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_contract_entries_with_one(name):
    result = getattr(m, name)(1)
    assert result is not None
    assert isinstance(result, dict)
    # 独立验证脚本可能直接 json.dumps 入口结果。
    json.dumps(result, ensure_ascii=False)


def test_all_entries_smoke_without_args():
    for name in ENTRY_NAMES:
        result = getattr(m, name)()
        assert isinstance(result, dict) and result.get("ok") is True


def test_validate_dynamicrows_reports_all_invariants_green():
    report = m.validate_dynamicrows(1)
    assert report["ok"] is True
    assert report["failed"] == []
    assert report["passed"] == report["total"]
    assert report["total"] >= 15


# ---------------------------------------------------------------------------
# 修复 1：行按稳定标识
# ---------------------------------------------------------------------------

def test_stable_id_entry_reports_verified_and_contrast():
    report = m.dfr_stable_id(1)
    assert report["fix_verified"] is True
    assert report["removed_id"] == "dfr-row-0002"
    assert report["ids_after"] == ["dfr-row-0001", "dfr-row-0003"]
    assert report["render_keys_after"] == ["dfr-row-0001", "dfr-row-0003"]
    assert report["values_follow_id"] is True
    # 旧的下标 key 模型在删除中间行后确实错位，稳定 key 模型不错位。
    assert report["index_key_demo"]["content_shift"] is True
    assert report["index_key_demo"]["misplaced_positions"] == [1]
    assert report["stable_key_demo"]["content_shift"] is False
    assert report["stable_key_demo"]["misplaced_positions"] == []


def test_row_identity_survives_middle_delete_at_class_api():
    form = m.DynamicForm(schema=[m.Field("item", "条目", required=False)])
    ids = [form.add_row(values={"item": v}).id for v in ("alpha", "beta", "gamma")]
    assert ids == ["dfr-row-0001", "dfr-row-0002", "dfr-row-0003"]

    form.remove_row(ids[1])  # 删掉中间行

    assert form.order == [ids[0], ids[2]]
    assert form.rows[ids[0]].fields["item"].value == "alpha"
    assert form.rows[ids[2]].fields["item"].value == "gamma"

    view = form.render()
    assert [row["key"] for row in view["rows"]] == [ids[0], ids[2]]
    second_slot = view["rows"][1]
    assert second_slot["row_id"] == ids[2]
    assert second_slot["fields"][0]["value"] == "gamma"


def test_id_allocator_never_reuses_even_after_deletes():
    alloc = m.IdAllocator()
    first = [alloc.next_id() for _ in range(3)]
    alloc.sync_to(first[:1])  # 模拟只载入第一行
    more = alloc.next_id()
    assert len(set(first + [more])) == 4
    assert more == "dfr-row-0004"


def test_naive_double_add_contrast_reproduces_shared_id_bug():
    naive = m.simulate_naive_double_add()
    assert naive["shared_id"] is True
    assert naive["generated_ids"] == ["row-1", "row-1"]
    assert naive["overwritten"] is True


# ---------------------------------------------------------------------------
# 修复 2：序号按位置重排
# ---------------------------------------------------------------------------

def test_index_reorder_entry():
    report = m.dfr_index_reorder(1)
    assert report["fix_verified"] is True
    assert report["seqs_after_delete"] == [1, 2, 3]
    assert report["renumbered_continuously"] is True
    assert report["ids_unchanged_after_delete"] is True
    assert report["seqs_after_add"] == [1, 2, 3, 4]
    assert report["continuous_after_add"] is True


def test_sequence_is_derived_from_position_not_stored():
    form = m.DynamicForm()
    ids = [form.add_row(values={"name": f"n{i}"}).id for i in range(5)]
    assert [item["seq"] for item in form.sequence()] == [1, 2, 3, 4, 5]

    form.remove_row(ids[2])  # 删中间
    assert [(item["row_id"], item["seq"]) for item in form.sequence()] == [
        (ids[0], 1), (ids[1], 2), (ids[3], 3), (ids[4], 4),
    ]

    form.remove_row(ids[0])  # 删首行
    assert [item["seq"] for item in form.sequence()] == [1, 2, 3]
    assert form.order == [ids[1], ids[3], ids[4]]


def test_render_seqs_always_match_positions():
    form = m.build_canonical_form()
    view = form.render()
    assert [row["seq"] for row in view["rows"]] == list(range(1, 11))
    assert all(row["seq"] == row["position"] + 1 for row in view["rows"])


# ---------------------------------------------------------------------------
# 修复 3：校验按全量字段（含折叠段）
# ---------------------------------------------------------------------------

def test_validate_all_entry_covers_collapsed_segment():
    report = m.dfr_validate_all(1)
    assert report["fix_verified"] is True
    flags = report["flags"]
    assert flags["all_rows_checked"] and flags["all_fields_checked"]
    assert report["full_validation"]["error_ids"] == ["dfr-row-0005", "dfr-row-0007"]
    assert report["collapsed_row_ids"] == ["dfr-row-0005", "dfr-row-0006", "dfr-row-0007"]
    assert report["collapsed_error_ids"] == ["dfr-row-0005", "dfr-row-0007"]
    # 旧的可见-only 校验漏掉折叠段空值，旧载荷里确实带着空值。
    assert report["legacy_visible_only"]["rows_checked"] == 7
    assert report["legacy_visible_only"]["error_count"] == 0
    assert report["legacy_payload_empty_row_ids"] == ["dfr-row-0005", "dfr-row-0007"]
    # 新提交被拦截并自动展开错误分段。
    assert report["submit"]["submitted"] is False
    assert "contact" in report["submit"]["auto_expanded"]


def test_validate_all_class_api_traverses_hidden_rows():
    form = m.build_canonical_form()
    assert form.sections["contact"].collapsed is True
    hidden = [rid for rid in form.order if not form.is_row_visible(form.rows[rid])]
    assert hidden == ["dfr-row-0005", "dfr-row-0006", "dfr-row-0007"]

    full = form.validate_all()
    assert full["rows_checked"] == 10
    assert full["error_count"] == 2
    assert set(full["error_ids"]) == {"dfr-row-0005", "dfr-row-0007"}

    legacy = form.validate_visible_only()
    assert legacy["rows_checked"] == 7
    assert legacy["error_count"] == 0  # 旧路径漏检


def test_submit_blocks_empty_collapsed_rows_and_payload_is_full():
    form = m.build_canonical_form()
    result = form.submit()
    assert result["submitted"] is False
    assert result["reason"] == "validation_failed"
    assert {e["row_id"] for e in result["errors"]} == {"dfr-row-0005", "dfr-row-0007"}
    # 含错误的折叠段被自动展开，错误行随后可见。
    assert form.sections["contact"].collapsed is False
    assert all(form.is_row_visible(form.rows[rid]) for rid in
               ("dfr-row-0005", "dfr-row-0006", "dfr-row-0007"))

    # 补齐后提交成功，载荷包含全部 10 行（没有按可见性裁剪）。
    form.update_field("dfr-row-0005", "name", "客服甲")
    form.update_field("dfr-row-0007", "name", "客服乙")
    ok = form.submit()
    assert ok["submitted"] is True
    assert len(ok["payload"]["rows"]) == 10
    assert [row["id"] for row in ok["payload"]["rows"]] == form.order
    assert all(row["fields"]["name"] != "" for row in ok["payload"]["rows"])


# ---------------------------------------------------------------------------
# 修复 4：添加按单次触发 + 稳定唯一标识
# ---------------------------------------------------------------------------

def test_add_once_entry():
    report = m.dfr_add_once(1)
    assert report["fix_verified"] is True
    assert report["rows_after_rapid_burst"] == 1
    assert report["first_click"]["dedup"] is False
    assert report["second_click"]["dedup"] is True
    assert report["second_click"]["row_id"] == report["first_click"]["row_id"]
    assert report["single_trigger"] is True
    assert report["later_click_new_id"] is True
    assert report["all_ids_unique"] is True
    assert len(report["all_row_ids"]) == 4
    assert report["naive_double_add"]["shared_id"] is True


def test_click_add_burst_coalesces_and_release_rearms():
    form = m.DynamicForm()
    r1 = form.click_add()
    r2 = form.click_add()
    r3 = form.click_add()  # 锁未释放，继续去重
    assert r1["dedup"] is False
    assert r2["dedup"] is True
    assert r3["dedup"] is True
    assert form.row_count == 1
    assert form.metrics()["duplicate_adds_blocked"] == 2

    form.release_add()
    r4 = form.click_add()
    assert r4["dedup"] is False
    assert r4["row_id"] != r1["row_id"]
    assert form.row_count == 2
    assert len({row.id for row in form.rows.values()}) == 2


def test_direct_adds_always_get_distinct_ids_without_guard():
    form = m.DynamicForm()
    ids = {form.add_row().id for _ in range(20)}
    assert len(ids) == 20


# ---------------------------------------------------------------------------
# 修复 5：空态按行数显示
# ---------------------------------------------------------------------------

def test_empty_state_entry():
    report = m.dfr_empty_state(1)
    assert report["fix_verified"] is True
    assert report["empty_state_with_two_rows"]["visible"] is False
    assert report["empty_state_with_one_row"]["visible"] is False
    zero = report["empty_state_when_zero"]
    assert zero["visible"] is True
    assert zero["title"] and zero["message"] and zero["cta_label"]
    assert report["last_remove_result_empty_state"]["visible"] is True
    assert report["empty_state_after_readd"]["visible"] is False
    assert report["add_dismisses_empty"] is True


def test_empty_state_class_api_transitions():
    form = m.DynamicForm(schema=[m.Field("n", "n", required=False)])
    assert form.empty_state()["visible"] is True  # 初始 0 行
    form.add_row(values={"n": "a"})
    assert form.empty_state()["visible"] is False
    result = form.remove_row(form.order[0])
    assert result["empty_state"]["visible"] is True
    view = form.render()
    assert view["empty_state"]["action"] == "add_row"


# ---------------------------------------------------------------------------
# 修复 6：错误按标识映射
# ---------------------------------------------------------------------------

def test_error_map_entry_maps_to_correct_row_after_middle_delete():
    report = m.dfr_error_map(1)
    assert report["fix_verified"] is True
    # 删除前错误行是下标 2 的 dfr-row-0003（空值）。
    assert report["old_index"] == 2
    assert report["original_error"]["row_id"] == "dfr-row-0003"
    # 删掉中间行 dfr-row-0002 后，稳定映射仍指向 dfr-row-0003（新序号 2）。
    stable = report["stable_mapping"]
    assert stable["row_id"] == "dfr-row-0003"
    assert stable["seq_after_reorder"] == 2
    assert stable["field_error"] == "名称不能为空"
    # 旧下标映射把陈旧下标 2 套到重排列表，落到合法的 dfr-row-0004（Dave）。
    naive = report["naive_index_mapping"]
    assert naive["target_row_id_after_reorder"] == "dfr-row-0004"
    assert naive["target_value"] == "Dave"
    assert naive["maps_to_wrong_row"] is True
    assert report["error_map_keys"] == ["dfr-row-0003"]
    assert report["error_map_keys_are_ids"] is True
    assert report["mapping_correct_by_id"] is True


def test_errors_are_looked_up_by_id_in_render():
    form = m.DynamicForm(schema=[m.Field("name", "名称", required=True)])
    good = form.add_row(values={"name": "A"}).id
    bad = form.add_row(values={"name": ""}).id
    form.add_row(values={"name": "C"}).id
    form.validate_all()
    view = form.render()
    by_id = {row["row_id"]: row for row in view["rows"]}
    assert by_id[bad]["fields"][0]["error"] == "名称不能为空"
    assert by_id[good]["fields"][0]["error"] is None
    assert view["error_map"][bad][0]["field"] == "name"

    # 修改错误行的值后，旧错误被清除。
    form.update_field(bad, "name", "已修正")
    assert form.error_map() == {}
    form.validate_all()
    assert form.render()["error_count"] == 0


# ---------------------------------------------------------------------------
# 生命周期流水线：load/build/render/metrics/audit/fallback/determinism/replay
# ---------------------------------------------------------------------------

def test_load_and_build_roundtrip():
    loaded = m.load_dynamicrows(1)
    assert loaded["ok"] is True and loaded["row_count"] == 10
    assert loaded["source"] == "canonical-fixture"
    assert loaded["view"]["row_count"] == 10

    built = m.build_dynamicrows(1)
    assert built["summary"]["requirements_total"] == 6
    assert built["summary"]["requirements_met"] == 6
    assert all(built["summary"]["fixes"].values())

    # 状态字典可重新载入并保持一致。
    reloaded = m.load_dynamicrows(built["state"])
    assert reloaded["state"]["order"] == built["state"]["order"]
    assert reloaded["row_count"] == 10


def test_render_view_model_conventions():
    rendered = m.render_dynamicrows(1)
    assert rendered["ok"] is True
    assert rendered["keys_are_stable_ids"] is True
    assert rendered["seqs_by_position"] is True
    assert "动态表单" in rendered["text"]
    view = rendered["view"]
    assert set(view) >= {"rows", "sections", "sequence", "empty_state", "error_map"}
    assert view["empty_state"]["visible"] is False


def test_metrics_reflect_scripted_session():
    metrics = m.metrics_dynamicrows(1)
    assert metrics["ok"] is True
    assert metrics["rows_added"] >= 12  # 10 行标准 + 连点 1 + 末尾空态后 1
    assert metrics["rows_removed"] >= 11
    assert metrics["duplicate_adds_blocked"] == 1
    assert metrics["validations"] >= 3
    assert metrics["submits_blocked"] >= 1
    assert metrics["submits_sent"] >= 1
    assert metrics["empty_states_shown"] >= 1
    assert metrics["events_total"] > 30


def test_audit_event_stream_ordered_and_complete():
    audit = m.audit_dynamicrows(1)
    assert audit["ok"] is True
    assert audit["seq_monotonic"] is True
    assert audit["seq_starts_at_one"] is True
    assert audit["required_kinds_present"] is True
    kinds = audit["kinds"]
    assert kinds[0] == "section.added"
    # row.added 一定带稳定 id 与字段快照。
    added = [e for e in audit["events"] if e["kind"] == "row.added"]
    assert all(e["row_id"].startswith("dfr-row-") for e in added)
    assert all(e["fields"] for e in added)


def test_fallback_gateway_outage_and_recovery():
    report = m.fallback_dynamicrows(1)
    assert report["ok"] is True
    assert report["invalid_blocked"] is True
    assert report["queued_on_outage"] is True
    assert report["flush_succeeded"] is True
    assert report["queue_drained"] is True
    assert report["payload_ids_stable"] is True
    assert report["no_empty_payload_after_recovery"] is True


def test_determinism_two_scripted_runs_match():
    report = m.determinism_dynamicrows(1)
    assert report["deterministic"] is True
    assert report["state_match"] is True
    assert report["row_ids_run_a"] == report["row_ids_run_b"]


def test_replay_reconstructs_state_and_extension_stays_unique():
    report = m.replay_dynamicrows(1)
    assert report["replayed"] is True
    assert report["state_match"] is True
    assert report["event_count"] > 30
    assert report["extension_unique"] is True
    assert report["extension_id"].startswith("dfr-row-")


def test_replay_from_event_stream_matches_live_form():
    form = m.scripted_session()
    replayed = m.DynamicForm.replay(list(form.events))
    assert replayed.domain_state() == form.domain_state()
    # 重放后的表单仍可继续操作，且新标识不与既有行冲突。
    new_row = replayed.add_row(values={"name": "续跑"})
    assert new_row.id not in form.rows
    assert len(set(replayed.order)) == len(replayed.order)


def test_form_state_dict_roundtrip_preserves_rows_and_errors():
    form = m.build_canonical_form()
    form.validate_all()
    state = form.domain_state()
    restored = m.DynamicForm.from_dict(state)
    assert restored.order == form.order
    assert restored.rows.keys() == form.rows.keys()
    assert restored.errors == form.errors
    assert restored.sections["contact"].collapsed is True


def test_all_entry_outputs_are_json_safe():
    for name in ENTRY_NAMES:
        payload = getattr(m, name)(1)
        encoded = json.dumps(payload, ensure_ascii=False)
        assert isinstance(encoded, str) and len(encoded) > 2
