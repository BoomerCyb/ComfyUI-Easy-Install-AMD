"""Empirical AMD ROCm GPU Auto-Tuner for ComfyUI-Easy-Install-AMD (Lunar Hour Studios).

Benchmarks the user's installed Radeon / Instinct / Ryzen AI GPU across ComfyUI's
attention backends (Kitchen INT8 WMMA, SageAttention, FlashAttention, PyTorch SDPA)
and Triton compilation backend, verifies numerical fidelity (cos_sim >= 0.995), selects
safe VRAM & cache flags, and generates a CRLF-clean `Start ComfyUI Auto-Tuned.bat`
plus `Add-Ons/Tools/Helper-CEI/autotune_profile.json`.

Crash-isolated supervisor/worker design: if an incompatible kernel (e.g. Triton or
WMMA on an older architecture) triggers a native HIP/LLVM abort, the supervisor records
that candidate as unsupported and resumes benchmarking the remaining backends automatically.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
AMD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AMD_DIR))

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
AUTOTUNE_BAT_NAME = "Start ComfyUI Auto-Tuned.bat"
PROFILE_REL = Path("Add-Ons/Tools/Helper-CEI/autotune_profile.json")

ATTN_FLAGS = (
    "--use-ck-attention",
    "--use-sage-attention",
    "--use-flash-attention",
    "--use-pytorch-cross-attention",
    "--use-quad-cross-attention",
    "--use-split-cross-attention",
)
TRITON_FLAGS = ("--enable-triton-backend", "--disable-triton-backend")
VRAM_SOLO_FLAGS = (
    "--enable-dynamic-vram",
    "--disable-dynamic-vram",
    "--gpu-only",
    "--highvram",
    "--normalvram",
    "--lowvram",
    "--novram",
)


def emit(kind: str, *parts: object) -> None:
    line = "|".join([kind] + [str(p).replace("\r", " ").replace("\n", " ") for p in parts])
    print(line, flush=True)


def _cosine_sim(ref_fp32, cand) -> float:
    import torch
    import torch.nn.functional as F

    c = cand.detach().float().reshape(1, -1)
    if not torch.isfinite(c).all():
        return -1.0
    r = ref_fp32.reshape(1, -1)
    return float(F.cosine_similarity(r, c, dim=-1).item())


def _bench_cuda_op(fn, warmup: int = 3, iters: int = 8) -> float:
    import torch

    for _ in range(warmup):
        _ = fn()
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(iters):
        _ = fn()
    torch.cuda.synchronize()
    return ((time.perf_counter() - t0) * 1000.0) / iters


def _build_autotuned_bat(
    root: Path,
    attn_flag: str,
    triton_flag: str,
    vram_flags: list[str],
) -> Path:
    import launcher_args

    src_bat = root / "Start ComfyUI.bat"
    dst_bat = root / AUTOTUNE_BAT_NAME
    if src_bat.is_file():
        raw_text = src_bat.read_bytes().decode("utf-8", errors="replace")
    else:
        raw_text = (
            "@echo off\r\n"
            'set "PSModulePath="\r\n'
            'cd /d "%~dp0"\r\n'
            ".\\python_embeded\\python.exe amd\\runtime.py --auto-launch --disable-api-nodes "
            "--cache-lru 20 --disable-pinned-memory --enable-manager --enable-manager-legacy-ui "
            "--enable-triton-backend --enable-dynamic-vram\r\n"
            "if errorlevel 1 goto failed\r\n"
            'if "%~1"=="" pause\r\n'
            "exit /b 0\r\n"
            ":failed\r\n"
            'if "%~1"=="" pause\r\n'
            "exit /b 1\r\n"
        )

    split_res = launcher_args.split(raw_text)
    strip_flags = set(ATTN_FLAGS) | set(TRITON_FLAGS) | set(VRAM_SOLO_FLAGS) | {"--cache-none"}

    def _clean_tokens(tokens: list[str]) -> list[str]:
        cleaned: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            low = tok.lower()
            if low in strip_flags:
                i += 1
                continue
            if low == "--cache-lru":
                i += 2 if (i + 1 < len(tokens) and not tokens[i + 1].startswith("-")) else 1
                continue
            if low.startswith("--cache-lru="):
                i += 1
                continue
            cleaned.append(tok)
            i += 1
        if "--disable-pinned-memory" not in cleaned and "--enable-pinned-memory" not in cleaned:
            cleaned.append("--disable-pinned-memory")
        cleaned.extend(vram_flags)
        cleaned.append(triton_flag)
        cleaned.append(attn_flag)
        return cleaned

    if split_res is not None:
        body, old_tokens = split_res
        out_text = launcher_args.join(body, _clean_tokens(old_tokens))
    else:
        # Fallback if Start ComfyUI.bat had repeated custom flags
        def _repl(m: re.Match[str]) -> str:
            head = m.group("head")
            toks = launcher_args.TOKEN.findall(m.group("args"))
            return head + "".join(" " + t for t in _clean_tokens(toks))

        out_text = launcher_args.COMMAND.sub(_repl, raw_text, count=1)

    # Guarantee strict CRLF throughout for cmd.exe and tools/build_release.py conventions
    crlf_bytes = out_text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n").encode("utf-8")
    tmp = dst_bat.with_name(dst_bat.name + ".tmp")
    tmp.write_bytes(crlf_bytes)
    tmp.replace(dst_bat)
    return dst_bat


def run_worker(skip_keys: set[str], crashed_notes: dict[str, str], arch_hint: str) -> int:
    os.environ.setdefault("OCL_SET_SVM_SIZE", "4194304")
    emit("STEP", 10, "Loading PyTorch ROCm runtime...")
    import torch
    import torch.nn.functional as F

    if not torch.cuda.is_available():
        emit("ERROR", "PyTorch ROCm could not detect an active AMD GPU.")
        return 2

    try:
        torch.cuda.set_per_process_memory_fraction(0.75, 0)
    except Exception:
        pass

    dev = torch.device("cuda", 0)
    props = torch.cuda.get_device_properties(0)
    gpu_name = str(props.name).strip()
    gcn_arch = str(getattr(props, "gcnArchName", "")).split(":")[0].lower() or arch_hint
    vram_gib = float(props.total_memory) / (1024.0 ** 3)
    vram_gb_int = max(1, int(round(vram_gib)))

    if vram_gib < 9.5:
        vram_flags = ["--lowvram", "--cache-lru", "5"]
        vram_short = f"{vram_gb_int}GB LowVRAM"
    elif vram_gib < 20.0:
        vram_flags = ["--enable-dynamic-vram", "--cache-lru", "20"]
        vram_short = f"{vram_gb_int}GB"
    else:
        vram_flags = ["--enable-dynamic-vram", "--cache-lru", "30"]
        vram_short = f"{vram_gb_int}GB"

    emit("GPU", gpu_name, gcn_arch, f"{vram_gib:.1f}")
    emit("STEP", 20, f"Detected {gpu_name} ({gcn_arch}, {vram_gib:.1f} GiB) — preparing tensors...")

    # Test both symmetric T2I (4096x4096) and asymmetric Edit/3D (4096x8192) DiT head shapes
    # Uses ~180 MB VRAM total so even 6-8 GB cards benchmark cleanly without paging.
    dtype = torch.bfloat16 if not gcn_arch.startswith("gfx101") else torch.float16
    torch.manual_seed(42)
    b, h, d = 1, 24, 128
    n_q, n_kv = 4096, 8192
    q_sym = torch.randn((b, h, n_q, d), device=dev, dtype=dtype)
    k_sym = torch.randn((b, h, n_q, d), device=dev, dtype=dtype)
    v_sym = torch.randn((b, h, n_q, d), device=dev, dtype=dtype)

    q_asym = q_sym
    k_asym = torch.randn((b, h, n_kv, d), device=dev, dtype=dtype)
    v_asym = torch.randn((b, h, n_kv, d), device=dev, dtype=dtype)

    # Exact FP32 ground truth on first 256 query tokens for strict cosine-similarity verification
    with torch.no_grad():
        ref_sym = F.scaled_dot_product_attention(
            q_sym[:, :, :256, :].float(), k_sym.float(), v_sym.float(), is_causal=False
        )
        ref_asym = F.scaled_dot_product_attention(
            q_asym[:, :, :256, :].float(), k_asym.float(), v_asym.float(), is_causal=False
        )

    scores: dict[str, dict] = {}
    for k_crash, msg in crashed_notes.items():
        scores[k_crash] = {"ok": False, "ms": None, "status": msg}
        emit("SCORE", k_crash, msg, "0")

    # 1. PyTorch SDPA (universal baseline)
    emit("STEP", 30, "Benchmarking PyTorch SDPA (--use-pytorch-cross-attention)...")
    emit("PROBING", "pytorch")
    try:
        with torch.no_grad():
            out_s = F.scaled_dot_product_attention(q_sym, k_sym, v_sym, is_causal=False)
            out_a = F.scaled_dot_product_attention(q_asym, k_asym, v_asym, is_causal=False)
            cs = min(_cosine_sim(ref_sym, out_s[:, :, :256, :]), _cosine_sim(ref_asym, out_a[:, :, :256, :]))
            ms_sym = _bench_cuda_op(lambda: F.scaled_dot_product_attention(q_sym, k_sym, v_sym, is_causal=False))
            ms_asym = _bench_cuda_op(lambda: F.scaled_dot_product_attention(q_asym, k_asym, v_asym, is_causal=False))
            total_ms = round(ms_sym + ms_asym, 2)
        if cs >= 0.995:
            scores["pytorch"] = {
                "ok": True,
                "ms": total_ms,
                "flag": "--use-pytorch-cross-attention",
                "short": "PyTorch",
                "label": "PyTorch SDPA",
                "status": f"{total_ms:.2f} ms",
            }
            emit("SCORE", "pytorch", f"{total_ms:.2f} ms", "1")
        else:
            scores["pytorch"] = {"ok": False, "ms": None, "status": f"Low precision ({cs:.3f})"}
            emit("SCORE", "pytorch", f"Low precision ({cs:.3f})", "0")
    except Exception as exc:
        msg = f"Failed ({type(exc).__name__})"
        scores["pytorch"] = {"ok": False, "ms": None, "status": msg}
        emit("SCORE", "pytorch", msg, "0")

    # 2. Comfy Kitchen INT8 WMMA (--use-ck-attention)
    if "kitchen" not in skip_keys:
        emit("STEP", 46, "Benchmarking Kitchen INT8 WMMA (--use-ck-attention)...")
        emit("PROBING", "kitchen")
        try:
            import comfy_kitchen as ck

            ck.registry.disable("cuda")
            if not ck.int8_attention_is_available(dev):
                msg = "Unsupported on " + gcn_arch
                scores["kitchen"] = {"ok": False, "ms": None, "status": msg}
                emit("SCORE", "kitchen", msg, "0")
            else:
                with torch.no_grad():
                    out_s = ck.int8_attention(q_sym, k_sym, v_sym)
                    out_a = ck.int8_attention(q_asym, k_asym, v_asym)
                    cs = min(_cosine_sim(ref_sym, out_s[:, :, :256, :]), _cosine_sim(ref_asym, out_a[:, :, :256, :]))
                    ms_sym = _bench_cuda_op(lambda: ck.int8_attention(q_sym, k_sym, v_sym))
                    ms_asym = _bench_cuda_op(lambda: ck.int8_attention(q_asym, k_asym, v_asym))
                    total_ms = round(ms_sym + ms_asym, 2)
                if cs >= 0.995:
                    scores["kitchen"] = {
                        "ok": True,
                        "ms": total_ms,
                        "flag": "--use-ck-attention",
                        "short": "Kitchen",
                        "label": "Kitchen INT8",
                        "status": f"{total_ms:.2f} ms",
                    }
                    emit("SCORE", "kitchen", f"{total_ms:.2f} ms", "1")
                else:
                    msg = f"Accuracy {cs:.4f} < 0.995"
                    scores["kitchen"] = {"ok": False, "ms": None, "status": msg}
                    emit("SCORE", "kitchen", msg, "0")
        except ImportError:
            scores["kitchen"] = {"ok": False, "ms": None, "status": "Not installed"}
            emit("SCORE", "kitchen", "Not installed", "0")
        except Exception as exc:
            msg = f"Skipped ({type(exc).__name__})"
            scores["kitchen"] = {"ok": False, "ms": None, "status": msg}
            emit("SCORE", "kitchen", msg, "0")

    # 3. SageAttention (--use-sage-attention)
    if "sage" not in skip_keys:
        emit("STEP", 62, "Checking SageAttention (--use-sage-attention)...")
        try:
            from sageattention import sageattn  # type: ignore
        except ImportError:
            scores["sage"] = {"ok": False, "ms": None, "status": "Not installed"}
            emit("SCORE", "sage", "Not installed", "0")
        else:
            emit("STEP", 64, "Compiling & benchmarking SageAttention kernels...")
            emit("PROBING", "sage")
            try:
                with torch.no_grad():
                    out_s = sageattn(q_sym, k_sym, v_sym, is_causal=False, tensor_layout="HND", smooth_k=False)
                    out_a = sageattn(q_asym, k_asym, v_asym, is_causal=False, tensor_layout="HND", smooth_k=False)
                    cs = min(_cosine_sim(ref_sym, out_s[:, :, :256, :]), _cosine_sim(ref_asym, out_a[:, :, :256, :]))
                    ms_sym = _bench_cuda_op(
                        lambda: sageattn(q_sym, k_sym, v_sym, is_causal=False, tensor_layout="HND", smooth_k=False)
                    )
                    ms_asym = _bench_cuda_op(
                        lambda: sageattn(q_asym, k_asym, v_asym, is_causal=False, tensor_layout="HND", smooth_k=False)
                    )
                    total_ms = round(ms_sym + ms_asym, 2)
                if cs >= 0.995:
                    scores["sage"] = {
                        "ok": True,
                        "ms": total_ms,
                        "flag": "--use-sage-attention",
                        "short": "Sage",
                        "label": "SageAttention",
                        "status": f"{total_ms:.2f} ms",
                    }
                    emit("SCORE", "sage", f"{total_ms:.2f} ms", "1")
                else:
                    msg = f"Accuracy {cs:.4f} < 0.995"
                    scores["sage"] = {"ok": False, "ms": None, "status": msg}
                    emit("SCORE", "sage", msg, "0")
            except Exception as exc:
                msg = f"Skipped ({type(exc).__name__})"
                scores["sage"] = {"ok": False, "ms": None, "status": msg}
                emit("SCORE", "sage", msg, "0")

    # 4. FlashAttention (--use-flash-attention)
    if "flash" not in skip_keys:
        emit("STEP", 76, "Checking FlashAttention (--use-flash-attention)...")
        try:
            from flash_attn import flash_attn_func  # type: ignore
        except ImportError:
            scores["flash"] = {"ok": False, "ms": None, "status": "Not installed"}
            emit("SCORE", "flash", "Not installed", "0")
        else:
            emit("STEP", 78, "Compiling & benchmarking FlashAttention kernels...")
            emit("PROBING", "flash")
            try:
                q_s_nhd = q_sym.transpose(1, 2).contiguous()
                k_s_nhd = k_sym.transpose(1, 2).contiguous()
                v_s_nhd = v_sym.transpose(1, 2).contiguous()
                q_a_nhd = q_asym.transpose(1, 2).contiguous()
                k_a_nhd = k_asym.transpose(1, 2).contiguous()
                v_a_nhd = v_asym.transpose(1, 2).contiguous()
                with torch.no_grad():
                    out_s = flash_attn_func(q_s_nhd, k_s_nhd, v_s_nhd, dropout_p=0.0, causal=False).transpose(1, 2)
                    out_a = flash_attn_func(q_a_nhd, k_a_nhd, v_a_nhd, dropout_p=0.0, causal=False).transpose(1, 2)
                    cs = min(_cosine_sim(ref_sym, out_s[:, :, :256, :]), _cosine_sim(ref_asym, out_a[:, :, :256, :]))
                    ms_sym = _bench_cuda_op(lambda: flash_attn_func(q_s_nhd, k_s_nhd, v_s_nhd, dropout_p=0.0, causal=False))
                    ms_asym = _bench_cuda_op(lambda: flash_attn_func(q_a_nhd, k_a_nhd, v_a_nhd, dropout_p=0.0, causal=False))
                    total_ms = round(ms_sym + ms_asym, 2)
                if cs >= 0.995:
                    scores["flash"] = {
                        "ok": True,
                        "ms": total_ms,
                        "flag": "--use-flash-attention",
                        "short": "Flash",
                        "label": "FlashAttention",
                        "status": f"{total_ms:.2f} ms",
                    }
                    emit("SCORE", "flash", f"{total_ms:.2f} ms", "1")
                else:
                    msg = f"Accuracy {cs:.4f} < 0.995"
                    scores["flash"] = {"ok": False, "ms": None, "status": msg}
                    emit("SCORE", "flash", msg, "0")
            except Exception as exc:
                msg = f"Skipped ({type(exc).__name__})"
                scores["flash"] = {"ok": False, "ms": None, "status": msg}
                emit("SCORE", "flash", msg, "0")

    # 5. Triton Backend (--enable-triton-backend vs --disable-triton-backend)
    # In comfy_kitchen, dispatch order is ['hip', 'triton', 'eager']: HIP stays #1 either way,
    # while --enable-triton-backend replaces slow Python 'eager' with compiled Triton kernels.
    # Use `with ck.use_backend(...)` to test real Triton compilation & speed directly vs 'eager'!
    triton_enabled_winner = False
    triton_flag = "--disable-triton-backend"
    if "triton" not in skip_keys:
        emit("STEP", 88, "Testing Triton JIT compiler & INT8 Linear kernels...")
        emit("PROBING", "triton")
        try:
            import triton  # noqa: F401
            import comfy_kitchen as ck

            ck.registry.disable("cuda")
            ck.enable_backend("triton")
            b_info = ck.list_backends().get("triton", {})
            if not b_info.get("available") or b_info.get("disabled"):
                scores["triton"] = {"ok": False, "ms": None, "status": "Off (unavailable)"}
                emit("SCORE", "triton", "Off (unavailable)", "0")
            else:
                x_lin = torch.randn((n_q, h * d), device=dev, dtype=dtype)
                w_lin = torch.randint(-127, 127, (h * d * 2, h * d), device=dev, dtype=torch.int8)
                sw_lin = torch.tensor(0.02, device=dev, dtype=torch.float32)

                with torch.no_grad(), ck.use_backend("eager"):
                    ref_lin = ck.int8_linear(x_lin, w_lin, sw_lin, convrot=True).float()
                    ms_eager = _bench_cuda_op(
                        lambda: ck.int8_linear(x_lin, w_lin, sw_lin, convrot=True),
                        warmup=3,
                        iters=10,
                    )

                with torch.no_grad(), ck.use_backend("triton"):
                    cand_lin = ck.int8_linear(x_lin, w_lin, sw_lin, convrot=True)
                    cs_t = _cosine_sim(ref_lin[:256], cand_lin[:256])
                    ms_triton = _bench_cuda_op(
                        lambda: ck.int8_linear(x_lin, w_lin, sw_lin, convrot=True),
                        warmup=4,
                        iters=10,
                    )

                if cs_t >= 0.995 and ms_triton <= ms_eager * 1.05:
                    triton_enabled_winner = True
                    triton_flag = "--enable-triton-backend"
                    speedup_x = ms_eager / max(ms_triton, 1e-4)
                    tag = f"On ({ms_triton:.2f} ms, {speedup_x:.1f}x)" if speedup_x >= 1.15 else f"On ({ms_triton:.2f} ms)"
                    scores["triton"] = {"ok": True, "ms": round(ms_triton, 2), "status": tag}
                    emit("SCORE", "triton", tag, "1")
                else:
                    tag = f"Off ({ms_eager:.2f} vs {ms_triton:.2f} ms)"
                    scores["triton"] = {"ok": False, "ms": round(ms_eager, 2), "status": tag}
                    emit("SCORE", "triton", tag, "0")
        except ImportError:
            scores["triton"] = {"ok": False, "ms": None, "status": "Off (not installed)"}
            emit("SCORE", "triton", "Off (not installed)", "0")
        except Exception as exc:
            msg = f"Off ({type(exc).__name__})"
            scores["triton"] = {"ok": False, "ms": None, "status": msg}
            emit("SCORE", "triton", msg, "0")
    else:
        triton_flag = "--disable-triton-backend"

    # Pick fastest verified attention backend
    valid_attn = [
        (k, info)
        for k in ("kitchen", "sage", "flash", "pytorch")
        if (info := scores.get(k)) and info.get("ok") and info.get("ms") is not None
    ]
    if valid_attn:
        best_key, best_info = min(valid_attn, key=lambda pair: float(pair[1]["ms"]))
    else:
        best_key = "pytorch"
        best_info = {
            "flag": "--use-pytorch-cross-attention",
            "short": "PyTorch",
            "label": "PyTorch SDPA",
            "ms": None,
        }

    attn_flag = str(best_info["flag"])
    attn_short = str(best_info["short"])
    attn_label = str(best_info["label"])
    triton_short = "Triton" if triton_enabled_winner else "No-Triton"
    summary_badge = f"{attn_short} · {triton_short} · {vram_short}"

    emit("STEP", 96, f"Writing {AUTOTUNE_BAT_NAME}...")
    bat_path = _build_autotuned_bat(ROOT, attn_flag, triton_flag, vram_flags)

    profile = {
        "version": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "gpu_name": gpu_name,
        "gcn_arch": gcn_arch,
        "vram_gib": round(vram_gib, 2),
        "winner_key": best_key,
        "attention_label": attn_label,
        "attention_flag": attn_flag,
        "triton_enabled": triton_enabled_winner,
        "triton_flag": triton_flag,
        "vram_flags": vram_flags,
        "summary": summary_badge,
        "bat_name": AUTOTUNE_BAT_NAME,
        "scores": {k: {"ok": bool(v.get("ok")), "ms": v.get("ms"), "status": v.get("status", "")} for k, v in scores.items()},
    }
    profile_path = ROOT / PROFILE_REL
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_prof = profile_path.with_name(profile_path.name + ".tmp")
    tmp_prof.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    tmp_prof.replace(profile_path)

    emit("STEP", 100, f"Best setup ready: {summary_badge}")
    emit("RESULT", json.dumps(profile, ensure_ascii=False))
    return 0


def run_supervisor() -> int:
    import runtime
    import windows_tools

    emit("STEP", 4, "Checking active ComfyUI processes...")
    if windows_tools.comfyui_running(ROOT):
        emit(
            "ERROR",
            "ComfyUI is currently running. Close ComfyUI first so VRAM and GPU clocks are free, then run Auto-Tune GPU again.",
        )
        return 3

    emit("STEP", 7, "Configuring AMD ROCm SDK & GPU environment...")
    try:
        run_env, gpu_arch = runtime.configure(ROOT)
    except Exception as exc:
        emit("ERROR", f"ROCm environment initialization failed: {exc}")
        return 2

    run_env["PYTHONUNBUFFERED"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"

    skip_keys: list[str] = []
    crashed_notes: dict[str, str] = {}
    py_exe = ROOT / "python_embeded/python.exe"
    if not py_exe.is_file():
        py_exe = Path(sys.executable)

    for _attempt in range(5):
        cmd = [
            str(py_exe),
            "-u",
            str(Path(__file__).resolve()),
            "--worker",
            "--arch",
            gpu_arch,
        ]
        if skip_keys:
            cmd.extend(["--skip", ",".join(skip_keys)])
        if crashed_notes:
            cmd.extend(["--crashed-json", json.dumps(crashed_notes)])

        last_probing = None
        got_result = False
        got_error = False

        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("PROBING|"):
                last_probing = line.split("|", 1)[1].strip()
                continue
            if line.startswith(("STEP|", "GPU|", "SCORE|", "RESULT|", "ERROR|")):
                print(line, flush=True)
                if line.startswith("RESULT|"):
                    got_result = True
                elif line.startswith("ERROR|"):
                    got_error = True

        rc = proc.wait()
        if rc == 0 and got_result:
            return 0
        if got_error:
            return rc or 2
        if last_probing and last_probing != "pytorch" and last_probing not in skip_keys:
            skip_keys.append(last_probing)
            crashed_notes[last_probing] = "Incompatible (GPU/driver)"
            emit("STEP", 25, f"Recovered from {last_probing} kernel crash — continuing remaining tests...")
            continue
        emit("ERROR", f"GPU benchmark process exited unexpectedly (code {rc}).")
        return rc or 1

    emit("ERROR", "GPU Auto-Tune exhausted recovery attempts.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="EZi AMD GPU Auto-Tuner")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--arch", default="")
    parser.add_argument("--skip", default="")
    parser.add_argument("--crashed-json", default="")
    args = parser.parse_args()

    if args.worker:
        skips = {s.strip() for s in args.skip.split(",") if s.strip()}
        notes = json.loads(args.crashed_json) if args.crashed_json else {}
        return run_worker(skips, notes, args.arch)
    return run_supervisor()


if __name__ == "__main__":
    raise SystemExit(main())
