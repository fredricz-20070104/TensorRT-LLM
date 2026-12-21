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
"""Amazon Ergo production MoE, ``ErgoMxfp4DefaultModelingV2`` / ``_Target._moe_feed_forward``.

The measured module is the production ``_Target._moe_feed_forward`` of the first MoE layer of
the ``ergo_mxfp4__sm_103__default`` target, built the way the engine builds it:

* the production ``ErgoMxfp4DefaultModelingV2`` core on a two-layer text config (layer 0
  dense, layer 1 MoE) and this rank's attention-TP mapping (`tp_size == moe_ep_size ==
  world_size`, `moe_tp_size == 1`), so the production ``__init__`` derives every width
  (heads, ``inter``, expert window, shared/dense intermediates) and the production weight
  table (``MODEL_WEIGHTS.declare``) declares every parameter with its production shape and
  dtype;
* the MoE layer's weights are synthetic tensors in the production kernel layout: the routed
  experts' MXFP4 E2M1 codes and UE8M0 block scales are fed through the production
  ``kernel_weights`` / ``kernel_scales`` rearrangements (the same transforms the production
  ``load`` applies), and the router, shared expert and residual/norm weights are filled
  directly at their declared shapes;
* ``core.post_load_weights()`` builds the production ``_Target`` and its per-layer
  ``_LayerWeights`` views, and ``chain()`` is ``_Target._moe_feed_forward(L, x, h, next_norm,
  num_tokens, None, False)``.

``_moe_feed_forward`` computes one MoE layer under attention TP: the shared expert (bf16
projections + ReLU2), the router (fp32 logits + sigmoid top-8 renormalized weights), the
routed MXFP4 experts with the shared expert's partial output appended behind their sums, the
plain TP all-reduce of that one ``[2 T, H]`` message, and the gated residual join that adds
the normalized shared expert.  The shared expert is measured: it is part of the layer's
``_moe_feed_forward``.  The TP all-reduce is measured too: production performs it inside the
module (unlike the Mistral Large 4 recipe, whose all-reduce is fused outside ``_mlp``).

``router`` is ``ergo_router_logits`` + ``ergo_router``; ``experts`` is the shared expert
(``ergo_mm`` x2 + ``ergo_relu2``) + ``ergo_mxfp4_experts`` on the prestaged ``ids``/``weights``;
``allreduce`` is the production ``_tp_sum``; ``join`` is ``ergo_feed_forward_join``.
``stages()`` re-composes exactly the production calls ``_moe_feed_forward`` makes, and
``build`` checks with an AST guard (``check_composition``) that ``_moe_feed_forward`` still
makes them in order, so a production change fails the build instead of drifting the stages.
"""

from __future__ import annotations

import importlib
import inspect
import types
from dataclasses import replace
from typing import Any, Callable, Sequence

from moduleperf.adapters.base import CaseSpec, InputPack, ModuleHandle, RunSpec
from moduleperf.adapters.moe_module import (
    _input_seed,
    _parallel_mapping,
    _rank_parallel,
    _stable_seed,
    _tokens_for_rank,
    _validate_parallel_geometry,
)
from moduleperf.recipes import production as _composition
from moduleperf.recipes.subgraph import ChainStage, SubgraphRecipe, register

RECIPE_NAME = "ergo_moe_module"
#: The case row's FP4 lane-selection label.  The recipe measures the production MXFP4
#: experts (E2M1 codes + UE8M0 block scales).  MXFP4 needs SM>=100, the same as NVFP4,
#: so the row uses ``NVFP4``: the only FP4 label the lane selector's ``FP4_SM_RANGE`` records.
QUANT = "NVFP4"
MODEL = "amazon_ergo"

_FAMILY = "tensorrt_llm/_torch/modeling_v2/models/ergo"
_CHECKPOINT = "ergo_mxfp4__sm_103__default"
_PKG = "tensorrt_llm._torch.modeling_v2.models.ergo"
_MODELING = f"{_PKG}.{_CHECKPOINT}.modeling"
_WEIGHTS = f"{_PKG}.{_CHECKPOINT}.weights"
_EXPERTS = f"{_PKG}.ops.moe.ergo_mxfp4_experts"

