# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""CPU-only tests for the Amazon Ergo production MoE recipe (``impl=v2_module``)."""

from __future__ import annotations

import csv
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from moduleperf.adapters.base import InputPack, ModuleHandle
from moduleperf.adapters.moe_module import MoeV2ModuleAdapter
from moduleperf.recipes import subgraph
from moduleperf.recipes.production import ergo_moe as recipe
from moduleperf.runner.report import registered_stages

torch = pytest.importorskip("torch", reason="moduleperf recipe construction requires CPU torch")

pytestmark = pytest.mark.cpu_only

_CSV = Path(__file__).resolve().parents[1] / "cases" / "smoke_moe_module.csv"
_MODELING_PATH = (
    "tensorrt_llm/_torch/modeling_v2/models/ergo/ergo_mxfp4__sm_103__default/modeling.py"
)


def _row(**overrides: str) -> dict[str, str]:
    with _CSV.open(newline="") as handle:
        rows = [r for r in csv.DictReader(handle) if r["recipe"] == recipe.RECIPE_NAME]
    assert len(rows) == 1
    row = dict(rows[0])
    row.update(overrides)
    return row


def _case(**overrides: str):
    return MoeV2ModuleAdapter().validate_row(_row(**overrides))


# --------------------------------------------------------------------------- registration


def test_recipe_is_registered_as_a_v2_module():
    registered = subgraph.get_recipe("moe", recipe.RECIPE_NAME)
    assert registered is recipe.RECIPE
    assert registered.impl == "v2_module"
    assert registered.module == "moe"
    assert registered.model_core == "ergo"
    assert registered.stages == ("router", "experts", "allreduce", "join")
    assert registered.weight_semantics == "production_loader_synthetic"
    assert recipe.RECIPE_NAME in subgraph.recipes(module="moe")


def test_case_row_specializes_to_the_tep4_production_core():
    case = _case()
    assert case.impl == "v2_module"
    assert case.world_size == 4
    assert case.config["local_num_experts"] == 64
    assert case.config["local_intermediate_size"] == 4096
    assert case.config["shared_intermediate_size"] == 2048
    assert case.workload["num_tokens"] == 64
    assert case.workload["hidden_size"] == 8192
    assert (case.workload["num_experts"], case.workload["top_k"]) == (256, 8)
    assert case.timing["mode"] == "eager"
    assert registered_stages(case) == ["router", "experts", "allreduce", "join"]
    chain = case.provenance["chain"]
    assert chain["chain"].endswith("_Target._moe_feed_forward(L, x, h, next_norm, num_tokens, None, False)")
    assert chain["includes_shared_expert"] is True
    assert chain["includes_tp_allreduce"] is True
    assert case.provenance["recipe"]["weight_semantics"] == "production_loader_synthetic"


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"moe_ep_size": "2", "moe_tp_size": "2", "world_size": "4"}, "attention TP4"),
        ({"world_size": "8", "moe_ep_size": "8", "moe_tp_size": "1"}, "attention TP4"),
        ({"moe_ep_size": "4", "moe_tp_size": "4", "world_size": "16"}, "attention TP4"),
        ({"cuda_graph": "true"}, "eagerly"),
        ({"enable_attention_dp": "true"}, "outside the v2 MoE P0 adapter contract"),
        ({"model": "ergo_mxfp4__sm_103__default"}, "amazon_ergo"),
        ({"routing_mode": "uniform"}, "routing_mode=native"),
    ],
)
def test_rows_the_production_core_cannot_run_are_rejected(overrides, match):
    with pytest.raises(ValueError, match=match):
        _case(**overrides)


# --------------------------------------------------------------------------- composition guard


def test_production_moe_runs_the_calls_stages_recompose(production_source):
    assert recipe._MODELING.replace(".", "/") + ".py" == _MODELING_PATH
    assert recipe._WEIGHTS.replace(".", "/") + ".py" == _MODELING_PATH.replace(
        "/modeling.py", "/weights.py"
    )
    recipe.check_composition(production_source(_MODELING_PATH, "_Target._moe_feed_forward"))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ergo_router_logits(", "ergo_router_logits_v2("),
        ("ergo_router(", "ergo_router_v2("),
        ("ergo_mxfp4_experts(", "ergo_mxfp4_experts_v2("),
        ("ergo_feed_forward_join(", "ergo_feed_forward_join_v2("),
    ],
)
def test_check_composition_fails_when_production_changes(production_source, old, new):
    source = production_source(_MODELING_PATH, "_Target._moe_feed_forward")
    assert old in source
    with pytest.raises(RuntimeError, match="production _Target._moe_feed_forward calls"):
        recipe.check_composition(source.replace(old, new, 1))


