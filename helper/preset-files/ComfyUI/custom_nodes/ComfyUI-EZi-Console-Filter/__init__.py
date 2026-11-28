import logging
import sys


class _LogFilter(logging.Filter):
    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, ConnectionResetError):
            return False
        msg = record.getMessage()
        if "_call_connection_lost" in msg:
            return False
        if record.levelno == logging.WARNING and msg.lstrip().startswith("[DEPRECATION WARNING]"):
            return False
        return True


class _StdoutFilter:
    _PREFIX = "[WARNING] [DEPRECATION WARNING]"

    def __init__(self, stream):
        self._stream = stream
        self._skip_newline = False

    def write(self, s):
        if isinstance(s, str):
            if self._skip_newline and s == "\n":
                self._skip_newline = False
                return len(s)
            self._skip_newline = False
            if s.lstrip().startswith(self._PREFIX):
                self._skip_newline = not s.endswith("\n")
                return len(s)
        return self._stream.write(s)

    def __getattr__(self, name):
        return getattr(self._stream, name)


_filter = _LogFilter()
logging.getLogger("asyncio").addFilter(_filter)
for _h in logging.getLogger().handlers:
    _h.addFilter(_filter)

if sys.stdout is not None and not isinstance(sys.stdout, _StdoutFilter):
    sys.stdout = _StdoutFilter(sys.stdout)

try:
    import torch as _torch
    if getattr(_torch.version, "hip", None):
        import comfy_kitchen as _ck
        _ck.registry.disable("cuda")

        import torch.nn.functional as _F
        import comfy.ops as _cops

        _conv3d_cls = _cops.disable_weight_init.Conv3d
        if not getattr(_conv3d_cls._conv_forward, "_amd_linear_patchify", False):
            _orig_conv3d_fwd = _conv3d_cls._conv_forward

            def _fast_rocm_conv3d_fwd(self, input, weight, bias, autopad=None, *args, **kwargs):
                if (
                    not _torch.backends.cudnn.enabled
                    and autopad is None
                    and not args
                    and not kwargs
                    and self.groups == 1
                    and tuple(self.padding) == (0, 0, 0)
                    and input.ndim == 5
                    and weight.ndim == 5
                    and tuple(input.shape[2:]) == tuple(weight.shape[2:])
                ):
                    return _F.linear(input.flatten(1), weight.flatten(1), bias).view(
                        input.shape[0], weight.shape[0], 1, 1, 1
                    )
                return _orig_conv3d_fwd(self, input, weight, bias, autopad=autopad, *args, **kwargs)

            _fast_rocm_conv3d_fwd._amd_linear_patchify = True
            _conv3d_cls._conv_forward = _fast_rocm_conv3d_fwd

        from comfy.ldm.modules import attention as _cattn
        from comfy.text_encoders import qwen35 as _q35

        _vis_attn_cls = _q35.Qwen35VisionAttention
        if not getattr(_vis_attn_cls.forward, "_amd_ck_vision_attn", False):
            _orig_vis_attn_fwd = _vis_attn_cls.forward

            def _fast_vis_attn_fwd(self, x, cu_seqlens, position_embeddings, optimized_attention=None):
                if (
                    x.shape[0] > 1024
                    and getattr(_cattn, "COMFY_KITCHEN_INT8_ATTENTION_IS_AVAILABLE", False)
                    and _ck.int8_attention_is_available(x.device)
                ):
                    optimized_attention = _cattn.attention_comfy_kitchen_int8
                return _orig_vis_attn_fwd(self, x, cu_seqlens, position_embeddings, optimized_attention=optimized_attention)

            _fast_vis_attn_fwd._amd_ck_vision_attn = True
            _vis_attn_cls.forward = _fast_vis_attn_fwd
except Exception:
    pass

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
