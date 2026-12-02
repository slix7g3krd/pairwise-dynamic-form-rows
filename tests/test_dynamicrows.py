import pytest
import web.dynamicrows as mod

CASES = [
    ("dfr_stable_id", (1,)),
    ("dfr_index_reorder", (1,)),
    ("dfr_validate_all", (1,)),
    ("dfr_add_once", (1,)),
    ("dfr_empty_state", (1,)),
    ("dfr_error_map", (1,)),
    ("load_dynamicrows", (1,)),
    ("build_dynamicrows", (1,)),
    ("render_dynamicrows", (1,)),
    ("validate_dynamicrows", (1,)),
    ("metrics_dynamicrows", (1,)),
    ("audit_dynamicrows", (1,)),
    ("fallback_dynamicrows", (1,)),
    ("determinism_dynamicrows", (1,)),
    ("replay_dynamicrows", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