#: The target's parallel layout: attention TP over every rank, the experts over an EP group
#: of every rank (``routing.py``: attention TP 4 / EP 4 on one GB300 tray).
TP_SIZE = 4
#: The truncated config's layers: 0 is the dense MLP, 1 the measured MoE layer.
NUM_LAYERS = 2
MOE_LAYER = 1
#: The routed experts run over at most this many rows a call (``modeling._MOE_MAX_ROWS``).
#: The recipe stages one unchunked call with the shared expert appended, so a larger step
#: would diverge from ``chain()``'s chunked path.
MOE_MAX_ROWS = 16384

#: The release's per-layer structure, truncated to ``NUM_LAYERS`` layers.  Only the MoE
#: fields size the measured parameters; the attention fields satisfy ``dims`` and
#: ``_layer_views``.  ``vocab_size`` is truncated because the MoE forward never reads the
#: embedding (the checkpoint's 262144-row fp32 embedding is 8 GiB).
TEXT_CONFIG = {
    "architectures": ["ErgoForCausalLM"],
    "num_hidden_layers": NUM_LAYERS,
    "num_dense_blocks": 1,
    "hidden_size": 8192,
    "head_dim": 128,
    "num_attention_heads": 64,
    "num_key_value_heads": 8,
    "global_attention_every_n_layers": 4,
    "local_attention_window": 512,
    "rope_theta": 1000000.0,
    "rms_norm_eps": 1e-12,
    "num_experts": 256,
    "num_experts_per_tok": 8,
    "moe_intermediate_size": 4096,
    "shared_intermediate_size": 8192,
    "first_dense_intermediate_size": 32768,
    "moe_routed_scaling_factor": 2.8284271247461903,
    "moe_load_balance_strategy": "deepseek",
    "moe_expert_output_rms_norm": True,
    "vocab_size": 128,
}

#: ``_Target._moe_feed_forward``'s production calls in source order (attention TP);
#: ``stages()`` re-composes exactly these on the prestaged router output.
COMPOSITION = (
    "ergo_relu2",
    "ergo_mm",
    "ergo_mm",
    "ergo_router_logits",
    "ergo_router",
    "ergo_mxfp4_experts",
    "_tp_sum",
    "ergo_feed_forward_join",
)

RECIPE = register(
    SubgraphRecipe(
        name=RECIPE_NAME,
        module="moe",
        model_core="ergo",
        import_path=__name__,
        stages=("router", "experts", "allreduce", "join"),
        weight_layout_source=(
            f"{_FAMILY}/{_CHECKPOINT}/weights.py (MODEL_WEIGHTS.declare); "
            f"{_FAMILY}/ops/moe/ergo_mxfp4_experts.py (kernel_weights, kernel_scales)"
        ),
        weight_semantics="production_loader_synthetic",
        impl="v2_module",
    )
)


def _geometry() -> types.SimpleNamespace:
    cfg = TEXT_CONFIG
    return types.SimpleNamespace(
        hidden_size=cfg["hidden_size"],
        intermediate_size=cfg["moe_intermediate_size"],
        num_experts=cfg["num_experts"],
        top_k=cfg["num_experts_per_tok"],
    )


def specialize(case: CaseSpec) -> CaseSpec:
    config = dict(case.config)
    if config["backend"] not in {"", RECIPE_NAME}:
        raise ValueError(
            f"v2_module backend must be empty or {RECIPE_NAME!r}; got {config['backend']!r}"
        )
    if (config["routing_mode"] or "native") != "native" or config["expert_pattern"]:
        raise ValueError(
            "the Ergo production MoE routes natively; use routing_mode=native and no expert_pattern"
        )
    if case.model != MODEL:
        raise ValueError(f"{RECIPE_NAME} serves model {MODEL!r}, got {case.model!r}")
    geometry = _geometry()
    _validate_parallel_geometry(config, geometry, allow_tp=True)
    cfg = TEXT_CONFIG
    config.update(
        {
            "backend": RECIPE_NAME,
            "op_name": RECIPE_NAME,
            "routing_mode": "native",
            "local_num_experts": geometry.num_experts // config["moe_ep_size"],
            "local_intermediate_size": geometry.intermediate_size // config["moe_tp_size"],
            "shared_intermediate_size": cfg["shared_intermediate_size"]
            // config["moe_ep_size"],
        }
    )
    workload = dict(case.workload)
    workload.update(
        {
            "hidden_size": geometry.hidden_size,
            "intermediate_size": geometry.intermediate_size,
            "num_experts": geometry.num_experts,
            "top_k": geometry.top_k,
        }
    )
    provenance = dict(case.provenance)
    provenance["geometry_source"] = (
        f"{_FAMILY}/routing.py (config shape); {_FAMILY}/{_CHECKPOINT}/modeling.py"
    )
    provenance["chain"] = chain_provenance()
    return replace(case, config=config, workload=workload, provenance=provenance)