# --------------------------------------------------------------------------- call wiring


def _fake_modeling(events: list) -> types.ModuleType:
    m = types.ModuleType("fake_ergo_modeling")
    m._ROUTER_DOT_ROWS = 15
    m._SMALL_GEMM_ROWS = 16

    def router_logits(x, weight, dot_rows):
        events.append(("router_logits", dot_rows))
        return "logits"

    def router(logits, bias, top_k, scale):
        events.append(("router", top_k, scale))
        return "ids", "weights"

    def relu2(x):
        events.append(("relu2",))
        return "up"

    def mm(x, weight, small_rows, captured, pdl):
        events.append(("mm", small_rows, captured, pdl))
        return "mm_out"

    def experts(x, ids, weights, fc1_w, fc1_s, fc2_w, fc2_s, scale_ones, expert_norm,
                num_experts, top_k, inter, offset, local, eps, dtype, append, pdl):
        events.append(("experts", num_experts, top_k, inter, offset, local, append is not None))
        return torch.zeros(2 * x.shape[0], x.shape[1])

    def join(routed, shared, shared_norm, h, norm, branch_coeff, residual_coeff, next_norm, eps):
        events.append(("join", tuple(routed.shape)))
        return "h_out", "x_out"

    m.ergo_router_logits = router_logits
    m.ergo_router = router
    m.ergo_relu2 = relu2
    m.ergo_mm = mm
    m.ergo_mxfp4_experts = experts
    m.ergo_feed_forward_join = join
    return m


def _fake_handle(events: list, modeling: types.ModuleType) -> tuple[ModuleHandle, InputPack]:
    class Target:
        def __init__(self):
            self._enable_pdl = False
            self._scale_ones = "scale_ones"

        def _tp_sum(self, x):
            events.append(("_tp_sum", tuple(x.shape)))
            return x

        def _moe_feed_forward(self, layer, x, h, next_norm, num_tokens, dp_sizes, captured):
            events.append(("_moe_feed_forward", tuple(x.shape), tuple(h.shape), dp_sizes, captured))
            return "moe_out"

    target = Target()
    core = SimpleNamespace(
        dims=SimpleNamespace(
            top_k=8,
            inter=4096,
            expert_offset=0,
            local_experts=64,
            num_experts=256,
            dtype=torch.bfloat16,
            hidden=16,
            shared_local=16,
        ),
        model_config=SimpleNamespace(
            pretrained_config=SimpleNamespace(
                rms_norm_eps=1e-12,
                moe_routed_scaling_factor=2.8284271247461903,
            )
        ),
    )
    layer = SimpleNamespace(
        router="router",
        router_bias="router_bias",
        fc1_w="fc1_w",
        fc1_s="fc1_s",
        fc2_w="fc2_w",
        fc2_s="fc2_s",
        expert_norm="expert_norm",
        shared_up="shared_up",
        shared_down="shared_down",
        shared_norm="shared_norm",
        post_ffn_norm="post_ffn_norm",
        ffn_branch="ffn_branch",
        ffn_residual="ffn_residual",
    )
    handle = ModuleHandle(
        module=target,
        state={
            "core": core,
            "target": target,
            "layer": layer,
            "next_norm": "next_norm",
            "layer_idx": recipe.MOE_LAYER,
        },
        introspection={"op_name": recipe.RECIPE_NAME},
    )
    x = torch.zeros(4, 16, dtype=torch.bfloat16)
    h = torch.zeros(4, 16, dtype=torch.float32)
    return handle, InputPack(tensors={"x": x, "h": h}, metadata={}, seed=0)


def test_chain_is_the_production_moe_feed_forward(monkeypatch):
    events: list = []
    modeling = _fake_modeling(events)
    monkeypatch.setitem(sys.modules, recipe._MODELING, modeling)
    handle, inputs = _fake_handle(events, modeling)
    call = recipe.chain(handle, inputs)
    assert events == []
    out = call()
    assert out == "moe_out"
    assert events == [("_moe_feed_forward", (4, 16), (4, 16), None, False)]


def test_stages_call_the_production_steps_on_prestaged_router(monkeypatch):
    events: list = []
    modeling = _fake_modeling(events)
    monkeypatch.setitem(sys.modules, recipe._MODELING, modeling)
    handle, inputs = _fake_handle(events, modeling)
    staged = recipe.stages(handle, inputs)
    assert tuple(s.name for s in staged) == ("router", "experts", "allreduce", "join")
    # Prestaged: router, experts and the all-reduce run once to materialize intermediates.
    assert [e[0] for e in events] == [
        "router_logits",
        "router",
        "mm",
        "relu2",
        "mm",
        "experts",
        "_tp_sum",
    ]
    events.clear()
    staged[0].call()
    assert [e[0] for e in events] == ["router_logits", "router"]
    events.clear()
    out = staged[1].call()
    assert tuple(out.shape) == (8, 16)
    assert [e[0] for e in events] == ["mm", "relu2", "mm", "experts"]
    events.clear()
    staged[2].call()
    assert [e[0] for e in events] == ["_tp_sum"]
    events.clear()
    out = staged[3].call()
    assert out == ("h_out", "x_out")
    assert [e[0] for e in events] == ["join"]


# --------------------------------------------------------------------------- synthetic weights


def test_fill_moe_weights_feeds_the_production_layouts(monkeypatch):
    """``_fill_moe_weights`` fills the declared shapes and runs the production layout functions."""
    import torch.nn as nn

    calls: list = []

    experts = types.ModuleType("fake_ergo_experts")

    def layout(name):
        def fn(t):
            calls.append((name, tuple(t.shape)))
            return t

        return fn

    experts.kernel_weights = layout("kernel_weights")
    experts.kernel_scales = layout("kernel_scales")
    monkeypatch.setitem(sys.modules, recipe._EXPERTS, experts)

    E, inter, H, num_experts, shared_local, num_layers = 1, 64, 128, 2, 32, 2
    p = f"l{recipe.MOE_LAYER}_"
    dims = SimpleNamespace(
        local_experts=E,
        inter=inter,
        hidden=H,
        num_experts=num_experts,
        shared_local=shared_local,
        num_layers=num_layers,
    )
    core = SimpleNamespace(dims=dims)
    core.w = nn.ParameterDict(
        {
            p + "router": nn.Parameter(torch.empty(num_experts, H, dtype=torch.bfloat16)),
            p + "router_bias": nn.Parameter(torch.empty(num_experts)),
            p
            + "fc1_w": nn.Parameter(
                torch.empty(E, inter, H // 2, dtype=torch.uint8), requires_grad=False
            ),
            p
            + "fc1_s": nn.Parameter(
                torch.empty(E, inter, H // 32, dtype=torch.uint8), requires_grad=False
            ),
            p
            + "fc2_w": nn.Parameter(
                torch.empty(E, H, inter // 2, dtype=torch.uint8), requires_grad=False
            ),
            p
            + "fc2_s": nn.Parameter(
                torch.empty(E, H, inter // 32, dtype=torch.uint8), requires_grad=False
            ),
            p + "expert_norm": nn.Parameter(torch.empty(E, H)),
            p + "shared_up": nn.Parameter(torch.empty(shared_local, H, dtype=torch.bfloat16)),
            p + "shared_down": nn.Parameter(torch.empty(H, shared_local, dtype=torch.bfloat16)),
            p + "shared_norm": nn.Parameter(torch.empty(H)),
            p + "post_ffn_norm": nn.Parameter(torch.empty(H)),
            p + "post_ffn_scale": nn.Parameter(torch.empty(H)),
            p + "norm1": nn.Parameter(torch.empty(H)),
            "final_norm": nn.Parameter(torch.empty(H)),
        }
    )
    for i in range(num_layers):
        for name in ("post_attn_scale", "post_ffn_scale", "q_norm", "k_norm"):
            core.w[f"l{i}_{name}"] = nn.Parameter(torch.empty(H if "scale" in name else 8))

    shapes = recipe._fill_moe_weights(core, recipe.MOE_LAYER, seed=7, device="cpu")

    assert shapes["router"] == (num_experts, H)
    assert shapes["fc1_w"] == (E, inter, H // 2)
    assert shapes["fc2_s"] == (E, H, inter // 32)
    assert shapes["shared_up"] == (shared_local, H)
    assert [c[0] for c in calls] == [
        "kernel_weights",
        "kernel_scales",
        "kernel_weights",
        "kernel_scales",
    ]
    assert calls[0][1] == (E, inter, H // 2)
    assert calls[1][1] == (E, inter, H // 32)
    assert calls[2][1] == (E, H, inter // 2)
    assert calls[3][1] == (E, H, inter // 32)
    assert core.w[p + "router"].data.dtype == torch.bfloat16
    assert core.w[p + "fc1_w"].data.dtype == torch.uint8
    assert core.w[p + "expert_norm"].data.dtype == torch.float32