def validate(case: CaseSpec) -> None:
    """Raise ValueError for a specialized row the production core cannot run."""
    config = case.config
    if config["simulated_parallel"]:
        raise ValueError(
            "the production MoE all-reduces over real ranks; simulated_parallel must be false"
        )
    if config["moe_ep_size"] != TP_SIZE or case.world_size != TP_SIZE:
        raise ValueError(
            f"the production target is attention TP{TP_SIZE} with the experts over EP{TP_SIZE} "
            f"of the same ranks; run world_size={TP_SIZE} with moe_ep_size={TP_SIZE}"
        )
    if config["moe_tp_size"] != 1:
        raise ValueError(
            "an expert's output is normalized before the routes are summed, so the experts "
            "cannot be split over an MoE TP group; moe_tp_size must be 1"
        )
    if config["enable_attention_dp"]:
        raise ValueError(f"{_CHECKPOINT} is measured under attention TP, not attention DP")
    if config["cuda_graph"]:
        raise ValueError("the production context forward runs eagerly; cuda_graph=false")
    if case.workload.get("per_rank_num_tokens") is not None:
        raise ValueError("attention TP ranks hold every row of the step; omit per_rank_num_tokens")
    if case.workload["num_tokens"] > MOE_MAX_ROWS:
        raise ValueError(
            f"the recipe stages one unchunked expert call (append=shared); num_tokens must be "
            f"<= {MOE_MAX_ROWS}"
        )


def chain_provenance() -> dict[str, Any]:
    return {
        "name": RECIPE_NAME,
        "stages": list(RECIPE.stages),
        "chain": (
            f"{_FAMILY}/{_CHECKPOINT}/modeling.py:_Target._moe_feed_forward"
            "(L, x, h, next_norm, num_tokens, None, False)"
        ),
        "holder": "ErgoMxfp4DefaultModelingV2 (two-layer config) + _Target",
        "router": "ergo_router_logits(x, L.router) + ergo_router(logits, L.router_bias, top_k, scale)",
        "experts": (
            "shared expert (ergo_mm x2 + ergo_relu2) + ergo_mxfp4_experts "
            "(MXFP4 routed experts, shared partial appended)"
        ),
        "allreduce": "_Target._tp_sum (plain TP all-reduce of the [2 T, H] message)",
        "join": "ergo_feed_forward_join (normalized shared expert + gated residual join)",
        "includes_shared_expert": True,
        "includes_tp_allreduce": True,
    }


def weight_provenance() -> dict[str, Any]:
    return {
        "recipe": RECIPE_NAME,
        "weight_source": "synthetic",
        "weight_layout": "production kernel layout (MXFP4 E2M1 codes + UE8M0 block scales)",
        "layout_version": f"{_FAMILY}/ops/moe/ergo_mxfp4_experts.py",
        "checkpoint": None,
        "weight_semantics": RECIPE.weight_semantics,
        "weight_layout_source": RECIPE.weight_layout_source,
        "loader": (
            f"{_WEIGHTS}.MODEL_WEIGHTS.declare (production shapes/dtypes); "
            f"{_EXPERTS}.kernel_weights/kernel_scales (production layouts)"
        ),
        "routed_codes": "uniform uint8 (two E2M1 per byte), fc1/fc2 rearranged by kernel_weights",
        "routed_block_scales": "uniform uint8 UE8M0, fc1/fc2 rearranged by kernel_scales",
        "router_weight": "bf16 randn * 0.015 (replicated)",
        "shared_expert": "bf16 randn * 0.02 (up/down) + fp32 norm scales",
        "expert_norm": "fp32 per-expert output norm scales (0.5-1.5)",
    }


def _fill_moe_weights(core: Any, layer: int, seed: int, device: Any) -> dict[str, tuple[int, ...]]:
    """Fill layer ``layer``'s MoE and shared-expert weights in the production kernel layout.

    The routed experts' MXFP4 codes and UE8M0 block scales are generated as stored (FC1 rows
    ``[inter, hidden]``, FC2 rows ``[hidden, inter]``) and rearranged by the production
    ``kernel_weights`` / ``kernel_scales``, exactly as ``load``'s transforms do.  The residual
    and norm weights read during construction (``_layer_views`` gate coefficients,
    ``_Target._next_norm``) are filled with deterministic values so no uninitialized memory
    reaches the measured path.  Returns the filled shapes for introspection.
    """
    import torch

    experts = importlib.import_module(_EXPERTS)
    p = f"l{layer}_"
    w = core.w
    d = core.dims
    E = d.local_experts
    inter = d.inter
    H = d.hidden
    gen = torch.Generator(device=device).manual_seed(seed)

    w[p + "router"].data.copy_(
        (torch.randn(d.num_experts, H, generator=gen, device=device) * 0.015).to(torch.bfloat16)
    )
    w[p + "router_bias"].data.copy_(
        torch.randn(d.num_experts, generator=gen, device=device) * 0.05
    )

    raw_fc1_w = torch.randint(0, 256, (E, inter, H // 2), generator=gen, device=device,
                              dtype=torch.uint8)
    raw_fc2_w = torch.randint(0, 256, (E, H, inter // 2), generator=gen, device=device,
                              dtype=torch.uint8)
    raw_fc1_s = torch.randint(0, 256, (E, inter, H // 32), generator=gen, device=device,
                              dtype=torch.uint8)
    raw_fc2_s = torch.randint(0, 256, (E, H, inter // 32), generator=gen, device=device,
                              dtype=torch.uint8)
    w[p + "fc1_w"].data.copy_(experts.kernel_weights(raw_fc1_w))
    w[p + "fc1_s"].data.copy_(experts.kernel_scales(raw_fc1_s))
    w[p + "fc2_w"].data.copy_(experts.kernel_weights(raw_fc2_w))
    w[p + "fc2_s"].data.copy_(experts.kernel_scales(raw_fc2_s))

    w[p + "expert_norm"].data.copy_(
        0.5 + torch.rand(E, H, generator=gen, device=device)
    )
    w[p + "shared_up"].data.copy_(
        (torch.randn(d.shared_local, H, generator=gen, device=device) * 0.02).to(torch.bfloat16)
    )
    w[p + "shared_down"].data.copy_(
        (torch.randn(H, d.shared_local, generator=gen, device=device) * 0.02).to(torch.bfloat16)
    )
    w[p + "shared_norm"].data.copy_(torch.ones(H, device=device))
    w[p + "post_ffn_norm"].data.copy_(torch.ones(H, device=device))
    # A zero residual scale gives sigmoid(0)=0.5 and g(0)=sqrt(0.75): a stable gate.
    w[p + "post_ffn_scale"].data.zero_()
    w["final_norm"].data.copy_(torch.ones(H, device=device))

    # Construction-only reads: keep them deterministic so no uninitialized memory is stacked.
    for i in range(d.num_layers):
        w[f"l{i}_post_attn_scale"].data.zero_()
        w[f"l{i}_post_ffn_scale"].data.zero_()
        w[f"l{i}_q_norm"].data.zero_()
        w[f"l{i}_k_norm"].data.zero_()
    w[f"l{layer}_norm1"].data.copy_(torch.ones(H, device=device))

    return {
        "router": (d.num_experts, H),
        "router_bias": (d.num_experts,),
        "fc1_w": (E, inter, H // 2),
        "fc1_s": (E, inter, H // 32),
        "fc2_w": (E, H, inter // 2),
        "fc2_s": (E, H, inter // 32),
        "expert_norm": (E, H),
        "shared_up": (d.shared_local, H),
        "shared_down": (H, d.shared_local),
        "shared_norm": (H,),
    }


def check_composition(source: str) -> None:
    """Raise when production ``_Target._moe_feed_forward`` no longer runs what ``stages()`` re-compose."""
    _composition.check_composition(RECIPE_NAME, "_Target._moe_feed_forward", source, COMPOSITION)


def build(run: RunSpec, ctx: Any) -> ModuleHandle:
    import torch

    from tensorrt_llm._torch.configs import ErgoConfig
    from tensorrt_llm._torch.model_config import ModelConfig
    from tensorrt_llm.mapping import Mapping

    case = run.case
    config = case.config
    modeling = importlib.import_module(_MODELING)
    check_composition(inspect.getsource(modeling._Target._moe_feed_forward))
    ep_rank, tp_rank = _rank_parallel(config, ctx.rank, ctx.world_size)
    torch.cuda.set_device(ctx.device)
    device = torch.device(ctx.device)
    mapping = Mapping(
        world_size=ctx.world_size,
        rank=ctx.rank,
        gpus_per_node=max(torch.cuda.device_count(), 1),
        tp_size=TP_SIZE,
        moe_tp_size=1,
        moe_ep_size=config["moe_ep_size"],
    )
    pretrained = ErgoConfig(torch_dtype=torch.bfloat16, **TEXT_CONFIG)
    model_config = ModelConfig(pretrained_config=pretrained, mapping=mapping)
    # The production weight table declares every parameter with a device-less ``torch.empty``
    # (the engine's meta-init intercepts it and materializes on the device later).  Construct
    # the core under the rank's CUDA device so those parameters live on this rank's GPU.
    with torch.device(device):
        core = modeling.ErgoMxfp4DefaultModelingV2(model_config)
    seed = _stable_seed("moduleperf-weight", run.candidate_id, int(ctx.random_seed), RECIPE_NAME)
    shapes = _fill_moe_weights(core, MOE_LAYER, seed, device)
    core.post_load_weights()
    core.eval()
    target = core._prefill
    layer = target._layers[MOE_LAYER]
    if layer.router is None or layer.fc1_w is None:
        raise RuntimeError(f"layer {MOE_LAYER} is not a MoE layer of the truncated config")
    next_norm = target._next_norm[MOE_LAYER]

    state = {
        "core": core,
        "target": target,
        "layer": layer,
        "next_norm": next_norm,
        "layer_idx": MOE_LAYER,
        "tp_rank": tp_rank,
        "weight_seed": seed,
    }
    introspection = {
        "actual_backend": RECIPE_NAME,
        "op_name": RECIPE_NAME,
        "num_chunks": 1,
        "weight_provenance": weight_provenance(),
        "parallel_mapping": _parallel_mapping(
            config=config, world_size=ctx.world_size, ep_rank=ep_rank, tp_rank=tp_rank
        ),
        "chain": chain_provenance(),
        "weight_shapes": shapes,
        "actual_config": {
            "backend": RECIPE_NAME,
            "layer_idx": MOE_LAYER,
            "tp_size": mapping.tp_size,
            "tp_rank": mapping.tp_rank,
            "moe_ep_size": mapping.moe_ep_size,
            "moe_tp_size": mapping.moe_tp_size,
            "local_expert_offset": core.dims.expert_offset,
            "local_num_experts": core.dims.local_experts,
            "local_intermediate_size": core.dims.inter,
            "shared_intermediate_size": core.dims.shared_local,
            "weight_seed": seed,
        },
    }
    return ModuleHandle(module=target, state=state, introspection=introspection)


def make_inputs(run: RunSpec, handle: ModuleHandle, ctx: Any) -> InputPack:
    """``x`` bf16 ``[T, H]`` (the MoE layer's input) and ``h`` fp32 ``[T, H]`` (the residual stream)."""
    import torch

    num_tokens = _tokens_for_rank(run.case, ctx.rank)
    if num_tokens <= 0:
        raise ValueError("num_tokens must be positive")
    seed = _input_seed(run.candidate_id, ctx.random_seed)
    gen = torch.Generator(device="cpu").manual_seed(seed)
    hidden = handle.state["core"].dims.hidden
    x = torch.randn(num_tokens, hidden, generator=gen).to(torch.bfloat16)
    h = torch.randn(num_tokens, hidden, generator=gen).float()
    metadata = {
        "input_seed": seed,
        "run_random_seed": int(ctx.random_seed),
        "num_tokens": num_tokens,
        "activation_layout": {"x": "bf16_rows", "h": "fp32_rows"},
        "routing": {"mode": "native_router", "router": "ergo_router"},
    }
    return InputPack(
        tensors={"x": x.to(ctx.device).contiguous(), "h": h.to(ctx.device).contiguous()},
        metadata=metadata,
        seed=seed,
    )


def chain(handle: ModuleHandle, inputs: InputPack) -> Callable[[], Any]:
    """The production MoE block: ``_Target._moe_feed_forward`` on the first MoE layer's view."""
    target, layer = handle.state["target"], handle.state["layer"]
    next_norm = handle.state["next_norm"]
    x = inputs.tensors["x"]
    h = inputs.tensors["h"]
    num_tokens = x.shape[0]
    return lambda: target._moe_feed_forward(layer, x, h, next_norm, num_tokens, None, False)


def stages(handle: ModuleHandle, inputs: InputPack) -> Sequence[ChainStage]:
    """``_moe_feed_forward``'s production steps: the router, the experts, the all-reduce, the join."""
    modeling = importlib.import_module(_MODELING)
    target, layer, core = handle.state["target"], handle.state["layer"], handle.state["core"]
    next_norm = handle.state["next_norm"]
    x = inputs.tensors["x"]
    h = inputs.tensors["h"]
    num_tokens = x.shape[0]
    L = layer
    d = core.dims
    cfg = core.model_config.pretrained_config
    eps = cfg.rms_norm_eps
    dtype = d.dtype
    pdl = target._enable_pdl

    def router() -> Any:
        logits = modeling.ergo_router_logits(x, L.router, modeling._ROUTER_DOT_ROWS)
        return modeling.ergo_router(logits, L.router_bias, d.top_k, cfg.moe_routed_scaling_factor)

    ids, weights = router()

    def experts() -> Any:
        up = modeling.ergo_relu2(
            modeling.ergo_mm(x, L.shared_up, modeling._SMALL_GEMM_ROWS, False, pdl)
        )
        shared = modeling.ergo_mm(up, L.shared_down, modeling._SMALL_GEMM_ROWS, False, pdl)
        return modeling.ergo_mxfp4_experts(
            x,
            ids,
            weights,
            L.fc1_w,
            L.fc1_s,
            L.fc2_w,
            L.fc2_s,
            target._scale_ones,
            L.expert_norm,
            d.num_experts,
            d.top_k,
            d.inter,
            d.expert_offset,
            d.local_experts,
            eps,
            dtype,
            shared,
            pdl,
        )

    partial = experts()

    def allreduce() -> Any:
        total = target._tp_sum(partial)
        return total[:num_tokens], total[num_tokens:]

    routed, shared = allreduce()

    def join() -> Any:
        return modeling.ergo_feed_forward_join(
            routed,
            shared,
            L.shared_norm,
            h,
            L.post_ffn_norm,
            L.ffn_branch,
            L.ffn_residual,
            next_norm,
            eps,
        )

    return (
        ChainStage("router", router),
        ChainStage("experts", experts),
        ChainStage("allreduce", allreduce),
        ChainStage("join", join),
    )


__all__ = [
    "COMPOSITION",
    "MODEL",
    "MOE_LAYER",
    "QUANT",
    "RECIPE",
    "RECIPE_NAME",
    "TEXT_CONFIG",
    "build",
    "chain",
    "chain_provenance",
    "check_composition",
    "make_inputs",
    "specialize",
    "stages",
    "validate",
    "weight_provenance",
]